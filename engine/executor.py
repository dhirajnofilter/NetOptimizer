"""Apply / restore individual changes and read their live state.

Every change is (kind, params, value). `value` is a state dict whose shape depends on kind:
  reg       {"exists", "value", "type"}          nicadv    {"value"}
  power     {"value"}                             mtu       {"value"}
  metric    {"auto", "value"}                     dns       {"mode": dhcp|static, "servers"}
  qos       {"exists", "app", "proto", "dscp", "profile"}
  service   {"start_type", "running"}             wlanprofile {"mode": auto|manual}
  teredo    {"type"}                              offload   {"value"}
  udp       {"value"}                             ini       {"exists", "value"}
  binding   {"enabled"}                           firewall_cleanup {}
  tcp       {"value"}  (params.setting: congestion | autotuning)
Apply uses the change's target; restore uses the journalled original. Same code path.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from . import games, registry, system, winapi
from .util import STATE, log, run, run_ps_file, stamp

PS_KINDS = {"nicadv", "metric", "dns", "qos", "service", "offload", "binding", "firewall_cleanup"}

POWER_LABELS = {
    system.PWR_WIFI[1]: {0: "Max Performance", 1: "Low Power Saving", 2: "Medium Power Saving", 3: "Max Power Saving"},
    system.PWR_ASPM[1]: {0: "Off", 1: "Moderate savings", 2: "Max savings"},
    system.PWR_USB[1]: {0: "Disabled", 1: "Enabled"},
}


# --------------------------------------------------------------------------- live state
def current(kind: str, params: dict[str, Any], state: dict[str, Any]) -> dict[str, Any] | None:
    """Read the live value of a change target (None = cannot tell / target missing)."""
    try:
        if kind == "reg":
            v = registry.reg_get(params["path"], params["name"])
            return None if v.get("exists") is None else {k: v[k] for k in ("exists", "value", "type")}
        if kind == "power":
            ac, dc = winapi.read_power(params["scheme"], params["sub"], params["setting"])
            v = ac if params["mode"] == "ac" else dc
            return None if v is None else {"value": v}
        if kind == "ini":
            v = games.ini_get(params["path"], params["key"])
            return None if v.get("exists") is None else v
        a = system.adapter(state, params.get("guid")) if params.get("guid") else None
        if kind == "nicadv":
            if not a:
                return None
            p = next((x for x in a.get("advanced", []) if x.get("kw", "").lower() == params["keyword"].lower()), None)
            return {"value": str(p["value"])} if p else None
        if kind == "mtu":
            return {"value": a.get("mtu")} if a else None
        if kind == "metric":
            return {"auto": bool(a.get("auto_metric")), "value": a.get("metric")} if a else None
        if kind == "dns":
            return {"mode": a.get("dns_mode"), "servers": list(a.get("dns") or [])} if a else None
        if kind == "binding":
            if not a or params["component"] not in a.get("bindings", {}):
                return None
            return {"enabled": bool(a["bindings"][params["component"]])}
        if kind == "qos":
            q = next((x for x in state.get("qos", []) if x["name"].lower() == params["name"].lower()), None)
            if not q:
                return {"exists": False}
            return {"exists": True, "app": q["app"], "proto": q["proto"], "dscp": q["dscp"], "profile": q["profile"]}
        if kind == "service":
            s = state.get("services", {}).get(params["name"])
            return {"start_type": s["start_type"], "running": s["status"] == "Running"} if s else None
        if kind == "wlanprofile":
            for ad in state.get("adapters", []):
                for p in (ad.get("wlan") or {}).get("profiles", []):
                    if p["name"] == params["profile"]:
                        return {"mode": p.get("mode")}
            return None
        if kind == "teredo":
            t = state.get("teredo")
            return {"type": t.lower()} if t else None
        if kind == "offload":
            v = state.get("offload", {}).get(params["setting"])
            return {"value": v} if v else None
        if kind == "udp":
            v = state.get("udp", {}).get(params["param"])
            return {"value": v} if v else None
        if kind == "tcp":
            v = state.get("tcp", {}).get(params["setting"])
            return {"value": str(v).lower()} if v else None
        if kind == "firewall_cleanup":
            n = state.get("legacy_firewall_rules")
            return None if n is None else {"count": n}
    except Exception as exc:  # never let a read crash the UI
        log(f"current({kind}) failed: {exc}")
    return None


def same(kind: str, a: dict[str, Any] | None, b: dict[str, Any] | None) -> bool:
    if a is None or b is None:
        return False
    if kind in ("reg", "ini"):
        return registry.same_value(a, b)
    if kind == "metric":
        if a.get("auto") or b.get("auto"):
            return bool(a.get("auto")) == bool(b.get("auto"))
        return a.get("value") == b.get("value")
    if kind == "dns":
        if a.get("mode") == "dhcp" or b.get("mode") == "dhcp":
            return a.get("mode") == b.get("mode")
        return list(a.get("servers") or [])[:2] == list(b.get("servers") or [])[:2]
    if kind == "qos":
        if not a.get("exists") or not b.get("exists"):
            return bool(a.get("exists")) == bool(b.get("exists"))
        return (str(a.get("app")).lower(), int(a.get("dscp", -1)), str(a.get("profile")).lower()) == \
               (str(b.get("app")).lower(), int(b.get("dscp", -1)), str(b.get("profile")).lower())
    if kind == "service":
        return str(a.get("start_type")).lower() == str(b.get("start_type")).lower() and bool(a.get("running")) == bool(b.get("running"))
    if kind == "firewall_cleanup":
        return (a.get("count") or 0) == (b.get("count") or 0)
    if kind in ("teredo", "offload", "udp", "tcp", "wlanprofile", "nicadv", "power", "mtu"):
        ka = next(iter(a.values()), None)
        kb = next(iter(b.values()), None)
        return str(ka).lower() == str(kb).lower()
    return a == b


def describe(kind: str, v: dict[str, Any] | None, params: dict[str, Any] | None = None) -> str:
    if v is None:
        return "?"
    params = params or {}
    if kind in ("reg", "ini"):
        return f"{v.get('value')}" if v.get("exists") else "(not set)"
    if kind == "power":
        return POWER_LABELS.get(params.get("setting", ""), {}).get(v.get("value"), str(v.get("value")))
    if kind == "metric":
        return f"automatic ({v.get('value')})" if v.get("auto") else str(v.get("value"))
    if kind == "dns":
        return "automatic (DHCP)" if v.get("mode") == "dhcp" else ", ".join(v.get("servers") or [])
    if kind == "qos":
        return f"DSCP {v.get('dscp')} on {v.get('profile')}" if v.get("exists") else "(none)"
    if kind == "service":
        return f"{v.get('start_type')}, {'running' if v.get('running') else 'stopped'}"
    if kind == "binding":
        return "enabled" if v.get("enabled") else "disabled"
    if kind == "firewall_cleanup":
        return f"{v.get('count', 0)} rules"
    return str(next(iter(v.values()), "?"))


# --------------------------------------------------------------------------- execution
def _q(s: Any) -> str:
    return "'" + str(s).replace("'", "''") + "'"


def _ps_fragment(op: dict[str, Any]) -> str:
    k, p, v = op["kind"], op["params"], op["value"]
    get_a = f"$a = Get-AdapterByGuid {_q(p.get('guid', ''))}"
    if k == "nicadv":
        return f"{get_a}\nSet-NetAdapterAdvancedProperty -Name $a.Name -RegistryKeyword {_q(p['keyword'])} -RegistryValue {_q(v['value'])} -NoRestart -ErrorAction Stop"
    if k == "metric":
        if v.get("auto"):
            return f"{get_a}\nSet-NetIPInterface -InterfaceIndex $a.ifIndex -AddressFamily IPv4 -AutomaticMetric Enabled -ErrorAction Stop"
        return f"{get_a}\nSet-NetIPInterface -InterfaceIndex $a.ifIndex -AddressFamily IPv4 -InterfaceMetric {int(v['value'])} -ErrorAction Stop"
    if k == "dns":
        if v.get("mode") == "dhcp" or not v.get("servers"):
            return f"{get_a}\nSet-DnsClientServerAddress -InterfaceIndex $a.ifIndex -ResetServerAddresses -ErrorAction Stop"
        servers = ",".join(_q(s) for s in v["servers"])
        return f"{get_a}\nSet-DnsClientServerAddress -InterfaceIndex $a.ifIndex -ServerAddresses @({servers}) -ErrorAction Stop"
    if k == "qos":
        rm = f"Get-NetQosPolicy -Name {_q(p['name'])} -ErrorAction SilentlyContinue | Remove-NetQosPolicy -Confirm:$false -ErrorAction Stop"
        if not v.get("exists"):
            return rm
        proto = v.get("proto") or "Both"
        prof = v.get("profile") or "All"
        return (f"{rm}\nNew-NetQosPolicy -Name {_q(p['name'])} -AppPathNameMatchCondition {_q(v['app'])} "
                f"-IPProtocolMatchCondition {proto} -NetworkProfile {prof} -DSCPAction {int(v.get('dscp', 46))} -ErrorAction Stop | Out-Null")
    if k == "service":
        lines = [f"Set-Service -Name {_q(p['name'])} -StartupType {v.get('start_type') or 'Manual'} -ErrorAction Stop"]
        if v.get("running"):
            lines.append(f"Start-Service -Name {_q(p['name'])} -ErrorAction Stop")
        else:
            lines.append(f"$s = Get-Service -Name {_q(p['name'])}; if ($s.Status -ne 'Stopped') {{ Stop-Service -Name {_q(p['name'])} -Force -ErrorAction Stop }}")
        return "\n".join(lines)
    if k == "offload":
        return f"Set-NetOffloadGlobalSetting -{p['setting']} {v['value']} -ErrorAction Stop"
    if k == "binding":
        verb = "Enable" if v.get("enabled") else "Disable"
        return f"{get_a}\n{verb}-NetAdapterBinding -Name $a.Name -ComponentID {_q(p['component'])} -ErrorAction Stop"
    if k == "firewall_cleanup":
        return f"Get-NetFirewallRule -DisplayName {_q(p['pattern'])} -ErrorAction SilentlyContinue | Remove-NetFirewallRule -ErrorAction Stop"
    raise ValueError(f"unknown PowerShell kind {k}")


_PS_HEADER = r"""$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
try { [Console]::OutputEncoding = New-Object System.Text.UTF8Encoding $false } catch {}
function Emit([string]$id, [bool]$ok, [string]$msg) {
    $o = [ordered]@{ id = $id; ok = $ok; msg = $msg }
    Write-Output ('@@R ' + ($o | ConvertTo-Json -Compress))
}
function Get-AdapterByGuid([string]$g) {
    $x = Get-NetAdapter -IncludeHidden -ErrorAction SilentlyContinue | Where-Object { ([string]$_.InterfaceGuid).ToUpper() -eq $g.ToUpper() } | Select-Object -First 1
    if (-not $x) { throw "Network adapter $g not found" }
    return $x
}
function Restart-AdapterSafe([string]$g) {
    $a = Get-AdapterByGuid $g
    if ($a.Status -eq 'Disabled') { return }
    $wasUp = $a.Status -eq 'Up'
    Restart-NetAdapter -Name $a.Name -Confirm:$false -ErrorAction Stop
    if (-not $wasUp) { return }
    for ($w = 0; $w -lt 30; $w++) {
        Start-Sleep -Milliseconds 700
        $s = Get-NetAdapter -Name $a.Name -ErrorAction SilentlyContinue
        if ($s -and $s.Status -eq 'Up') {
            $ip = Get-NetIPAddress -InterfaceIndex $s.ifIndex -AddressFamily IPv4 -ErrorAction SilentlyContinue | Where-Object { $_.IPAddress -notlike '169.254.*' }
            if ($ip) { return }
        }
    }
}
"""


def _run_ps_batch(items: list[tuple[str, str]], timeout: float = 240.0) -> dict[str, tuple[bool, str]]:
    """items: [(id, fragment)] -> {id: (ok, msg)}"""
    if not items:
        return {}
    body = [_PS_HEADER]
    for rid, frag in items:
        indented = "\n".join("    " + ln for ln in frag.splitlines())
        body.append(f"try {{\n{indented}\n    Emit {_q(rid)} $true ''\n}} catch {{ Emit {_q(rid)} $false $_.Exception.Message }}\n")
    tmp_dir = STATE / "tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    script = tmp_dir / f"batch_{stamp()}_{id(items)}.ps1"
    script.write_text("\n".join(body), encoding="utf-8-sig")
    rc, out, err = run_ps_file(script, timeout=timeout)
    results: dict[str, tuple[bool, str]] = {}
    import json as _json
    for line in out.splitlines():
        if line.startswith("@@R "):
            try:
                d = _json.loads(line[4:])
                results[str(d["id"])] = (bool(d["ok"]), str(d.get("msg") or ""))
            except ValueError:
                continue
    for rid, _ in items:
        if rid not in results:
            results[rid] = (False, (err.strip() or f"PowerShell exited with {rc}")[:300])
    try:
        script.unlink()
    except OSError:
        pass
    return results


def _alias(state: dict[str, Any], guid: str) -> str:
    a = system.adapter(state, guid)
    if not a:
        raise RuntimeError(f"adapter {guid} not found")
    return a["name"]


def _native(op: dict[str, Any], state: dict[str, Any]) -> None:
    k, p, v = op["kind"], op["params"], op["value"]
    if k == "reg":
        registry.reg_apply_state(p["path"], p["name"], v, p.get("type", "DWORD"))
        return
    if k == "ini":
        games.ini_set(p["path"], p["key"], v.get("value") if v.get("exists") else None)
        return
    if k == "power":
        flag = "/setacvalueindex" if p["mode"] == "ac" else "/setdcvalueindex"
        cmd = ["powercfg", flag, p["scheme"], p["sub"], p["setting"], str(int(v["value"]))]
    elif k == "mtu":
        cmd = f'netsh interface ipv4 set subinterface "{_alias(state, p["guid"])}" mtu={int(v["value"])} store=persistent'
    elif k == "wlanprofile":
        name = p["profile"].replace('"', "")
        cmd = f'netsh wlan set profileparameter name="{name}" connectionmode={v["mode"]}'
    elif k == "teredo":
        cmd = ["netsh", "interface", "teredo", "set", "state", f"type={v['type']}"]
    elif k == "udp":
        cmd = ["netsh", "int", "udp", "set", "global", f"{p['param']}={v['value']}"]
    elif k == "tcp":
        val = str(v["value"]).lower()
        if not val.isalnum():
            raise ValueError(f"bad TCP value {val!r}")
        if p["setting"] == "congestion":
            cmd = ["netsh", "int", "tcp", "set", "supplemental", "template=internet", f"congestionprovider={val}"]
        elif p["setting"] == "autotuning":
            cmd = ["netsh", "int", "tcp", "set", "global", f"autotuninglevel={val}"]
        else:
            raise ValueError(f"unknown TCP setting {p['setting']}")
    else:
        raise ValueError(f"unknown kind {k}")
    rc, out, err = run(cmd, timeout=30)
    if rc != 0:
        raise RuntimeError((out.strip() or err.strip() or f"exit code {rc}")[:300])


def execute(ops: list[dict[str, Any]], state: dict[str, Any], restart: bool = True) -> list[dict[str, Any]]:
    """Run ops [{key, kind, params, value, restart_adapter?}] -> [{key, ok, msg}] (same order)."""
    results: dict[int, tuple[bool, str]] = {}
    ps_items: list[tuple[str, str]] = []
    restart_guids: list[str] = []
    power = dns = False
    for i, op in enumerate(ops):
        if op.get("restart_adapter") and op["restart_adapter"] not in restart_guids:
            restart_guids.append(op["restart_adapter"])
        power |= op["kind"] == "power"
        dns |= op["kind"] == "dns"
        if op["kind"] in PS_KINDS:
            try:
                ps_items.append((str(i), _ps_fragment(op)))
            except Exception as exc:
                results[i] = (False, str(exc))
            continue
        try:
            _native(op, state)
            results[i] = (True, "")
        except Exception as exc:
            results[i] = (False, str(exc))

    if restart:
        for g in restart_guids:
            ps_items.append((f"restart:{g}", f"Restart-AdapterSafe {_q(g)}"))
    ps_res = _run_ps_batch(ps_items)
    for rid, res in ps_res.items():
        if not rid.startswith("restart:"):
            results[int(rid)] = res
        elif not res[0]:
            log(f"adapter restart {rid} failed: {res[1]}")

    if power:
        run(["powercfg", "/setactive", "SCHEME_CURRENT"], timeout=20)
    if dns:
        run(["ipconfig", "/flushdns"], timeout=20)
    out = []
    for i, op in enumerate(ops):
        ok, msg = results.get(i, (False, "not executed"))
        out.append({"key": op["key"], "ok": ok, "msg": msg})
        log(f"{'OK  ' if ok else 'FAIL'} {op['kind']} {op['key']} -> {op['value']} {msg}")
    return out


def export_backup(changes: list[dict[str, Any]], state: dict[str, Any], folder: Path) -> None:
    """Belt and braces: raw `reg export` of every registry key we are about to touch."""
    folder.mkdir(parents=True, exist_ok=True)
    keys: list[str] = []
    for c in changes:
        if c["kind"] == "reg":
            k = registry.canon(c["params"]["path"])
            if k not in keys:
                keys.append(k)
    for a in state.get("adapters", []):
        if a.get("class_key") and a.get("physical"):
            k = registry.canon(a["class_key"])
            if k not in keys:
                keys.append(k)
    for i, k in enumerate(keys):
        leaf = re.sub(r"[^\w.{}-]+", "_", k.split("\\")[-1])[:40] or "key"
        run(["reg", "export", k, str(folder / f"{i:02d}_{leaf}.reg"), "/y"], timeout=30)
