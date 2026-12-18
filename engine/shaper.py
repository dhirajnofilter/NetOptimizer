"""Upload shaper - the gaming profile's fix for upload bufferbloat.

Why: when anything on the PC uploads at full speed (cloud sync, a browser upload, clip sharing),
the modem/ISP queue fills and every game packet waits behind it. Measured on a real 100 Mbps line:
+130..+400 ms of extra ping. Capping all *non-game* upload a little below the line's capacity
keeps that queue empty: +2..+7 ms, while background uploads still run at the capped speed.

How (Windows Policy-based QoS, enforced by the QoS Packet Scheduler / pacer.sys):
  * NetOptGM_Shaper  -Default policy (everything no other policy matches) with a throttle, at
                     -Precedence 0. Measured: with equal precedence the winner between an app
                     policy and the default policy is effectively random, so the explicit
                     precedence is what makes the game exemption reliable.
  * NetOptGM_<exe>   games (and optionally voice chat) at precedence 200 -> never throttled,
                     for UDP and TCP alike.
  * NetOptGM_DNS     DNS lookups exempt.
The throttle is shared by all matching connections (aggregate, not per connection), also applies
to connections that were already open, and only affects outgoing traffic.
Every policy lives in the ActiveStore only: never written to disk, gone after a reboot - so a
crash can never leave the cap behind for longer than one boot.
"""

from __future__ import annotations

import time
from typing import Any, Callable

from . import probes, system
from .util import STATE, log, now, ps_quote, read_json, run_ps_text, write_json

PREFIX = "NetOptGM_"
SHAPER = PREFIX + "Shaper"
VOICE_APPS = ("Discord.exe", "DiscordPTB.exe", "DiscordCanary.exe", "ts3client_win64.exe", "TeamSpeak.exe", "mumble.exe")
DEFAULT_PCT = 60
PCT_STEPS = (40, 50, 60, 70, 80, 90)
CAL_FILE = STATE / "shaper.json"
MARKER = STATE / "shaper_active.json"  # exists while session policies may be present
LAST_DIAG = STATE / "last_diagnosis.json"
FALLBACK_MAX_AGE = 14 * 86400


# --------------------------------------------------------------------------- network identity + calibration
def network_id(state: dict[str, Any]) -> tuple[str | None, str]:
    """(key, label) of the current internet connection; calibrations are stored per network."""
    a = system.primary(state)
    if not a:
        return None, "no connection"
    ssid = (a.get("wlan") or {}).get("ssid") if a.get("kind") == "wifi" else None
    key = "|".join([a["guid"], a.get("gateway") or "", ssid or ""])
    where = f"Wi-Fi '{ssid}'" if ssid else f"{system.label(a)}" + (f" via {a['gateway']}" if a.get("gateway") else "")
    return key, where


def calibrations() -> dict[str, Any]:
    d = read_json(CAL_FILE, {})
    return d if isinstance(d, dict) else {}


def calibration_for(state: dict[str, Any]) -> dict[str, Any] | None:
    key, _ = network_id(state)
    rec = calibrations().get(key or "")
    return rec if isinstance(rec, dict) and rec.get("up_mbps") else None


def _fallback_capacity(state: dict[str, Any]) -> float | None:
    """Upload speed from the last full diagnosis on the same connection (if recent)."""
    last = read_json(LAST_DIAG)
    if not isinstance(last, dict) or last.get("primary") != state.get("primary"):
        return None
    if time.time() - (last.get("ts") or 0) > FALLBACK_MAX_AGE:
        return None
    up = ((last.get("bundle") or {}).get("bloat") or {}).get("upload") or {}
    v = up.get("mbps")
    return float(v) if isinstance(v, (int, float)) and v > 0.5 else None


def clamp_pct(v: Any) -> int:
    try:
        return max(30, min(95, int(v)))
    except (TypeError, ValueError):
        return DEFAULT_PCT


def session_cap(state: dict[str, Any], settings: dict[str, Any]) -> tuple[int | None, str]:
    """(cap in bit/s, explanation) for this network, or (None, why not)."""
    pct = clamp_pct(settings.get("shaper_pct", DEFAULT_PCT))
    cal = calibration_for(state)
    if cal:
        cap_mbps, src = float(cal["up_mbps"]), "calibrated"
    else:
        fb = _fallback_capacity(state)
        if not fb:
            return None, "not calibrated for this network yet (Game Mode > C)"
        cap_mbps, src = fb, "from the last speed test"
    shaped = max(0.5, cap_mbps * pct / 100.0)
    return int(shaped * 1e6), f"{shaped:.1f} Mbps = {pct}% of {cap_mbps:.1f} Mbps upload ({src})"


def pacer_ok(state: dict[str, Any]) -> bool:
    """The QoS Packet Scheduler must be bound to the adapter, otherwise throttles do nothing."""
    a = system.primary(state)
    if not a:
        return False
    b = a.get("bindings") or {}
    return bool(b.get("ms_pacer", True))  # unknown (virtual adapter) -> assume yes


# --------------------------------------------------------------------------- policies
def _new_policy(name: str, match: str, action: str, precedence: int) -> str:
    return (f"New-NetQosPolicy -Name {ps_quote(name)} -PolicyStore ActiveStore {match} -NetworkProfile All "
            f"-Precedence {precedence} {action} -ErrorAction Stop | Out-Null")


def _exempt_lines(exes: list[str]) -> list[str]:
    """One guarded line per program; failures are reported as '@@FAIL <exe> <reason>' (never abort the script)."""
    out = []
    for exe in exes:
        name = PREFIX + exe
        create = _new_policy(name, f"-AppPathNameMatchCondition {ps_quote(exe)} -IPProtocolMatchCondition Both", "-DSCPAction 46", 200)
        out.append("try { if (-not (Get-NetQosPolicy -PolicyStore ActiveStore -Name " + ps_quote(name) + " -ErrorAction SilentlyContinue)) { "
                   + create + " } } catch { if ($_.Exception.Message -notmatch 'exist') { Write-Output ('@@FAIL ' + "
                   + ps_quote(exe) + " + ' ' + $_.Exception.Message) } }")
    return out


def _failed(out: str) -> list[str]:
    return [ln[7:].split(" ", 1)[0] for ln in out.splitlines() if ln.startswith("@@FAIL ")]


_REMOVE = ("$n = 0\nforeach ($st in @('ActiveStore', 'localhost')) {\n"
           "  foreach ($p in @(Get-NetQosPolicy -PolicyStore $st -ErrorAction SilentlyContinue | Where-Object { $_.Name -like '"
           + PREFIX.lower() + "*' })) {\n"
           "    Remove-NetQosPolicy -Name $p.Name -PolicyStore $st -Confirm:$false -ErrorAction SilentlyContinue; $n++ }\n}\n")


def apply(cap_bps: int, exempt: list[str]) -> tuple[bool, str, list[str]]:
    """Install the shaper + exemptions (replacing any previous session policies).
    Returns (ok, message, programs whose exemption could not be created)."""
    write_json(MARKER, {"since": now(), "cap_bps": cap_bps})
    lines = [_REMOVE,
             _new_policy(SHAPER, "-Default", f"-ThrottleRateActionBitsPerSecond {int(cap_bps)}", 0),
             "try { " + _new_policy(PREFIX + "DNS", "-IPPortMatchCondition 53 -IPProtocolMatchCondition Both", "-DSCPAction 46", 200)
             + " } catch { Write-Output ('@@FAIL DNS ' + $_.Exception.Message) }",
             *_exempt_lines(_uniq(exempt)), "'OK'"]
    rc, out, err = run_ps_text("\n".join(lines), timeout=90)
    if rc == 0 and out.strip().endswith("OK"):
        return True, "active", _failed(out)
    log(f"shaper apply failed rc={rc}: {err.strip()[:400]}")
    remove()
    return False, (err.strip().splitlines() or [f"exit code {rc}"])[-1][:200], []


def add_exemptions(exes: list[str]) -> list[str]:
    """Exempt more programs during a session. Returns the ones that failed."""
    exes = _uniq(exes)
    if not exes:
        return []
    rc, out, err = run_ps_text("\n".join(_exempt_lines(exes) + ["'OK'"]), timeout=60)
    if rc != 0:
        log(f"shaper exemption failed: {err.strip()[:300]}")
        return exes
    return _failed(out)


def remove() -> int:
    rc, out, err = run_ps_text(_REMOVE + "\"$n\"", timeout=60)
    try:
        MARKER.unlink()
    except OSError:
        pass
    try:
        return int(out.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return 0


def maybe_leftover() -> bool:
    return MARKER.exists()


def active() -> list[dict[str, Any]]:
    script = ("Get-NetQosPolicy -PolicyStore ActiveStore -ErrorAction SilentlyContinue | Where-Object { $_.Name -like '"
              + PREFIX.lower() + "*' } | ForEach-Object { '{0}|{1}' -f $_.Name, $_.ThrottleRateActionBitsPerSecond }")
    rc, out, _ = run_ps_text(script, timeout=60)
    res = []
    for ln in out.splitlines():
        if "|" in ln:
            n, t = ln.rsplit("|", 1)
            res.append({"name": n.strip(), "throttle_bps": int(t) if t.strip().isdigit() else None})
    return res


def _uniq(items: list[str]) -> list[str]:
    seen, out = set(), []
    for x in items:
        if x and x.lower() not in seen:
            seen.add(x.lower())
            out.append(x)
    return out


# --------------------------------------------------------------------------- calibration
def calibrate(state: dict[str, Any], pct: int, target: str | None = None,
              say: Callable[[str], None] | None = None) -> dict[str, Any]:
    """Measure upload capacity + upload lag, then prove the shaper on this line. Needs admin."""
    say = say or (lambda m: None)
    key, where = network_id(state)
    if not key:
        return {"ok": False, "error": "No internet connection."}
    if not pacer_ok(state):
        return {"ok": False, "error": "The QoS Packet Scheduler is turned off on this adapter (Optimize can turn it back on)."}
    pct = clamp_pct(pct)
    target = probes.resolve(target) or probes.pick_anchor()
    say("Measuring idle latency...")
    idle = probes.ping(target, count=30, interval_ms=40, timeout_ms=800)
    base = idle.get("median_ms")
    if base is None:
        return {"ok": False, "error": f"{target} does not answer pings."}
    say("Uploading at full speed for 8 s (measures your upload speed and upload lag)...")
    before = probes._loaded_phase(target, probes._upload_worker, 8.0, streams=2)
    cap = before.get("mbps")
    if not cap or cap < 0.5:
        return {"ok": False, "error": "The upload test could not send data (upload servers unreachable?)."}
    shaped = round(cap * pct / 100.0, 1)
    ok, msg, _ = apply(int(shaped * 1e6), [])
    if not ok:
        return {"ok": False, "error": f"Could not create the shaper policy: {msg}"}
    try:
        time.sleep(1.5)
        say(f"Uploading again with the shaper at {shaped} Mbps (8 s)...")
        after = probes._loaded_phase(target, probes._upload_worker, 8.0, streams=2)
    finally:
        remove()

    def lag(ph: dict[str, Any]) -> float | None:
        m = ph.get("median_ms")
        return round(max(0.0, m - base), 1) if m is not None else None

    rec = {"ok": True, "network": key, "label": where, "up_mbps": cap, "pct": pct, "cap_mbps": shaped,
           "shaped_mbps": after.get("mbps"), "idle_ms": base, "before_ms": lag(before), "after_ms": lag(after),
           "before_p95_ms": before.get("p95_ms"), "after_p95_ms": after.get("p95_ms"),
           "target": target, "time": now(), "ts": time.time()}
    allc = calibrations()
    allc[key] = rec
    write_json(CAL_FILE, allc)
    log(f"shaper calibration {where}: up {cap} Mbps, lag {rec['before_ms']} -> {rec['after_ms']} ms at {shaped} Mbps")
    return rec
