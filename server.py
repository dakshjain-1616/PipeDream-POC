"""Pipedream chat — single-user backend. The user (you) connects integrations
from the sidebar and chats with an agent that uses them.

Run:  uvicorn server:app --reload --port 9010
"""

from __future__ import annotations

import json
import os
import re
import uuid
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

# IMPORTANT: load .env BEFORE importing modules that read os.environ at
# module-evaluation time (agent.py, tools_custom.py read AGENT_*, HELPER_MODEL,
# PIPEDREAM_WORKSPACE_ROOT at import). Keep this call above those imports.
load_dotenv()

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
import store
from agent import run_agent
from pipedream_api import create_connect_session, get_pipedream_client, list_accounts

ROOT = Path(__file__).parent
STATIC = ROOT / "static"

ME_ID = "me"  # single-user POC. one implicit operator.
ME_NAME = os.environ.get("ME_NAME", "Me")
ME_USERNAME = os.environ.get("ME_USERNAME", "me@local")

SUPPORTED_PROVIDERS = ["github", "google-drive"]

# Map our internal provider slug (used in UI / store) → Pipedream provider key
# expected by the /connect_sessions API.
PIPEDREAM_PROVIDER_KEY = {
    "github": "github",
    "google-drive": "google_drive",
}

app = FastAPI(title="Pipedream Chat")
app.mount("/static", StaticFiles(directory=STATIC), name="static")


def _normalize_provider(provider: str | None) -> str:
    """Normalize provider identifiers to app-internal canonical keys."""
    p = (provider or "").strip().lower()
    if p in {"googledrive", "google_drive", "google drive", "google-drive"}:
        return "google-drive"
    if p in {"github", "git_hub", "git hub"}:
        return "github"
    return p or "unknown"


def _migrate_link_provider_keys(op_id: str) -> None:
    """Normalize persisted link provider keys in-place to avoid UI disconnect flicker."""
    # Use the locked helper so we don't race with add_link/log/add_session.
    store.normalize_link_providers(op_id, _normalize_provider)


def _is_greeting_only(text: str) -> bool:
    """Return True when prompt is simple greeting/small talk opener."""
    t = (text or "").strip().lower()
    if not t:
        return False
    compact = re.sub(r"[^a-z\s]", "", t)
    compact = re.sub(r"\s+", " ", compact).strip()
    return compact in {
        "hi", "hii", "hiii", "hello", "hey", "heyy", "heyyy", "yo",
        "hello there", "hey there", "hi there", "how are you", "hows it going",
    }


def _greeting_answer() -> str:
    return "Hi, I'm Forge. I can chat normally and help execute tasks across your connected tools. What should we do first?"




def _provider_for_account(links: list[dict[str, Any]], account_id: str) -> str:
    for l in links:
        if l.get("account_id") == account_id:
            return _normalize_provider(l.get("provider"))
    return "unknown"


def _capability_probe(provider: str, account_id: str) -> dict[str, Any]:
    """Probe account viability via Pipedream proxy with minimal read/write requests."""
    out: dict[str, Any] = {
        "provider": provider,
        "account_id": account_id,
        "catalog_ok": True,
        "read_ok": False,
        "write_ok": False,
        "notes": [],
    }

    try:
        cli = get_pipedream_client()
        if provider == "github":
            try:
                cli.proxy.get("https://api.github.com/user", external_user_id=ME_ID, account_id=account_id)
                out["read_ok"] = True
            except Exception as e:  # noqa: BLE001
                out["notes"].append(f"read probe failed: {e}")

            try:
                cli.proxy.post(
                    "https://api.github.com/repos/__probe__/__probe__/issues",
                    external_user_id=ME_ID,
                    account_id=account_id,
                    body={"title": "probe"},
                )
                out["write_ok"] = True
                out["notes"].append("write probe unexpectedly succeeded")
            except Exception as e:  # noqa: BLE001
                ok, note = _classify_write_probe_error(str(e))
                if ok:
                    out["write_ok"] = True
                out["notes"].append(note)

        elif provider == "google-drive":
            try:
                cli.proxy.get(
                    "https://www.googleapis.com/drive/v3/files",
                    external_user_id=ME_ID,
                    account_id=account_id,
                    params={"pageSize": 1},
                )
                out["read_ok"] = True
            except Exception as e:  # noqa: BLE001
                out["notes"].append(f"read probe failed: {e}")

            try:
                cli.proxy.post(
                    "https://www.googleapis.com/drive/v3/files",
                    external_user_id=ME_ID,
                    account_id=account_id,
                    body={"name": "__probe__.txt", "mimeType": "text/plain"},
                )
                out["write_ok"] = True
                out["notes"].append("write probe unexpectedly succeeded")
            except Exception as e:  # noqa: BLE001
                ok, note = _classify_write_probe_error(str(e))
                if ok:
                    out["write_ok"] = True
                out["notes"].append(note)
        else:
            out["notes"].append("no probe strategy for provider")

    except Exception as e:  # noqa: BLE001
        out["catalog_ok"] = False
        out["notes"].append(f"catalog probe failed: {e}")

    return out

_HTTP_STATUS_RE = re.compile(r"(?<![\w-])(\d{3})(?![\w-])")


def _extract_http_status(msg: str) -> int | None:
    """Pull the first plausible 3-digit HTTP status code from an error message.

    Uses word boundaries so we don't match request-ids like 'abc-400de-fg' or
    counts like 'after 400 retries'.
    """
    for m in _HTTP_STATUS_RE.finditer(msg):
        code = int(m.group(1))
        if 100 <= code <= 599:
            return code
    return None


def _classify_write_probe_error(msg: str) -> tuple[bool, str]:
    """Return (write_ok, note) for an exception raised by the bogus write probe.

    Probe payload uses `__probe__/__probe__` which can't exist, so:
    - 401/403   → auth/scope blocked
    - 400/404/422 → auth OK, expected schema/not-found error (reachable)
    - other      → inconclusive
    """
    code = _extract_http_status(msg)
    snippet = msg[:140]
    if code in (401, 403):
        return False, f"write blocked / unauthorized ({code}): {snippet}"
    if code in (400, 404, 422):
        return True, f"write tool reachable ({code} on probe payload): {snippet}"
    return False, f"write probe inconclusive: {snippet}"


def _recent_user_prompts(op_id: str, limit: int = 5) -> list[str]:
    """Return the last N user prompts logged for op_id (newest last).

    Reads from the persistent log (chat.started/chat.greeting_fastpath entries
    record prompt[:160]) — survives across process restarts unlike _HISTORY.
    """
    out: list[str] = []
    for entry in store.recent_log(120):
        if entry.get("message") in ("chat.started", "chat.greeting_fastpath"):
            p = entry.get("prompt")
            if isinstance(p, str) and p.strip():
                out.append(p)
    return out[-limit:]


def _build_runtime_context(op: dict[str, Any], links: list[dict[str, Any]]) -> str:
    """Build a concise per-turn operator-context block. The model sees this
    appended to the system prompt so it has anchor context before the first
    user turn — name, what's connected, recent topics, identity in providers."""
    lines: list[str] = ["# Operator context (current session)"]
    lines.append(f"- Name: {op.get('name', ME_NAME)}")
    if op.get("username"):
        lines.append(f"- Local username: {op['username']}")

    if links:
        for prov in sorted({l["provider"] for l in links}):
            prov_links = [l for l in links if l["provider"] == prov]
            ids = [l.get("account_id", "?")[:10] for l in prov_links]
            login = next((l.get("login") for l in prov_links if l.get("login")), None)
            email = next((l.get("email") for l in prov_links if l.get("email")), None)
            name = next((l.get("name") for l in prov_links if l.get("name")), None)
            ident_bits = []
            if login: ident_bits.append(f"@{login}")
            if name: ident_bits.append(name)
            if email and email not in ident_bits: ident_bits.append(email)
            tail = f" as {', '.join(ident_bits)}" if ident_bits else ""
            lines.append(
                f"- {prov}: connected{tail} "
                f"({len(prov_links)} account{'s' if len(prov_links) > 1 else ''}, ids: {', '.join(ids)})"
            )
    else:
        lines.append("- No integrations connected. Chat is still available; local/web tools work.")

    recent = _recent_user_prompts(op.get("id", ME_ID), limit=5)
    if recent:
        lines.append("# Recent prompts from this user (oldest → newest)")
        for p in recent:
            lines.append(f"- {p[:160]}")

    lines.append("# Guidance")
    lines.append(
        "- You DO have prior context: chat history is replayed in the messages "
        "below and connected accounts let you list/fetch real data."
    )
    lines.append(
        "- Generic references ('the repo', 'my drive', 'that file') should be "
        "resolved by tool call (e.g. github_list_authenticated_user_repositories) "
        "or by inferring from the Recent prompts above. Ask for clarification "
        "ONLY when 2+ candidates are equally valid after that resolution."
    )
    return "\n".join(lines)


def _ensure_me() -> dict[str, Any]:
    op = store.operator(ME_ID)
    if op is None:
        op = store.add_operator(ME_ID, ME_NAME, ME_USERNAME)
    return op


@app.get("/")
def index() -> FileResponse:
    return FileResponse(STATIC / "index.html")


# ───────────────────────── connections ─────────────────────────


@app.get("/api/connections")
def get_connections(sync: bool = False) -> dict[str, Any]:
    """List connected integrations. ?sync=1 polls Pipedream first."""
    _ensure_me()
    _migrate_link_provider_keys(ME_ID)
    if sync:
        try:
            accounts = list_accounts(origin_owner_id=ME_ID)
            for acc in accounts:
                acc_id = acc.get("id") or acc.get("account_id")
                provider = _normalize_provider(acc.get("provider") or acc.get("provider_name") or "unknown")
                if acc_id:
                    store.add_link(
                        ME_ID, provider, acc_id, source="sync",
                        login=acc.get("provider_login") or acc.get("login") or acc.get("username"),
                        email=acc.get("email") or acc.get("provider_email"),
                        name=acc.get("display_name") or acc.get("name"),
                    )
        except Exception as e:  # noqa: BLE001
            store.log("error", "sync.failed", error=str(e))

    links = store.links_for(ME_ID)
    connected_providers = {l["provider"] for l in links}
    return {
        "supported": SUPPORTED_PROVIDERS,
        "connected": [
            {
                "provider": p,
                "connected": p in connected_providers,
                "accounts": [l for l in links if l["provider"] == p],
            }
            for p in SUPPORTED_PROVIDERS
        ],
        "log": store.recent_log(40),
    }


class ConnectIn(BaseModel):
    provider: str


@app.post("/api/connect")
def connect(body: ConnectIn) -> dict[str, Any]:
    if body.provider not in SUPPORTED_PROVIDERS:
        raise HTTPException(400, f"unsupported provider {body.provider!r}")
    op = _ensure_me()
    pipedream_key = PIPEDREAM_PROVIDER_KEY.get(body.provider, body.provider)
    try:
        resp = create_connect_session(
            origin_owner_id=op["id"],
            origin_owner_name=op["name"],
            origin_username=op["username"],
            provider=pipedream_key,
        )
    except Exception as e:  # noqa: BLE001
        store.log(
            "warn",
            "connect.provider_param_failed",
            provider=body.provider,
            pipedream_key=pipedream_key,
            error=str(e),
        )
        # Fallback: open the full hub so the user can still pick the provider.
        try:
            resp = create_connect_session(
                origin_owner_id=op["id"],
                origin_owner_name=op["name"],
                origin_username=op["username"],
            )
        except Exception as e2:  # noqa: BLE001
            store.log("error", "connect.failed", provider=body.provider, error=str(e2))
            raise HTTPException(502, f"Pipedream API: {e2}") from e2

    url = resp.get("auth_link_url") or resp.get("url") or ""
    session_id = str(resp.get("id") or resp.get("session_id") or "")
    store.add_session(op["id"], session_id, url)
    store.log("info", "connect.link_issued", provider=body.provider)
    return {"auth_link_url": url}


@app.delete("/api/connections/{provider}")
def disconnect(provider: str) -> dict[str, Any]:
    """Local-only disconnect: drops the link from our store. Does NOT revoke
    OAuth at Pipedream. Use the Pipedream dashboard to fully delete."""
    provider = _normalize_provider(provider)
    removed = store.remove_links(ME_ID, provider)
    # Invalidate the agent's tool cache so the next chat doesn't reuse tools
    # bound to the now-disconnected account for up to TOOLSET_TTL seconds.
    from agent import clear_toolset_cache
    clear_toolset_cache()
    store.log("info", "disconnect.local", provider=provider, removed=removed)
    return {"ok": True, "removed": removed}


# ───────────────────────── webhook ─────────────────────────


@app.post("/api/webhook")
async def webhook(req: Request) -> dict[str, Any]:
    # NOTE: signature verification skipped for POC.
    import asyncio

    payload = await req.json()
    event_type = payload.get("type") or payload.get("event")
    data = payload.get("data", payload)

    def _persist() -> None:
        if event_type and "account" in str(event_type):
            op_id = data.get("origin_owner_id") or ME_ID
            provider = _normalize_provider(
                data.get("provider") or data.get("provider_name") or "unknown"
            )
            account_id = data.get("id") or data.get("account_id")
            if account_id:
                store.add_link(op_id, provider, account_id, source="webhook")
                store.log("info", "webhook.connected", provider=provider, account_id=account_id)
        store.log("debug", "webhook.received", event=str(event_type))

    # Offload the synchronous JSON-file read/write to a worker thread so we
    # don't stall the asyncio event loop on disk IO / lock contention.
    await asyncio.to_thread(_persist)
    return {"ok": True}


# ───────────────────────── chat (SSE) ─────────────────────────


class ChatIn(BaseModel):
    prompt: str = Field(min_length=1)


@app.post("/api/chat")
def chat(body: ChatIn) -> StreamingResponse:
    op = _ensure_me()

    if _is_greeting_only(body.prompt):
        store.log("info", "chat.greeting_fastpath", prompt=body.prompt[:160])

        def quick_gen():
            yield f"data: {json.dumps({'type': 'answer', 'content': _greeting_answer()})}\n\n"
            yield f"data: {json.dumps({'type': 'done'})}\n\n"

        return StreamingResponse(quick_gen(), media_type="text/event-stream")

    links = store.links_for(op["id"])

    integration_warnings: list[str] = []
    if not links:
        integration_warnings.append("No connected integrations yet. Chat is available; connect GitHub/Drive for account actions.")
    try:
        live_accounts = list_accounts(origin_owner_id=op["id"])
        for acc in live_accounts:
            provider = _normalize_provider(acc.get("provider") or acc.get("provider_name") or "unknown")
            status = (acc.get("status") or "").lower()
            if status == "error":
                reasons = acc.get("status_reasons") or []
                reason_codes = [str(r.get("code")) for r in reasons if isinstance(r, dict)]
                reason_str = ", ".join(reason_codes) if reason_codes else "unknown_error"
                integration_warnings.append(f"{provider}: {reason_str}")
    except Exception as e:  # noqa: BLE001
        store.log("warn", "chat.live_account_check_failed", error=str(e))

    providers = sorted({PIPEDREAM_PROVIDER_KEY.get(l["provider"], l["provider"]) for l in links})
    # one account per provider for the POC; if multiple, take the latest
    account_id_by_provider: dict[str, str] = {}
    for l in links:
        account_id_by_provider[l["provider"]] = l["account_id"]
    account_ids = list(account_id_by_provider.values())

    # Build the operator-context block BEFORE logging this prompt, so the block
    # reflects "recent prompts" without including the one being processed.
    runtime_context = _build_runtime_context(op, links)

    store.log("info", "chat.started", prompt=body.prompt[:160], providers=providers)

    def gen():
        try:
            prompt = body.prompt
            if integration_warnings:
                warning_text = "Connected integrations need re-link for account actions: " + " | ".join(integration_warnings)
                yield f"data: {json.dumps({'type': 'warning', 'message': warning_text})}\n\n"
                prompt = (
                    "[RUNTIME_NOTICE] Account-connected tools may be unavailable due to integration auth state. "
                    "Continue with normal chat and local/web tools; explain reconnect only when account actions are requested.\n\n"
                    + body.prompt
                )
            for event in run_agent_multi(
                prompt, account_ids, providers,
                op_id=op["id"], history_prompt=body.prompt,
                runtime_context=runtime_context,
                account_by_provider=account_id_by_provider,
            ):
                yield f"data: {json.dumps(event)}\n\n"
        except Exception as e:  # noqa: BLE001
            store.log("error", "chat.exception", error=str(e))
            yield f"data: {json.dumps({'type': 'error', 'message': str(e)})}\n\n"
            yield f"data: {json.dumps({'type': 'done'})}\n\n"

    return StreamingResponse(gen(), media_type="text/event-stream")


def run_agent_multi(
    prompt: str,
    account_ids: list[str],
    providers: list[str],
    op_id: str | None = None,
    history_prompt: str | None = None,
    runtime_context: str | None = None,
    account_by_provider: dict[str, str] | None = None,
):
    """Wrap run_agent for multiple accounts. The SDK accepts a list of
    account_ids directly, so we can fetch tools across providers in one shot."""
    from agent import run_agent_with_ids
    yield from run_agent_with_ids(
        prompt, account_ids, providers,
        op_id=op_id, history_prompt=history_prompt, runtime_context=runtime_context,
        account_by_provider=account_by_provider,
    )


@app.post("/api/chat/reset")
def chat_reset() -> dict[str, Any]:
    from agent import clear_history
    op = _ensure_me()
    clear_history(op["id"])
    store.log("info", "chat.history_cleared")
    return {"ok": True}


@app.post("/api/cache/clear")
def cache_clear_endpoint() -> dict[str, Any]:
    from agent import clear_toolset_cache
    from tools_custom import cache_clear, cache_stats
    before = cache_stats()
    cache_clear()
    # Also invalidate cached Pipedream tool handles so reconnects / token
    # refreshes take effect immediately instead of waiting for TOOLSET_TTL.
    clear_toolset_cache()
    store.log("info", "cache.cleared", before=before)
    return {"ok": True, "cleared": before}


@app.get("/api/cache/stats")
def cache_stats_endpoint() -> dict[str, Any]:
    from tools_custom import cache_stats
    return cache_stats()


# ───────────────────────── health ─────────────────────────


@app.get("/api/health")
def health() -> dict[str, Any]:
    from prompting import build_main_system_prompt

    prompt = build_main_system_prompt()
    prompt_chars = len(prompt)
    prompt_tokens_est = max(1, prompt_chars // 4)
    return {
        "ok": True,
        "has_pipedream_client": bool(os.environ.get("PIPEDREAM_CLIENT_ID") and os.environ.get("PIPEDREAM_CLIENT_SECRET") and os.environ.get("PIPEDREAM_PROJECT_ID")),
        "has_openrouter_key": bool(os.environ.get("OPENROUTER_API_KEY")),
        "system_prompt_chars": prompt_chars,
        "system_prompt_tokens_est": prompt_tokens_est,
    }


@app.get("/api/capabilities")
def capabilities(sync: bool = True) -> dict[str, Any]:
    """Return provider readiness (catalog/read/write) to preflight task feasibility."""
    _ensure_me()
    if sync:
        try:
            accounts = list_accounts(origin_owner_id=ME_ID)
            for acc in accounts:
                acc_id = acc.get("id") or acc.get("account_id")
                provider = _normalize_provider(acc.get("provider") or acc.get("provider_name") or "unknown")
                if acc_id:
                    store.add_link(
                        ME_ID, provider, acc_id, source="sync",
                        login=acc.get("provider_login") or acc.get("login") or acc.get("username"),
                        email=acc.get("email") or acc.get("provider_email"),
                        name=acc.get("display_name") or acc.get("name"),
                    )
        except Exception as e:  # noqa: BLE001
            store.log("warn", "capabilities.sync_failed", error=str(e))

    links = store.links_for(ME_ID)
    probes: list[dict[str, Any]] = []
    for ln in links:
        provider = _normalize_provider(ln.get("provider"))
        account_id = ln.get("account_id")
        if not account_id:
            continue
        probes.append(_capability_probe(provider, account_id))

    by_provider: dict[str, dict[str, Any]] = {}
    for p in probes:
        key = p["provider"]
        by_provider[key] = p

    for provider in SUPPORTED_PROVIDERS:
        by_provider.setdefault(provider, {
            "provider": provider,
            "catalog_ok": False,
            "read_ok": False,
            "write_ok": False,
            "notes": ["not connected"],
        })

    return {"providers": [by_provider[p] for p in SUPPORTED_PROVIDERS]}
