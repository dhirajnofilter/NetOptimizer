"""High-level apply / restore / verify, shared by the TUI and the CLI."""

from __future__ import annotations

from typing import Any, Callable

from . import executor, registry, system
from .journal import Journal, pending_restore
from .util import BACKUPS, log, run, stamp

Say = Callable[[str], None]


def _class_key_map(state: dict[str, Any]) -> dict[str, str]:
    return {registry.canon(a["class_key"]).lower(): a["guid"] for a in state.get("adapters", []) if a.get("class_key")}


def needs_adapter_restart(changes: list[dict[str, Any]], state: dict[str, Any]) -> list[str]:
    """Names of adapters that will briefly disconnect."""
    names = []
    for c in changes:
        g = c.get("restart_adapter")
        a = system.adapter(state, g) if g else None
        if a and a["name"] not in names:
            names.append(a["name"])
    return names


def create_restore_point(say: Say | None = None) -> tuple[bool, str]:
    (say or (lambda _m: None))("Creating a System Restore point (can take a minute)...")
    rc, out, err = run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                        "Checkpoint-Computer -Description 'NetOptimizer' -RestorePointType MODIFY_SETTINGS -ErrorAction Stop"],
                       timeout=180, encoding="utf-8")
    if rc == 0:
        return True, "Restore point created."
    msg = (err or out).strip().splitlines()
    return False, (msg[0] if msg else f"exit code {rc}")[:200]


def apply_changes(changes: list[dict[str, Any]], state: dict[str, Any], journal: Journal,
                  say: Say | None = None) -> list[dict[str, Any]]:
    """Journal originals FIRST, then apply. Returns [{key, ok, msg, summary}]."""
    say = say or (lambda _m: None)
    if not changes:
        return []
    folder = BACKUPS / f"apply_{stamp()}"
    say("Backing up registry keys...")
    try:
        executor.export_backup(changes, state, folder)
    except Exception as exc:  # backup is belt-and-braces; the journal is the real undo
        log(f"registry export failed: {exc}")
    new_keys = []
    for c in changes:
        if c.get("journal", True) and journal.record(c):
            new_keys.append(c["key"])
    journal.save()  # originals are on disk before anything is touched
    say(f"Applying {len(changes)} changes...")
    ops = [{"key": c["key"], "kind": c["kind"], "params": c["params"], "value": c["target"],
            "restart_adapter": c.get("restart_adapter")} for c in changes]
    res = executor.execute(ops, state)
    by_key = {c["key"]: c for c in changes}
    for r in res:
        r["summary"] = by_key[r["key"]]["summary"]
        if not r["ok"] and r["key"] in new_keys:
            journal.remove(r["key"])  # nothing changed, nothing to restore
    journal.save()
    journal.archive("apply")
    return res


def restore_ops(items: list[dict[str, Any]], state: dict[str, Any]) -> list[dict[str, Any]]:
    ck = _class_key_map(state)
    ops = []
    for it in items:
        restart = None
        if it["kind"] == "nicadv":
            restart = it["params"].get("guid")
        elif it["kind"] == "reg":
            restart = ck.get(registry.canon(it["params"]["path"]).lower())
        ops.append({"key": it["key"], "kind": it["kind"], "params": it["params"], "value": it["value"],
                    "restart_adapter": restart, "summary": it.get("summary", it["key"])})
    return ops


def restore(journal: Journal, state: dict[str, Any], layers: list[str] | None = None, source: str | None = None,
            say: Say | None = None) -> dict[str, Any]:
    """Put journalled originals back. Entries already at their original are simply dropped."""
    say = say or (lambda _m: None)
    items = [i for i in pending_restore(journal, state, layers) if source is None or i.get("source") == source]
    dropped = [i for i in items if not i["needed"]]
    missing = [i for i in items if i["needed"] and i["current"] is None and i["kind"] not in ("qos",)]
    todo = [i for i in items if i["needed"] and i not in missing]
    for i in dropped:
        journal.remove(i["key"])
    results: list[dict[str, Any]] = []
    if todo:
        say(f"Restoring {len(todo)} original values...")
        ops = restore_ops(todo, state)
        res = executor.execute(ops, state)
        for op, r in zip(ops, res):
            r["summary"] = op["summary"]
            if r["ok"]:
                journal.remove(op["key"])
        results = res
    journal.save()
    journal.archive("restore")
    return {"results": results, "dropped": len(dropped), "missing": missing}


def verify(changes: list[dict[str, Any]], state: dict[str, Any]) -> list[dict[str, Any]]:
    """Re-read each target after apply: did the value really stick?"""
    out = []
    for c in changes:
        cur = executor.current(c["kind"], c["params"], state)
        if c["kind"] == "firewall_cleanup":
            ok = (cur or {}).get("count", 0) == 0
        else:
            ok = executor.same(c["kind"], cur, c["target"])
        out.append({"key": c["key"], "ok": ok, "summary": c["summary"], "now": executor.describe(c["kind"], cur, c["params"])})
    return out
