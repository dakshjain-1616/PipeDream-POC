"""Tiny JSON-file persistence for operators, account links, and event log.

POC scope only — no concurrency safety beyond a process-wide lock.
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any

DATA_FILE = Path(__file__).parent / "data" / "store.json"
MAX_LOG = 500
_LOCK = threading.Lock()


def _empty() -> dict[str, Any]:
    return {"operators": [], "links": [], "sessions": [], "log": []}


def _load() -> dict[str, Any]:
    if not DATA_FILE.exists():
        DATA_FILE.parent.mkdir(parents=True, exist_ok=True)
        _save(_empty())
        return _empty()
    text = DATA_FILE.read_text() or "{}"
    try:
        loaded = json.loads(text)
    except json.JSONDecodeError as exc:
        # Self-heal from a corrupt/partial store: archive the bad file then
        # start fresh. If the archive step fails (read-only FS, full disk),
        # do NOT overwrite — surface the underlying FS error to the next
        # caller via the re-raised exception so an operator notices.
        backup = DATA_FILE.with_suffix(".corrupt." + str(int(time.time())))
        try:
            DATA_FILE.rename(backup)
        except OSError as rename_err:
            print(
                f"[store] corrupt {DATA_FILE} could not be archived to {backup}: "
                f"{rename_err}; original parse error: {exc}",
                file=sys.stderr,
            )
            raise
        _save(_empty())
        return _empty()
    if not isinstance(loaded, dict):
        return _empty()
    # Merge with the schema so a hand-edited file missing a top-level key
    # doesn't KeyError downstream.
    base = _empty()
    base.update(loaded)
    return base


def _save(data: dict[str, Any]) -> None:
    # Atomic write: write to .tmp then rename. A crash mid-write leaves the
    # previous good store.json in place rather than a truncated/half-written one.
    DATA_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = DATA_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2))
    os.replace(tmp, DATA_FILE)


def snapshot() -> dict[str, Any]:
    with _LOCK:
        return _load()


def add_operator(op_id: str, name: str, username: str) -> dict[str, Any]:
    with _LOCK:
        data = _load()
        if any(o["id"] == op_id for o in data["operators"]):
            raise ValueError(f"operator {op_id!r} already exists")
        op = {
            "id": op_id,
            "name": name,
            "username": username,
            "created_at": _now(),
        }
        data["operators"].append(op)
        _save(data)
        return op


def add_session(op_id: str, session_id: str, auth_link_url: str) -> None:
    with _LOCK:
        data = _load()
        data["sessions"].append(
            {
                "operator_id": op_id,
                "session_id": session_id,
                "auth_link_url": auth_link_url,
                "created_at": _now(),
            }
        )
        _save(data)


def remove_links(op_id: str, provider: str) -> int:
    """Drop all (op_id, provider) links. Returns the number removed."""
    with _LOCK:
        data = _load()
        before = len(data["links"])
        data["links"] = [
            l for l in data["links"]
            if not (l.get("operator_id") == op_id and l.get("provider") == provider)
        ]
        removed = before - len(data["links"])
        if removed:
            _save(data)
        return removed


def normalize_link_providers(op_id: str, normalize_fn) -> int:
    """Rewrite each link.provider via normalize_fn(provider) under the lock.
    Returns the number of records changed."""
    with _LOCK:
        data = _load()
        changed = 0
        for ln in data["links"]:
            if ln.get("operator_id") != op_id:
                continue
            norm = normalize_fn(ln.get("provider"))
            if ln.get("provider") != norm:
                ln["provider"] = norm
                changed += 1
        if changed:
            _save(data)
        return changed


def add_link(
    op_id: str,
    provider: str,
    account_id: str,
    source: str = "webhook",
    **identity: Any,
) -> None:
    """Persist a link (idempotent). Extra identity kwargs (login, email, name)
    are merged into the record if non-empty so the agent can see who the
    account belongs to without an extra tool call."""
    clean_identity = {k: v for k, v in identity.items() if v}
    with _LOCK:
        data = _load()
        for ln in data["links"]:
            if ln["operator_id"] == op_id and ln["account_id"] == account_id:
                ln["provider"] = provider
                ln["last_seen"] = _now()
                ln["source"] = source
                ln.update(clean_identity)
                _save(data)
                return
        record = {
            "operator_id": op_id,
            "provider": provider,
            "account_id": account_id,
            "linked_at": _now(),
            "last_seen": _now(),
            "source": source,
        }
        record.update(clean_identity)
        data["links"].append(record)
        _save(data)


def operator(op_id: str) -> dict[str, Any] | None:
    return next((o for o in snapshot()["operators"] if o["id"] == op_id), None)


def links_for(op_id: str) -> list[dict[str, Any]]:
    return [l for l in snapshot()["links"] if l["operator_id"] == op_id]


def log(level: str, message: str, **extra: Any) -> None:
    with _LOCK:
        data = _load()
        entry = {"ts": _now(), "level": level, "message": message, **extra}
        data["log"].append(entry)
        data["log"] = data["log"][-MAX_LOG:]
        _save(data)


def recent_log(limit: int = 100, since_ts: str | None = None) -> list[dict[str, Any]]:
    log_ = snapshot()["log"]
    if since_ts:
        log_ = [e for e in log_ if e["ts"] > since_ts]
    return log_[-limit:]


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
