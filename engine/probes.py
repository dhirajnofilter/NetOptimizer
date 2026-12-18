"""Network measurement toolkit. Locale-independent, no admin rights required."""

from __future__ import annotations

import concurrent.futures as cf
import http.client
import os
import socket
import ssl
import statistics
import struct
import threading
import time
import urllib.request
from typing import Any, Callable

from . import winapi
from .util import VERSION, ip_kind

ANCHORS = ["1.1.1.1", "8.8.8.8", "1.0.0.1", "9.9.9.9", "208.67.222.222"]
STUN_SERVERS = [("stun.l.google.com", 19302), ("stun.cloudflare.com", 3478), ("global.stun.twilio.com", 3478)]
DNS_PROVIDERS: list[tuple[str, list[str]]] = [
    ("Cloudflare", ["1.1.1.1", "1.0.0.1"]),
    ("Google", ["8.8.8.8", "8.8.4.4"]),
    ("Quad9", ["9.9.9.9", "149.112.112.112"]),
    ("OpenDNS", ["208.67.222.222", "208.67.220.220"]),
]
DNS_DOMAINS = ["www.google.com", "www.microsoft.com", "www.cloudflare.com", "auth.riotgames.com"]
UA = f"NetOptimizer/{VERSION}"
DOWNLOAD_URLS = [
    "https://speed.cloudflare.com/__down?bytes=25000000",
    "https://proof.ovh.net/files/100Mb.dat",
    "http://speedtest.tele2.net/100MB.zip",
]
UPLOAD_TARGETS = [("https", "speed.cloudflare.com", "/__up"), ("http", "speedtest.tele2.net", "/upload.php")]

_resolve_cache: dict[str, tuple[float, str | None]] = {}


def resolve(host: str | None, ttl: float = 300.0) -> str | None:
    if not host:
        return None
    try:
        socket.inet_aton(host)
        if host.count(".") == 3:
            return host
    except OSError:
        pass
    hit = _resolve_cache.get(host)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    try:
        ip = socket.gethostbyname(host)
    except OSError:
        ip = None
    _resolve_cache[host] = (time.time(), ip)
    return ip


def summarize(rtts: list[float], sent: int) -> dict[str, Any]:
    lost = sent - len(rtts)
    out: dict[str, Any] = {
        "sent": sent, "received": len(rtts), "lost": lost,
        "loss_pct": round(100.0 * lost / sent, 2) if sent else 0.0,
        "min_ms": None, "avg_ms": None, "median_ms": None, "p95_ms": None, "max_ms": None,
        "jitter_ms": None, "spikes": 0,
    }
    if not rtts:
        return out
    s = sorted(rtts)
    avg = statistics.mean(rtts)
    out.update({
        "min_ms": round(s[0], 2), "avg_ms": round(avg, 2), "median_ms": round(statistics.median(s), 2),
        "p95_ms": round(s[min(len(s) - 1, int(round((len(s) - 1) * 0.95)))], 2), "max_ms": round(s[-1], 2),
        "jitter_ms": round(statistics.mean(abs(rtts[i] - rtts[i - 1]) for i in range(1, len(rtts))), 2) if len(rtts) > 1 else 0.0,
        "spikes": sum(1 for x in rtts if x > max(avg * 2.0 + 10.0, 25.0)),
    })
    return out


# --------------------------------------------------------------------------- ICMP / TCP / UDP
def ping(target: str | None, count: int = 30, interval_ms: int = 25, timeout_ms: int = 900, size: int = 32,
         duration_s: float | None = None) -> dict[str, Any]:
    """ICMP burst. With duration_s, pings until that much time has passed (count is then a cap)."""
    ip = resolve(target)
    base = {"target": target, "ip": ip}
    if not ip:
        return {**base, **summarize([], count), "error": "could not resolve"}
    if not winapi.icmp_available():
        return {**base, **summarize([], count), "error": "ICMP API unavailable"}
    rtts: list[float] = []
    sent = 0
    t_end = time.perf_counter() + duration_s if duration_s else None
    with winapi.Pinger() as p:
        while sent < count:
            st, rtt, _ = p.echo(ip, timeout_ms, size)
            sent += 1
            if st == winapi.IP_SUCCESS and rtt is not None:
                rtts.append(rtt)
            if t_end and time.perf_counter() >= t_end:
                break
            if sent < count and interval_ms > 0:
                time.sleep(interval_ms / 1000.0)
    return {**base, **summarize(rtts, sent)}


def tcp_rtt(host: str | None, port: int = 443, count: int = 6, timeout: float = 1.5) -> dict[str, Any]:
    ip = resolve(host)
    base = {"target": f"{host}:{port}", "ip": ip}
    if not ip:
        return {**base, **summarize([], count), "error": "could not resolve"}
    rtts: list[float] = []
    for _ in range(count):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(timeout)
        t0 = time.perf_counter()
        try:
            s.connect((ip, port))
            rtts.append(round((time.perf_counter() - t0) * 1000.0, 2))
        except OSError:
            pass
        finally:
            s.close()
        time.sleep(0.05)
    return {**base, **summarize(rtts, count)}


def _stun_once(sock: socket.socket, addr: tuple[str, int], timeout: float) -> float | None:
    tx = os.urandom(12)
    req = struct.pack(">HHI", 0x0001, 0, 0x2112A442) + tx
    t0 = time.perf_counter()
    deadline = t0 + timeout
    try:
        sock.sendto(req, addr)
        while True:
            left = deadline - time.perf_counter()
            if left <= 0:
                return None
            sock.settimeout(left)
            data, _ = sock.recvfrom(1024)
            if len(data) >= 20 and data[8:20] == tx:
                return round((time.perf_counter() - t0) * 1000.0, 2)
    except OSError:
        return None


def stun_once(sock: socket.socket, addr: tuple[str, int], timeout: float = 1.0) -> float | None:
    return _stun_once(sock, addr, timeout)


def find_stun() -> tuple[str, int] | None:
    """First STUN server that answers (address tuple)."""
    for host, port in STUN_SERVERS:
        ip = resolve(host)
        if not ip:
            continue
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            if _stun_once(s, (ip, port), 1.0) is not None or _stun_once(s, (ip, port), 1.0) is not None:
                return ip, port
        finally:
            s.close()
    return None


def udp_stun(count: int = 60, interval_ms: int = 20, timeout: float = 0.8) -> dict[str, Any]:
    """Real UDP round trips (STUN). Unlike ICMP this is not deprioritised by routers."""
    for host, port in STUN_SERVERS:
        ip = resolve(host)
        if not ip:
            continue
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            if _stun_once(sock, (ip, port), 1.0) is None and _stun_once(sock, (ip, port), 1.0) is None:
                continue
            rtts: list[float] = []
            for i in range(count):
                r = _stun_once(sock, (ip, port), timeout)
                if r is not None:
                    rtts.append(r)
                if i + 1 < count:
                    time.sleep(interval_ms / 1000.0)
            return {"target": f"{host}:{port}", "ip": ip, **summarize(rtts, count)}
        finally:
            sock.close()
    return {"target": "STUN", "ip": None, **summarize([], count), "error": "no STUN server reachable (UDP blocked?)"}


def pick_anchor() -> str:
    """First public anchor that answers ICMP (some ISPs block 1.1.1.1)."""
    with winapi.Pinger() as p:
        for ip in ANCHORS:
            for _ in range(2):
                st, _, _ = p.echo(ip, 800)
                if st == winapi.IP_SUCCESS:
                    return ip
    return ANCHORS[1]


# --------------------------------------------------------------------------- Path MTU
def path_mtu(target: str | None = None, local_mtu: int | None = None) -> dict[str, Any]:
    """Binary-search the largest unfragmented packet (DF set). Detects PMTUD black holes."""
    ip = resolve(target) if target else pick_anchor()
    res: dict[str, Any] = {"target": ip, "max_payload": None, "path_mtu": None, "local_mtu": local_mtu,
                           "capped_by_local": False, "pmtud_blackhole": False, "frag_needed_from": None}
    if not ip or not winapi.icmp_available():
        res["error"] = "ICMP unavailable"
        return res
    with winapi.Pinger() as p:
        def probe(size: int) -> str:
            for _ in range(3):
                st, _, src = p.echo(ip, 900, size, df=True)
                if st == winapi.IP_SUCCESS:
                    return "ok"
                if st == winapi.IP_PACKET_TOO_BIG:
                    if src and src != "0.0.0.0":
                        res["frag_needed_from"] = src
                    return "too_big"
            return "timeout"

        if probe(64) != "ok":
            res["error"] = "target does not answer ICMP"
            return res
        lo, hi, best = 1172, 1472, None
        if probe(hi) == "ok":
            best = hi
        else:
            while lo <= hi:
                mid = (lo + hi) // 2
                if probe(mid) == "ok":
                    best, lo = mid, mid + 1
                else:
                    hi = mid - 1
        if best is None:
            res["error"] = "even 1200-byte packets fail"
            return res
        res["max_payload"] = best
        res["path_mtu"] = best + 28
        if local_mtu and best + 28 >= local_mtu:
            res["capped_by_local"] = True
        if best < 1472:
            res["pmtud_blackhole"] = probe(best + 1) == "timeout" and probe(best + 1) == "timeout"
    return res


# --------------------------------------------------------------------------- DNS
def _dns_query(server: str, domain: str, timeout: float) -> float | None:
    qid = int.from_bytes(os.urandom(2), "big")
    pkt = struct.pack(">HHHHHH", qid, 0x0100, 1, 0, 0, 0)
    pkt += b"".join(bytes([len(p)]) + p.encode("ascii") for p in domain.split(".")) + b"\x00" + struct.pack(">HH", 1, 1)
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(timeout)
    t0 = time.perf_counter()
    try:
        s.sendto(pkt, (server, 53))
        while True:
            data, _ = s.recvfrom(1500)
            if len(data) >= 12 and struct.unpack(">H", data[:2])[0] == qid:
                flags = struct.unpack(">H", data[2:4])[0]
                if flags & 0x8000 and (flags & 0x000F) in (0, 3):
                    return round((time.perf_counter() - t0) * 1000.0, 2)
                return None
    except OSError:
        return None
    finally:
        s.close()


def _bench_server(server: str, provider: str, rounds: int, timeout: float) -> dict[str, Any]:
    times: list[float] = []
    sent = fails = 0
    for r in range(rounds):
        for dom in DNS_DOMAINS:
            sent += 1
            t = _dns_query(server, dom, timeout)
            if t is None:
                fails += 1
                if sent == 3 and fails == 3:  # dead resolver: stop early
                    break
            else:
                times.append(t)
        if sent == 3 and fails == 3:
            break
    return {
        "server": server, "provider": provider, "private": ip_kind(server) != "public",
        "sent": sent, "failures": fails, "healthy": sent > 0 and fails / sent <= 0.1,
        "median_ms": round(statistics.median(times), 1) if times else None,
        "avg_ms": round(statistics.mean(times), 1) if times else None,
        "max_ms": round(max(times), 1) if times else None,
    }


def dns_benchmark(current: list[str] | None = None, gateway: str | None = None, rounds: int = 2, timeout: float = 1.2) -> list[dict[str, Any]]:
    servers: list[tuple[str, str]] = []
    for s in current or []:
        servers.append((s, "Current"))
    if gateway:
        servers.append((gateway, "Router"))
    for prov, ips in DNS_PROVIDERS:
        for ip in ips:
            servers.append((ip, prov))
    seen: set[str] = set()
    uniq = [(s, p) for s, p in servers if not (s in seen or seen.add(s))]
    with cf.ThreadPoolExecutor(max_workers=min(12, len(uniq) or 1)) as ex:
        res = list(ex.map(lambda sp: _bench_server(sp[0], sp[1], rounds, timeout), uniq))
    res.sort(key=lambda r: (not r["healthy"], r["median_ms"] if r["median_ms"] is not None else 1e9))
    return res


def pick_dns(results: list[dict[str, Any]]) -> tuple[str, str] | None:
    """Fastest healthy public resolver + fastest from a different provider (for redundancy)."""
    pub = [r for r in results if r["healthy"] and not r["private"] and r["provider"] not in ("Current", "Router")]
    if not pub:
        return None
    first = pub[0]
    second = next((r for r in pub[1:] if r["provider"] != first["provider"]), None) or next((r for r in pub[1:]), None)
    if not second:
        return None
    return first["server"], second["server"]


# --------------------------------------------------------------------------- bufferbloat + speed
def _download_worker(stop: threading.Event, counter: list[int], lock: threading.Lock, stream: int = 0) -> None:
    """Keep one download stream busy until stopped. Every stream starts on the nearby anycast
    server (far mirrors under-measure fast lines); other mirrors are fallbacks."""
    ctx = ssl.create_default_context()
    urls = DOWNLOAD_URLS
    failures = 0
    while not stop.is_set() and failures < len(urls) * 2:
        url = urls[0] if failures < 2 else urls[(stream + failures) % len(urls)]
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=5, context=ctx if url.startswith("https") else None) as resp:
                while not stop.is_set():
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    with lock:
                        counter[0] += len(chunk)
        except Exception:
            failures += 1


def _upload_worker(stop: threading.Event, counter: list[int], lock: threading.Lock, stream: int = 0) -> None:
    chunk = os.urandom(65536)
    failures = 0
    while not stop.is_set() and failures < len(UPLOAD_TARGETS) * 2:
        scheme, host, path = UPLOAD_TARGETS[0] if failures < 2 else UPLOAD_TARGETS[(stream + failures) % len(UPLOAD_TARGETS)]
        conn: http.client.HTTPConnection | None = None
        try:
            if scheme == "https":
                conn = http.client.HTTPSConnection(host, timeout=5, context=ssl.create_default_context())
            else:
                conn = http.client.HTTPConnection(host, timeout=5)
            conn.putrequest("POST", path)
            conn.putheader("User-Agent", UA)
            conn.putheader("Content-Type", "application/octet-stream")
            conn.putheader("Content-Length", str(50_000_000))
            conn.endheaders()
            sent = 0
            while not stop.is_set() and sent < 50_000_000:
                conn.send(chunk)
                sent += len(chunk)
                with lock:
                    counter[0] += len(chunk)
        except Exception:
            failures += 1
        finally:
            if conn is not None:
                conn.close()


def _grade(delta: float | None) -> str:
    if delta is None:
        return "?"
    for limit, g in ((5, "A+"), (15, "A"), (35, "B"), (75, "C"), (150, "D")):
        if delta < limit:
            return g
    return "F"


def _loaded_phase(target: str, worker: Callable[..., None], seconds: float, streams: int) -> dict[str, Any]:
    stop, counter, lock = threading.Event(), [0], threading.Lock()
    threads = [threading.Thread(target=worker, args=(stop, counter, lock, i), daemon=True) for i in range(streams)]
    for t in threads:
        t.start()
    time.sleep(1.5)  # let TCP ramp up and the queue fill
    b0, t0 = counter[0], time.perf_counter()
    res = ping(target, count=400, interval_ms=50, timeout_ms=1000, duration_s=seconds)
    dt = time.perf_counter() - t0
    moved = counter[0] - b0
    stop.set()
    for t in threads:
        t.join(timeout=3)
    res["mbps"] = round(moved * 8 / dt / 1e6, 1) if dt > 0 else None
    res["bytes"] = moved
    return res


def bufferbloat(target: str | None = None, seconds: float = 5.0) -> dict[str, Any]:
    """Latency idle vs. under download and upload load (+ rough single-stream speed)."""
    target = target or pick_anchor()
    idle = ping(target, count=25, interval_ms=40, timeout_ms=800)
    down = _loaded_phase(target, _download_worker, seconds, streams=3)
    up = _loaded_phase(target, _upload_worker, seconds, streams=2)
    base = idle.get("median_ms") or idle.get("avg_ms")
    out: dict[str, Any] = {"target": target, "idle": idle, "download": down, "upload": up}
    for name, ph in (("download", down), ("upload", up)):
        loaded = ph.get("median_ms") or ph.get("avg_ms")
        delta = round(max(0.0, loaded - base), 1) if (loaded is not None and base is not None) else None
        out[f"{name}_delta_ms"] = delta
        out[f"{name}_grade"] = _grade(delta) if (ph.get("bytes") or 0) > 0 else "?"
    order = ["A+", "A", "B", "C", "D", "F"]
    gr = [g for g in (out["download_grade"], out["upload_grade"]) if g in order]
    out["grade"] = max(gr, key=order.index) if gr else "?"
    return out


# --------------------------------------------------------------------------- hop-by-hop path analysis
def traceroute(target: str | None, max_hops: int = 24, timeout_ms: int = 1000) -> dict[str, Any]:
    ip = resolve(target)
    if not ip:
        return {"target": target, "ip": None, "reached": False, "hops": [], "error": "could not resolve"}

    def probe(ttl: int) -> tuple[int, str | None, float | None, bool]:
        with winapi.Pinger() as p:
            for _ in range(3):
                st, rtt, src = p.echo(ip, timeout_ms, 32, ttl=ttl)
                if st in (winapi.IP_SUCCESS, winapi.IP_TTL_EXPIRED_TRANSIT):
                    return ttl, src, rtt, st == winapi.IP_SUCCESS
        return ttl, None, None, False

    with cf.ThreadPoolExecutor(max_workers=max_hops) as ex:
        results = sorted(ex.map(probe, range(1, max_hops + 1)))
    hops: list[dict[str, Any]] = []
    reached = False
    for ttl, src, rtt, dest in results:
        hops.append({"ttl": ttl, "ip": src, "rtt": rtt})
        if dest:
            reached = True
            break
    if not reached:
        last = max((h["ttl"] for h in hops if h["ip"]), default=0)
        hops = [h for h in hops if h["ttl"] <= last + 1]
    return {"target": target, "ip": ip, "reached": reached, "hops": hops}


def _hop_kind(ip: str | None, ttl: int) -> str:
    if not ip:
        return "unknown"
    if ip.startswith("192.0.0."):
        return "tunnel"  # DS-Lite / 464XLAT AFTR - inside the ISP
    k = ip_kind(ip)
    if k == "lan":
        if ttl == 1:
            return "home"
        # A second 192.168.x / 172.16-31.x router right after yours is almost always another home router.
        home_like = ip.startswith("192.168.") or any(ip.startswith(f"172.{n}.") for n in range(16, 32))
        return "home" if (ttl <= 3 and home_like) else "isp-private"
    return {"cgnat": "cgnat", "public": "internet"}.get(k, "unknown")


def path_analysis(target: str | None, count: int = 20, interval_ms: int = 110) -> dict[str, Any]:
    """MTR-style: per-hop loss/latency, then work out WHERE loss and latency come from."""
    tr = traceroute(target)
    if not tr.get("hops"):
        return {**tr, "summary": {}}
    ip = tr["ip"]

    def stats(h: dict[str, Any]) -> dict[str, Any]:
        kind = _hop_kind(h.get("ip"), h["ttl"])
        if not h.get("ip"):  # silent hop: probing it only burns time
            return {**h, **summarize([], 0), "loss_pct": None, "kind": kind}
        rtts: list[float] = []
        sent = 0
        with winapi.Pinger() as p:
            for i in range(count):
                st, rtt, _ = p.echo(ip, 700, 32, ttl=h["ttl"])
                sent += 1
                if st in (winapi.IP_SUCCESS, winapi.IP_TTL_EXPIRED_TRANSIT) and rtt is not None:
                    rtts.append(rtt)
                if sent == 6 and not rtts:
                    break  # hop stopped answering - don't wait out 20 timeouts
                time.sleep(interval_ms / 1000.0)
        return {**h, **summarize(rtts, sent), "kind": kind}

    with cf.ThreadPoolExecutor(max_workers=len(tr["hops"])) as ex:
        hops = list(ex.map(stats, tr["hops"]))

    def rdns(addr: str | None) -> str | None:
        if not addr:
            return None
        try:
            return socket.gethostbyaddr(addr)[0]
        except OSError:
            return None

    with cf.ThreadPoolExecutor(max_workers=8) as ex:
        futs = {ex.submit(rdns, h.get("ip")): h for h in hops}
        try:
            for f in cf.as_completed(futs, timeout=3):
                futs[f]["host"] = f.result()
        except cf.TimeoutError:
            pass

    summary: dict[str, Any] = {}
    responding = [h for h in hops if h.get("ip") and h.get("received", 0) > 0]
    home_hops = [h for h in hops if h["kind"] == "home"]
    summary["double_nat"] = len({h["ip"] for h in home_hops if h.get("ip")}) >= 2
    summary["cgnat"] = any(h["kind"] == "cgnat" for h in hops)
    summary["tunnel"] = any(h["kind"] == "tunnel" for h in hops)
    final = hops[-1] if tr["reached"] else None
    summary["final_loss"] = final["loss_pct"] if final else None
    onset = None
    if final and final["loss_pct"] >= 2 and (final.get("lost") or 0) >= 2:  # one dropped probe is noise, not a pattern
        for i, h in enumerate(responding):
            later = responding[i:]
            if all(x["loss_pct"] >= max(1.0, final["loss_pct"] * 0.5) for x in later):
                onset = h
                break
    summary["loss_onset"] = {"ttl": onset["ttl"], "ip": onset["ip"], "kind": onset["kind"]} if onset else None
    summary["rate_limited_hops"] = [h["ttl"] for h in responding[:-1] if h["loss_pct"] >= 20 and (final is None or h["loss_pct"] > (final["loss_pct"] or 0) * 3 + 5)]
    # A latency increase is only real if it persists on every later hop, so use the minimum of
    # the remaining medians (a slow, rate-limited router reply would otherwise look like a jump).
    timed = [h for h in responding if h.get("median_ms") is not None]
    eff = [min(x["median_ms"] for x in timed[i:]) for i in range(len(timed))]
    jump, jump_at = 0.0, None
    for i in range(1, len(timed)):
        if eff[i] - eff[i - 1] > jump:
            jump, jump_at = eff[i] - eff[i - 1], (timed[i - 1]["ttl"], timed[i]["ttl"])
    summary["biggest_jump_ms"] = round(jump, 1)
    summary["biggest_jump_between"] = jump_at
    first = responding[0] if responding else None
    summary["first_hop"] = {"ip": first["ip"], "avg_ms": first["avg_ms"], "jitter_ms": first["jitter_ms"], "loss_pct": first["loss_pct"]} if first else None
    return {**tr, "hops": hops, "summary": summary}


# --------------------------------------------------------------------------- regions
def region_scan(regions: list[dict[str, Any]], count: int = 3) -> list[dict[str, Any]]:
    def one(r: dict[str, Any]) -> dict[str, Any]:
        res = tcp_rtt(f"dynamodb.{r['id']}.amazonaws.com", 443, count=count, timeout=2.0)
        return {"id": r["id"], "name": r.get("name", r["id"]), "min_ms": res.get("min_ms"), "median_ms": res.get("median_ms")}

    with cf.ThreadPoolExecutor(max_workers=min(24, len(regions) or 1)) as ex:
        out = list(ex.map(one, regions))
    out.sort(key=lambda x: x["min_ms"] if x["min_ms"] is not None else 1e9)
    return out


# --------------------------------------------------------------------------- Wi-Fi channel analysis
_BLOCKS_5G = [(36, 48), (52, 64), (100, 112), (116, 128), (132, 144), (149, 161), (165, 177)]
DFS_5G = set(range(52, 145))


def _block(ch: int | None) -> tuple[int, int] | None:
    if ch is None:
        return None
    return next((b for b in _BLOCKS_5G if b[0] <= ch <= b[1]), None)


def wifi_channels(w: dict[str, Any]) -> dict[str, Any]:
    """Congestion around the current channel and a cleaner channel suggestion for the router."""
    bss = [b for b in w.get("bss", []) if b.get("channel")]
    my_bssid, my_ch, my_band = w.get("bssid"), w.get("channel"), w.get("band")
    others = [b for b in bss if b["bssid"] != my_bssid]
    out: dict[str, Any] = {"networks_seen": len(bss), "band": my_band, "channel": my_ch, "dfs": bool(my_band == "5 GHz" and my_ch in DFS_5G)}

    def weight(b: dict[str, Any]) -> float:
        return max(0.0, b["rssi"] + 95.0)  # stronger neighbours interfere more

    if my_band == "2.4 GHz" and my_ch:
        near = [b for b in others if b["band"] == "2.4 GHz" and abs(b["channel"] - my_ch) <= 4 and b["rssi"] > -85]
        load = {c: sum(weight(b) for b in others if b["band"] == "2.4 GHz" and abs(b["channel"] - c) <= 4) for c in (1, 6, 11)}
        best = min(load, key=load.get)
        out.update({"overlapping": len(near), "strong_overlapping": sum(1 for b in near if b["rssi"] > -70),
                    "suggest": best if best != my_ch and load[best] < load.get(my_ch, 1e9) * 0.6 else None, "load": load})
    elif my_band == "5 GHz" and my_ch:
        blk = _block(my_ch)
        near = [b for b in others if b["band"] == "5 GHz" and _block(b["channel"]) == blk and b["rssi"] > -85]
        load = {f"{a}-{z}": sum(weight(b) for b in others if b["band"] == "5 GHz" and _block(b["channel"]) == (a, z)) for a, z in ((36, 48), (149, 161))}
        best = min(load, key=load.get)
        cur_key = f"{blk[0]}-{blk[1]}" if blk else None
        out.update({"overlapping": len(near), "strong_overlapping": sum(1 for b in near if b["rssi"] > -70),
                    "suggest": best if cur_key != best and load[best] < load.get(cur_key or "", 1e9) * 0.6 else None, "load": load})
    else:
        out.update({"overlapping": None, "strong_overlapping": None, "suggest": None})
    by_band: dict[str, int] = {}
    for b in bss:
        by_band[b["band"]] = by_band.get(b["band"], 0) + 1
    out["by_band"] = by_band
    return out
