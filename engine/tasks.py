"""Run-at-logon scheduled tasks (elevated, no UAC prompt).

Created through the ScheduledTasks PowerShell module instead of plain `schtasks /Create`, whose
defaults are wrong for a laptop: such tasks do not start on battery, are killed when the charger
is unplugged and are stopped after 72 hours.
"""

from __future__ import annotations

from .util import ps_quote, run, run_ps_text


def register(name: str, exe: str, args: str, workdir: str) -> tuple[bool, str]:
    script = f"""
$u = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$a = New-ScheduledTaskAction -Execute {ps_quote(exe)} -Argument {ps_quote(args)} -WorkingDirectory {ps_quote(workdir)}
$t = New-ScheduledTaskTrigger -AtLogOn -User $u
$p = New-ScheduledTaskPrincipal -UserId $u -LogonType Interactive -RunLevel Highest
$s = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew -StartWhenAvailable
Register-ScheduledTask -TaskName {ps_quote(name)} -Action $a -Trigger $t -Principal $p -Settings $s -Force | Out-Null
'OK'
"""
    rc, out, err = run_ps_text(script, timeout=60)
    if rc == 0 and "OK" in out:
        return True, "registered"
    return False, (err.strip() or out.strip() or f"exit code {rc}")[-300:]


def exists(name: str) -> bool:
    rc, _, _ = run(["schtasks", "/Query", "/TN", name], timeout=20)
    return rc == 0


def start(name: str) -> bool:
    rc, _, _ = run(["schtasks", "/Run", "/TN", name], timeout=20)
    return rc == 0


def delete(name: str) -> bool:
    if not exists(name):
        return True
    rc, _, _ = run(["schtasks", "/Delete", "/TN", name, "/F"], timeout=20)
    return rc == 0
