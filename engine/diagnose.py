"""Diagnosis engine: run measurements, then explain WHAT is wrong, WHERE, and HOW to fix it."""

from __future__ import annotations

import concurrent.futures as cf
from typing import Any, Callable

from . import games, probes, system
from .util import LOGS, now, stamp, write_json

SEV_ORDER = {"critical": 0, "warn": 1, "info": 2, "ok": 3}
SEV_PENALTY = {"critical": 22, "warn": 9, "info": 0, "ok": 0}


def targets(state: dict[str, Any], settings: dict[str, Any], cat: dict[str, Any]) -> dict[str, Any]:
    prim = system.primary(state)
    region = settings.get("region")
    return {
        "gateway": prim.get("gateway") if prim else None,
        "region": region,
        "region_name": games.region_name(cat, region),
        "region_host": games.region_host(region),
    }


def measure(state: dict[str, Any], settings: dict[str, Any], cat: dict[str, Any], full: bool = False,
            progress: Callable[[str], None] | None = None,
            step: Callable[[str, str, Any], None] | None = None) -> dict[str, Any]:
    """Run the measurement suite concurrently (~10 s quick, ~25 s full).

    step(key, status, result) reports each measurement as it starts ("run"), finishes ("done", with its
    result) or does not apply ("skip"). Keys: pick (internet anchor), gateway, anchor (internet ping),
    region, region_tcp, udp, dns, mtu, path, bloat (full only), valorant."""
    say = progress or (lambda _m: None)
    tick = step or (lambda _k, _s, _r=None: None)
    prim = system.primary(state)
    tg = targets(state, settings, cat)
    say("Finding a responsive internet anchor...")
    tick("pick", "run", None)
    anchor = probes.pick_anchor()
    tick("pick", "done", anchor)
    # Game servers themselves usually drop ICMP, so trace to the region endpoint (same datacentre, answers pings).
    path_target = tg["region_host"] or anchor
    bundle: dict[str, Any] = {"time": now(), "full": full, "anchor": anchor, "targets": tg, "path_target": path_target}
    say("Measuring gateway, internet, game region, UDP, DNS, MTU and the route hop-by-hop...")
    with cf.ThreadPoolExecutor(max_workers=8) as ex:
        futs = {
            "gateway": ex.submit(probes.ping, tg["gateway"], 60, 20, 800) if tg["gateway"] else None,
            "anchor": ex.submit(probes.ping, anchor, 60, 20, 900),
            "region": ex.submit(probes.ping, tg["region_host"], 40, 30, 1000) if tg["region_host"] else None,
            "region_tcp": ex.submit(probes.tcp_rtt, tg["region_host"], 443, 6) if tg["region_host"] else None,
            "udp": ex.submit(probes.udp_stun, 80, 20),
            "dns": ex.submit(probes.dns_benchmark, (prim or {}).get("dns"), tg["gateway"]),
            "mtu": ex.submit(probes.path_mtu, anchor, (prim or {}).get("mtu")),
            "path": ex.submit(probes.path_analysis, path_target),
        }
        running = {f: k for k, f in futs.items() if f}
        for k, f in futs.items():
            tick(k, "run" if f else "skip", None)
            if not f:
                bundle[k] = None
        try:
            for f in cf.as_completed(running, timeout=120):
                k = running.pop(f)
                try:
                    bundle[k] = f.result()
                except Exception as exc:
                    bundle[k] = {"error": str(exc)}
                tick(k, "done", bundle[k])
        except cf.TimeoutError:
            for f, k in running.items():
                f.cancel()
                bundle[k] = {"error": "timed out"}
                tick(k, "done", bundle[k])
    if full:
        say("Testing bufferbloat + speed (download, then upload)...")
        tick("bloat", "run", None)
        try:
            bundle["bloat"] = probes.bufferbloat(anchor)
        except Exception as exc:
            bundle["bloat"] = {"error": str(exc)}
        tick("bloat", "done", bundle["bloat"])
    if state.get("games", {}).get("valorant", {}).get("installed"):
        tick("valorant", "run", None)
        bundle["valorant"] = games.valorant_logs(3)
        tick("valorant", "done", bundle["valorant"])
    else:
        bundle["valorant"] = None
        tick("valorant", "skip", None)
    for a in state.get("adapters", []):
        if a.get("kind") == "wifi" and (a.get("wlan") or {}).get("connected"):
            bundle["wifi_channels"] = probes.wifi_channels(a["wlan"])
            break
    return bundle


def _f(sev: str, area: str, title: str, detail: str = "", fix: str = "", tweaks: list[str] | None = None) -> dict[str, Any]:
    return {"sev": sev, "area": area, "title": title, "detail": detail, "fix": fix, "tweaks": tweaks or []}


def findings(state: dict[str, Any], b: dict[str, Any], pending: dict[str, list[dict[str, Any]]] | None = None) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    prim = system.primary(state)
    pending = pending or {}

    # ---------------- connection basics
    if not prim:
        return [_f("critical", "Connection", "No active network connection", "Windows has no default route.", "Connect to Wi-Fi or plug in Ethernet.")]
    if prim.get("kind") == "virtual":
        out.append(_f("warn", "Routing", f"Internet traffic goes through virtual adapter '{prim['name']}'",
                      "A VPN/tunnel is the active route. Every packet takes a detour through the VPN server.",
                      "Disconnect the VPN while gaming unless your ISP's route to the game server is worse."))
    if prim.get("kind") == "ethernet":
        mx, link = prim.get("max_speed_mbps"), prim.get("link_mbps") or 0
        if mx and link and link < mx * 0.5:
            forced = "nic_speed" in pending
            out.append(_f("warn", "Ethernet", f"Ethernet links at {link:g} Mbps but the port supports {mx:g} Mbps",
                          "The driver is forced to a lower speed." if forced else
                          "Usually a cable with broken pairs (Cat5/flat cables), a 100 Mbps router port, or a bad connector.",
                          "Apply the fix in Optimize." if forced else "Try a known-good Cat5e/Cat6 cable and another router port.",
                          ["nic_speed"] if forced else []))
    age = prim.get("driver_age_days")
    if age and age > 730:
        out.append(_f("info", "Driver", f"{prim.get('description')} driver is {age // 365} years old",
                      f"Version {prim.get('driver_version')} ({prim.get('driver_date')}).",
                      "Install the latest driver from the chip maker (Intel DSA / Realtek / Killer) - big source of Wi-Fi fixes."))

    # ---------------- Wi-Fi radio
    w = prim.get("wlan") or {}
    if prim.get("kind") == "wifi" and w.get("connected"):
        rssi, band = w.get("rssi"), w.get("band")
        if band == "2.4 GHz":
            out.append(_f("warn", "Wi-Fi", f"Connected on 2.4 GHz ('{w.get('ssid')}')",
                          "2.4 GHz is congested (microwaves, Bluetooth, neighbours) and has higher latency and loss.",
                          "Connect to the router's 5 GHz network; apply 'prefer 5 GHz' + '2.4 GHz fallback' fixes.",
                          ["nic_band", "wifi_2g_fallback"]))
        if rssi is not None:
            if rssi < -75:
                out.append(_f("critical", "Wi-Fi", f"Very weak Wi-Fi signal ({rssi} dBm)",
                              "Below -75 dBm retransmissions and drops are guaranteed.",
                              "Move closer / remove obstacles, add a mesh node, or use Ethernet."))
            elif rssi < -67:
                out.append(_f("warn", "Wi-Fi", f"Weak Wi-Fi signal ({rssi} dBm)",
                              "Gaming wants -65 dBm or better for stable latency.", "Move the router or PC, or use Ethernet."))
        ch = b.get("wifi_channels") or {}
        if ch.get("dfs"):
            out.append(_f("info", "Wi-Fi", f"Router uses DFS channel {ch.get('channel')}",
                          "On DFS channels the router must vacate for 1+ minute if it detects radar - a total dropout.",
                          "Set the router's 5 GHz channel to 36-48 or 149-161."))
        if (ch.get("strong_overlapping") or 0) >= 2:
            sug = ch.get("suggest")
            out.append(_f("warn", "Wi-Fi", f"{ch['strong_overlapping']} strong neighbouring networks share your channel",
                          "Co-channel interference causes retries and jitter spikes.",
                          f"Change the router's channel{' to ' + str(sug) if sug else ''}."))
        if w.get("tx_mbps") and w["tx_mbps"] < 100 and band != "2.4 GHz":
            out.append(_f("info", "Wi-Fi", f"Low Wi-Fi link rate ({w['tx_mbps']:g} Mbps)", "Indicates interference, distance or an old standard.", ""))

    # ---------------- local link / gateway
    gw = b.get("gateway") or {}
    on_wifi = prim.get("kind") == "wifi"
    if gw.get("sent"):
        if gw.get("received", 0) == 0:
            out.append(_f("info", "Router", "Your router does not answer pings", "Local link quality can't be measured directly.", ""))
        elif gw["loss_pct"] > 0:
            out.append(_f("critical" if gw["loss_pct"] >= 2 or on_wifi else "warn", "Local network",
                          f"{gw['loss_pct']:.1f}% loss between this PC and your router",
                          "Loss on the very first hop is inside your home: " + ("Wi-Fi interference/signal/power-save." if on_wifi else "cable, port or NIC."),
                          "Wi-Fi fixes + Game Mode, or use Ethernet." if on_wifi else "Swap the cable / router port.",
                          ["nic_power", "power_wifi", "nic_roaming"] if on_wifi else ["nic_power", "nic_eee"]))
        elif (gw.get("jitter_ms") or 0) > (6 if on_wifi else 2) or (gw.get("p95_ms") or 0) > (25 if on_wifi else 5):
            out.append(_f("warn", "Local network", f"Unstable latency to your router (jitter {gw['jitter_ms']} ms, p95 {gw['p95_ms']} ms)",
                          "Local spikes come from Wi-Fi power-save, background scanning or airtime contention.",
                          "Apply Wi-Fi power fixes and use Game Mode while playing.", ["power_wifi", "nic_mimo_ps", "nic_power"]))

    # ---------------- real loss (UDP) vs ICMP artefacts
    udp, anc = b.get("udp") or {}, b.get("anchor") or {}
    if udp.get("sent") and udp.get("received"):
        if udp["loss_pct"] >= 1:
            out.append(_f("critical", "Internet", f"{udp['loss_pct']:.1f}% real UDP packet loss to the internet",
                          "This is the same kind of traffic games use - players will rubber-band.", "See the path analysis below for where it starts."))
        elif udp["loss_pct"] > 0:
            out.append(_f("warn", "Internet", f"Light UDP packet loss ({udp['loss_pct']:.1f}%)", "Occasional drops; watch it in Live Monitor.", ""))
        if (udp.get("jitter_ms") or 0) > 8:
            out.append(_f("warn", "Internet", f"High UDP jitter ({udp['jitter_ms']} ms)", "Uneven packet timing makes movement feel inconsistent.", ""))
        if anc.get("loss_pct", 0) >= 2 and udp["loss_pct"] == 0 and gw.get("loss_pct", 0) == 0:
            out.append(_f("info", "Internet", f"Ping loss to {anc.get('target')} ({anc['loss_pct']:.0f}%) is ICMP rate-limiting, not real loss",
                          "Real UDP packets got through 100%. Routers deprioritise ping replies.", ""))
    elif udp.get("error"):
        out.append(_f("warn", "Internet", "UDP test could not reach any STUN server", udp["error"], "Check firewall/antivirus or VPN filtering of UDP."))

    # ---------------- path analysis
    path = b.get("path") or {}
    s = path.get("summary") or {}
    if s.get("double_nat"):
        out.append(_f("warn", "Router", "Double NAT detected (two routers in a row)",
                      "Two routers both translate addresses: extra latency, strict NAT type, worse matchmaking/voice.",
                      "Put the ISP modem/ONT in bridge mode, or the second router in access-point mode (see Router Advisor)."))
    if s.get("cgnat"):
        out.append(_f("info", "ISP", "Your ISP uses carrier-grade NAT (shared public IP)", "Can cause strict NAT type for peer-to-peer features.",
                      "Ask your ISP for a public IPv4 address if party/voice chat is affected."))
    if s.get("tunnel"):
        out.append(_f("info", "ISP", "Your ISP tunnels IPv4 over IPv6 (DS-Lite/464XLAT)", "This reduces the usable MTU below 1500 bytes.", "", ["ip_mtu"]))
    onset = s.get("loss_onset")
    if onset:
        where = {"home": "inside your home network", "isp-private": "inside your ISP", "cgnat": "inside your ISP (CGNAT)",
                 "tunnel": "inside your ISP", "internet": "past your ISP (internet backbone / game provider)"}.get(onset["kind"], "on the route")
        # Confirm with independent evidence: UDP, or direct pings to the same host (not the anchor - it rate-limits ICMP).
        same = b.get("region") if b.get("path_target") and b.get("path_target") == (b.get("targets") or {}).get("region_host") else None
        confirmed = (udp.get("loss_pct") or 0) >= 1 or ((same or {}).get("loss_pct") or 0) >= 1
        if confirmed:
            out.append(_f("critical", "Route", f"Packet loss starts at hop {onset['ttl']} ({onset['ip']}) - {where}",
                          f"{s.get('final_loss')}% loss reaches the destination and every hop after {onset['ip']} shows it.",
                          "Home: fix Wi-Fi/cable/router. ISP: report it with this hop list (Lab > Path analysis)."))
        else:
            out.append(_f("info", "Route", f"Brief loss seen from hop {onset['ttl']} during the route test (not confirmed)",
                          f"The route test saw {s.get('final_loss')}% loss, but direct pings to the same server and the UDP test lost nothing - "
                          "momentary, or the server limiting replies.", "If games still stutter, run Live Monitor while playing."))
    if (s.get("biggest_jump_ms") or 0) > 40 and s.get("biggest_jump_between"):
        a_, z_ = s["biggest_jump_between"]
        out.append(_f("info", "Route", f"+{s['biggest_jump_ms']} ms added between hop {a_} and {z_}",
                      "A long-distance link or congested peering point.", "If the game server is nearby, this is ISP routing - report it or try a gaming VPN."))

    # ---------------- region latency
    reg = b.get("region_tcp") or {}
    if reg.get("min_ms") and reg["min_ms"] > 90:
        out.append(_f("info", "Game server", f"{b['targets'].get('region_name')} region is {reg['min_ms']:.0f} ms away",
                      "That's the floor no setting can lower.", "Pick the nearest region in Settings (it can auto-detect)."))

    # ---------------- MTU / DNS / bufferbloat
    m = b.get("mtu") or {}
    if m.get("pmtud_blackhole"):
        out.append(_f("critical", "MTU", f"MTU black hole: packets over {m['path_mtu']} bytes silently vanish",
                      "Large packets are dropped without the 'fragmentation needed' reply Windows relies on.", "Apply the MTU fix.", ["ip_mtu"]))
    elif m.get("path_mtu") and prim.get("mtu") and m["path_mtu"] < prim["mtu"] and not m.get("capped_by_local"):
        src = f" (reported by {m['frag_needed_from']})" if m.get("frag_needed_from") else ""
        out.append(_f("info", "MTU", f"Path MTU is {m['path_mtu']} (your adapter uses {prim['mtu']})",
                      f"The ISP path signals the limit{src}, so Windows copes, but matching it avoids fragmentation.", "Apply the MTU fix.", ["ip_mtu"]))
    dns = b.get("dns") or []
    if isinstance(dns, list) and dns:
        cur = [r for r in dns if r["provider"] == "Current"]
        if cur and not cur[0]["healthy"]:
            out.append(_f("critical", "DNS", f"Your DNS server {cur[0]['server']} is failing ({cur[0]['failures']}/{cur[0]['sent']} lookups)",
                          "Logins and matchmaking can hang.", "Apply the DNS fix.", ["dns_fastest"]))
        elif cur and cur[0]["median_ms"] and dns[0]["median_ms"] and cur[0]["median_ms"] > max(40, dns[0]["median_ms"] * 2):
            out.append(_f("warn", "DNS", f"Slow DNS ({cur[0]['median_ms']} ms vs {dns[0]['median_ms']} ms for {dns[0]['server']})",
                          "Doesn't change in-game ping but slows logins/queue pops.", "Apply the DNS fix.", ["dns_fastest"]))
    bl = b.get("bloat") or {}
    for phase in ("download", "upload"):
        g = bl.get(f"{phase}_grade")
        if g in ("C", "D", "F"):
            fix = ("Game Mode's upload shaper removes this for uploads from this PC (Game Mode > C measures before/after). "
                   "For other devices at home: SQM / Smart Queue (fq_codel/CAKE) on the router." if phase == "upload" else
                   "Enable SQM / Smart Queue (fq_codel/CAKE) on the router at ~90% of line speed; pause big downloads while playing.")
            out.append(_f("critical" if g in ("D", "F") else "warn", "Bufferbloat",
                          f"Bufferbloat grade {g} on {phase} (+{bl.get(f'{phase}_delta_ms')} ms under load)",
                          f"When anything {'downloads' if phase == 'download' else 'uploads'} on your network, game ping jumps.",
                          fix, ["bg_delivery_opt"] if phase == "upload" else []))

    # ---------------- power + background
    pw = state.get("power", {})
    if pw.get("on_ac") is False:
        out.append(_f("info", "Power", "Running on battery", "Laptops throttle Wi-Fi and CPU on battery.", "Plug in for ranked games."))
    run_bg = [n for n in ("DoSvc", "BITS") if state.get("services", {}).get(n, {}).get("status") == "Running"]
    if run_bg:
        out.append(_f("info", "Background", f"Background transfer services running: {', '.join(run_bg)}",
                      "They download/upload updates whenever they like.", "Use Game Mode to pause them while you play."))

    # ---------------- game evidence
    val = b.get("valorant") or {}
    if val.get("burst_events"):
        bloated = any(f["area"] == "Bufferbloat" and f["sev"] == "critical" for f in out)
        if bloated:
            fix = ("Most likely the bufferbloat above: any upload stalls your game packets. Game Mode's upload shaper fixes it "
                   "for this PC; SQM on the router fixes it for every device at home.")
        elif on_wifi:
            fix = "Bursts roughly every minute are Wi-Fi background scans - start Game Mode before playing."
        else:
            fix = "Run Live Monitor during a match: loss at the router = home network, loss only beyond = ISP."
        age = val.get("newest_log_age_days")
        old = age is not None and age > 14
        when = f"in your last {val.get('logs_found')} sessions" + (f" (latest {age:.0f} days ago)" if age is not None and age >= 1 else "")
        sev = "info" if old else ("warn" if val["burst_events"] < 50 else "critical")
        stalls = val.get("stall_events") or 0
        bursts = val["burst_events"] - stalls
        kinds = f"{bursts} time{'s' if bursts != 1 else ''} several packets were lost within a second"
        if stalls:
            kinds += (f", {stalls} time{'s' if stalls != 1 else ''} nothing arrived at all for a moment "
                      f"(longest {val.get('stall_max_s') or 0:.2f} s)")
        out.append(_f(sev, "VALORANT", f"VALORANT logged {val['burst_events']} 'Burst Loss' events {when}",
                      f"{kinds}; at least {val['burst_packets']} packets in all. "
                      f"Average in-game loss {val.get('avg_loss_pct', '?')}% over {val.get('play_minutes', '?')} min of play."
                      + (" This data is old - play a match to refresh it." if old else ""), fix))

    # ---------------- pending optimisations
    if pending:
        from .tweaks import BY_ID
        names = [BY_ID[t].title for t in sorted(pending) if t in BY_ID]
        out.append(_f("info", "Optimize", f"{len(pending)} recommended fixes not applied yet", "; ".join(names), "Open Optimize to review and apply them."))
    if not [x for x in out if x["sev"] in ("critical", "warn")]:
        out.append(_f("ok", "Overall", "No network problems detected", "Your connection looks clean right now.", ""))
    out.sort(key=lambda x: SEV_ORDER[x["sev"]])
    return out


def verdict(fs: list[dict[str, Any]]) -> tuple[int, str]:
    score = max(0, 100 - sum(SEV_PENALTY[f["sev"]] for f in fs))
    worst = next((f for f in fs if f["sev"] in ("critical", "warn")), None)
    if not worst:
        return score, "Connection looks healthy."
    return score, f"Main issue: {worst['title']}"


def save_report(state: dict[str, Any], bundle: dict[str, Any], fs: list[dict[str, Any]]) -> str:
    path = LOGS / f"report_{stamp()}.json"
    slim_state = {k: v for k, v in state.items() if k not in ("adapters",)}
    slim_state["adapters"] = [{k: v for k, v in a.items() if k not in ("advanced",)} for a in state.get("adapters", [])]
    write_json(path, {"state": slim_state, "measurements": bundle, "findings": fs, "verdict": verdict(fs)})
    return str(path)
