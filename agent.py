"""Generator-based Pipedream agent loop.

This module orchestrates model calls and tool execution while yielding
structured events for both CLI and SSE server consumers.
"""

from __future__ import annotations

import concurrent.futures
import json
import os
import re
import time
import traceback
from typing import Any, Iterator

from openai import OpenAI
from orchestrator_tools import (
    DomainContext,
    GATEWAY_NAMES,
    GATEWAY_SCHEMAS,
    compact_tool_context,
    execute_gateway,
)
from prompting import build_main_system_prompt
from pipedream_api import get_pipedream_client
from tools_custom import LOCAL_TOOLS

MODEL = os.environ.get("AGENT_MODEL", "qwen/qwen3.6-27b")
MAX_TURNS = int(os.environ.get("AGENT_MAX_TURNS", "20"))
RESULT_CHAR_LIMIT = int(os.environ.get("AGENT_RESULT_CHAR_LIMIT", "0"))  # <=0 means no truncation
RESULT_PREVIEW_CHARS = int(os.environ.get("AGENT_RESULT_PREVIEW_CHARS", "1200"))
MAX_OUTPUT_TOKENS = int(os.environ.get("AGENT_MAX_OUTPUT_TOKENS", "0"))  # <=0 means provider default
TOOL_CONTEXT_CHAR_LIMIT = int(os.environ.get("AGENT_TOOL_CONTEXT_CHAR_LIMIT", "120000"))
MAX_TOOL_CALLS_PER_RUN = int(os.environ.get("AGENT_MAX_TOOL_CALLS", "30"))
PARALLEL_TOOL_WORKERS = int(os.environ.get("AGENT_PARALLEL_TOOL_WORKERS", "8"))
HISTORY_MAX_TURNS = 10
TOOLSET_TTL = 600

_HISTORY: dict[str, list[dict[str, Any]]] = {}
_TOOLSET_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}


def _fetch_pipedream_tools_resilient(providers: list[str], account_ids: list[str]) -> dict[str, Any]:
    """Legacy placeholder kept for compatibility; Pipedream path disabled."""
    del providers, account_ids
    return {
        "tool_map": {},
        "degraded": False,
        "unavailable_detail": None,
        "partial_failures": [],
    }


def _get_cached_tool_state(providers: list[str], account_ids: list[str]):
    """Return cached tool-state for provider/account set with TTL refresh."""
    key = json.dumps({"p": sorted(providers), "a": sorted(account_ids)}, sort_keys=True)
    now_ts = time.time()
    hit = _TOOLSET_CACHE.get(key)
    if hit and now_ts < hit[0]:
        return hit[1], True

    state = _fetch_pipedream_tools_resilient(providers, account_ids)
    _TOOLSET_CACHE[key] = (now_ts + TOOLSET_TTL, state)
    return state, False


def get_history(op_id: str) -> list[dict[str, Any]]:
    """Return a shallow copy of persisted dialogue history for an operator id."""
    return list(_HISTORY.get(op_id, []))


def append_history(op_id: str, role: str, content: str) -> None:
    """Append one history item and keep only the most recent configured turns."""
    if not content:
        return
    buf = _HISTORY.setdefault(op_id, [])
    buf.append({"role": role, "content": content})

    max_entries = HISTORY_MAX_TURNS * 2
    if len(buf) > max_entries:
        del buf[: len(buf) - max_entries]


def clear_history(op_id: str) -> None:
    """Delete saved dialogue history for an operator id."""
    _HISTORY.pop(op_id, None)


def clear_toolset_cache() -> None:
    """Drop cached Pipedream tool handles. Call on disconnect / cache_clear so a
    just-removed integration stops being used for up to TOOLSET_TTL seconds."""
    _TOOLSET_CACHE.clear()


def _extract_error_detail(e: Exception) -> str:
    """Extract provider response text when available to aid self-correction."""
    msg = str(e)
    resp = getattr(e, "response", None)
    if resp is not None:
        body = ""
        try:
            body = resp.text
        except Exception:  # noqa: BLE001
            body = ""
        if body:
            return f"{msg} | body: {body[:600]}"
    return msg




def _prompt_variants(system_prompt: str) -> list[str]:
    """Return descending-size prompt variants for adaptive retry on provider 400s."""
    n = len(system_prompt)
    cuts = [1.0, 0.8, 0.65, 0.5, 0.35]
    variants: list[str] = []
    for c in cuts:
        size = max(2000, int(n * c))
        v = system_prompt[:size]
        if not variants or variants[-1] != v:
            variants.append(v)
    return variants


_HTTP_STATUS_RE = re.compile(r"(?<![\w-])(\d{3})(?![\w-])")


def _detail_is_400(detail: str) -> bool:
    """True iff the error detail names HTTP 400 (and not '400' embedded inside a
    request id, latency, or token-count). Word boundaries + the 'provider returned
    error' fallback mirror the prior loose match without the false positives."""
    if "provider returned error" in detail.lower():
        return True
    for m in _HTTP_STATUS_RE.finditer(detail):
        if int(m.group(1)) == 400:
            return True
    return False


def _is_provider_400(raw: dict[str, Any]) -> bool:
    err = raw.get("error") if isinstance(raw, dict) else None
    if not isinstance(err, dict):
        return False
    code = err.get("code")
    msg = str(err.get("message") or "").lower()
    return str(code) == "400" or "provider returned error" in msg



def _summarize_github_repo_list(gateway_result: dict[str, Any], call_args: dict[str, Any]) -> dict[str, Any] | None:
    """Return compact high-signal summary for large GitHub repository list payloads."""
    payload = gateway_result.get("result") if isinstance(gateway_result, dict) else None
    rows = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(rows, list) or not rows:
        return None

    def _stars(row: dict[str, Any]) -> int:
        v = row.get("stargazers_count")
        return int(v) if isinstance(v, (int, float)) else 0

    ranked = sorted((r for r in rows if isinstance(r, dict)), key=_stars, reverse=True)
    top = ranked[:40]
    top_min = []
    for r in top:
        top_min.append({
            "name": r.get("name"),
            "full_name": r.get("full_name"),
            "stars": _stars(r),
            "language": r.get("language"),
            "private": r.get("private"),
            "html_url": r.get("html_url"),
            "updated_at": r.get("updated_at"),
        })

    owner_logins = sorted({str((r.get("owner") or {}).get("login")) for r in ranked if isinstance(r.get("owner"), dict) and (r.get("owner") or {}).get("login")})[:10]
    max_repo = top_min[0] if top_min else None

    params = call_args.get("params") if isinstance(call_args, dict) else {}
    per_page = params.get("per_page") if isinstance(params, dict) else None
    likely_more_pages = isinstance(per_page, int) and len(rows) >= per_page

    return {
        "domain": gateway_result.get("domain", "github"),
        "gateway_action": gateway_result.get("gateway_action", "list_repositories"),
        "raw_tool": gateway_result.get("raw_tool", "github_list_authenticated_user_repositories"),
        "executor": gateway_result.get("executor"),
        "summary": {
            "repositories_returned": len(rows),
            "owner_logins": owner_logins,
            "max_star_repo": max_repo,
            "top_repositories_by_stars": top_min,
            "likely_more_pages": likely_more_pages,
            "note": "Compacted for model context. Use execute_tool with github_list_authenticated_user_repositories and explicit page/per_page to continue pagination if needed.",
        },
    }


def _prepare_tool_payloads(name: str, args: dict[str, Any], result: Any) -> tuple[str, str, bool, int, str | None]:
    """Return (ui_payload_json, model_payload_json, ui_truncated, raw_chars, warning)."""
    raw_json = json.dumps(result)
    ui_json = raw_json
    ui_truncated = False
    if RESULT_CHAR_LIMIT > 0 and len(ui_json) > RESULT_CHAR_LIMIT:
        ui_json = ui_json[:RESULT_CHAR_LIMIT]
        ui_truncated = True

    warning: str | None = None
    model_obj = result

    if (
        name == "github_agent_run"
        and isinstance(args, dict)
        and args.get("action") == "list_repositories"
        and isinstance(result, dict)
    ):
        summary_obj = _summarize_github_repo_list(result, args)
        if summary_obj is not None:
            model_obj = summary_obj
            warning = (
                "large github repo list compacted to ranked summary for model context "
                f"(raw chars={len(raw_json)})"
            )
            ui_json = json.dumps(summary_obj)
            if RESULT_CHAR_LIMIT > 0 and len(ui_json) > RESULT_CHAR_LIMIT:
                ui_json = ui_json[:RESULT_CHAR_LIMIT]
                ui_truncated = True

    model_json = json.dumps(model_obj)
    model_context = compact_tool_context(model_json, TOOL_CONTEXT_CHAR_LIMIT)
    if warning is None and TOOL_CONTEXT_CHAR_LIMIT > 0 and len(model_json) > TOOL_CONTEXT_CHAR_LIMIT:
        warning = (
            f"tool result for {name} is very large ({len(model_json)} chars); "
            f"truncating to {TOOL_CONTEXT_CHAR_LIMIT} chars for model context"
        )

    return ui_json, model_context, ui_truncated, len(raw_json), warning

def run_agent(
    prompt: str,
    account_id: str,
    providers: list[str] | None = None,
    op_id: str | None = None,
    history_prompt: str | None = None,
    runtime_context: str | None = None,
    account_by_provider: dict[str, str] | None = None,
) -> Iterator[dict[str, Any]]:
    """Run the agent for a single account id."""
    yield from run_agent_with_ids(
        prompt, [account_id], providers,
        op_id=op_id, history_prompt=history_prompt, runtime_context=runtime_context,
        account_by_provider=account_by_provider,
    )


def run_agent_with_ids(
    prompt: str,
    account_ids: list[str],
    providers: list[str] | None = None,
    op_id: str | None = None,
    history_prompt: str | None = None,
    runtime_context: str | None = None,
    account_by_provider: dict[str, str] | None = None,
) -> Iterator[dict[str, Any]]:
    """Run the agent for one or more accounts and stream structured events."""
    providers = providers or ["github"]

    yield {"type": "loading_tools", "providers": providers}
    from_cache = False
    pipedream_unavailable_detail: str | None = None

    tool_state, from_cache = _get_cached_tool_state(providers, account_ids)
    pipedream_tool_map = tool_state.get("tool_map") or {}
    partial_failures = tool_state.get("partial_failures") or []

    pipedream_client = None
    try:
        pipedream_client = get_pipedream_client()
    except Exception:
        pipedream_client = None

    if tool_state.get("unavailable_detail"):
        pipedream_unavailable_detail = str(tool_state.get("unavailable_detail"))
        yield {
            "type": "warning",
            "message": (
                "Connected account tools are temporarily unavailable; continuing in chat/local-tools mode. "
                f"Detail: {pipedream_unavailable_detail}"
            ),
        }
    elif tool_state.get("degraded") and partial_failures:
        ids = ", ".join(p.get("account_id", "?")[:10] for p in partial_failures[:4])
        yield {
            "type": "warning",
            "message": (
                "Some connected accounts are unavailable in this request; continuing with healthy connected accounts. "
                f"Failed account ids (prefix): {ids}"
            ),
        }

    oai_tools = GATEWAY_SCHEMAS
    domain_ctx = DomainContext(local_tools=LOCAL_TOOLS, pipedream_tools=pipedream_tool_map, pipedream_client=pipedream_client, external_user_id=op_id or "me", account_by_provider=account_by_provider or {})

    system_prompt = build_main_system_prompt()
    if runtime_context:
        # Per-turn snapshot of what the agent actually knows about the user
        # right now (operator name, connected providers, recent prompts, etc).
        # Injected so the model has anchor context BEFORE the first user turn.
        system_prompt += "\n\n" + runtime_context.strip()
    if pipedream_unavailable_detail:
        system_prompt += (
            "\n\n# Runtime availability notice\n"
            "Connected account tools are currently unavailable in this request. "
            "You can still chat normally and use local/web tools. "
            "If user asks for GitHub/Drive account actions, explain reconnect requirement briefly."
        )
    system_prompt_variants = _prompt_variants(system_prompt)
    prompt_variant_idx = 0
    system_prompt_tokens_est = max(1, len(system_prompt) // 4)
    yield {
        "type": "tools_loaded",
        "count": len(oai_tools),
        "cached": from_cache,
        "sample": [t["function"]["name"] for t in oai_tools[:6]],
        "system_prompt_tokens_est": system_prompt_tokens_est,
    }

    client = OpenAI(
        api_key=os.environ["OPENROUTER_API_KEY"],
        base_url="https://openrouter.ai/api/v1",
    )

    history = get_history(op_id) if op_id else []
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": system_prompt},
        *history,
        {"role": "user", "content": prompt},
    ]

    if op_id:
        # Persist what the user actually typed, not any runtime-notice prefix
        # the caller may have prepended to the in-flight `prompt`.
        append_history(op_id, "user", history_prompt if history_prompt is not None else prompt)

    failure_signatures: dict[str, int] = {}
    tool_failures_by_name: dict[str, int] = {}
    total_tool_calls = 0

    for turn in range(MAX_TURNS):
        yield {"type": "thinking", "turn": turn}
        # Re-apply the current variant at the top of every turn — never let a
        # previous shrunk variant persist accidentally. After a successful call
        # we reset prompt_variant_idx to 0 to restore the full prompt.
        messages[0]["content"] = system_prompt_variants[prompt_variant_idx]
        try:
            kwargs: dict[str, Any] = {"model": MODEL, "messages": messages, "tools": oai_tools}
            if MAX_OUTPUT_TOKENS > 0:
                kwargs["max_tokens"] = MAX_OUTPUT_TOKENS
            resp = client.chat.completions.create(**kwargs)
        except Exception as e:  # noqa: BLE001
            detail = str(e)
            can_retry = _detail_is_400(detail) and prompt_variant_idx + 1 < len(system_prompt_variants)
            if can_retry:
                prompt_variant_idx += 1
                est = max(1, len(system_prompt_variants[prompt_variant_idx]) // 4)
                yield {"type": "warning", "message": f"provider rejected prompt; retrying with smaller system prompt (~{est} tokens)"}
                continue
            yield {"type": "error", "message": f"llm call failed: {e}"}
            yield {"type": "done"}
            return

        choices = getattr(resp, "choices", None) or []
        if not choices:
            raw = getattr(resp, "model_dump", lambda: {})() or {}
            can_retry = _is_provider_400(raw) and prompt_variant_idx + 1 < len(system_prompt_variants)
            if can_retry:
                prompt_variant_idx += 1
                est = max(1, len(system_prompt_variants[prompt_variant_idx]) // 4)
                yield {"type": "warning", "message": f"provider returned 400/no-choices; retrying with smaller system prompt (~{est} tokens)"}
                continue
            yield {
                "type": "error",
                "message": f"llm returned no choices (model={MODEL}). raw={json.dumps(raw)[:400]}",
            }
            yield {"type": "done"}
            return

        # Call succeeded — restore the full system prompt for subsequent turns
        # so safety/role contracts come back as soon as the transient 400 is gone.
        prompt_variant_idx = 0

        msg = choices[0].message
        finish_reason = getattr(choices[0], "finish_reason", None)
        if finish_reason in {"length", "content_filter"}:
            yield {"type": "warning", "message": f"model finish_reason={finish_reason}; response may be cut"}
        messages.append(msg.model_dump(exclude_none=True))

        if not msg.tool_calls:
            final_answer = msg.content or ""
            if not final_answer:
                # Provider hit a token cap or content filter and returned no text.
                # Emit a synthetic placeholder so the UI shows SOMETHING rather
                # than a blank bubble — and so test harnesses see a clear reason.
                final_answer = (
                    f"[model returned empty content; finish_reason={finish_reason or 'unknown'}]"
                )
            if op_id:
                append_history(op_id, "assistant", final_answer)
            yield {"type": "answer", "content": final_answer}
            yield {"type": "done"}
            return

        # ── Phase 1: parse, enforce per-run cap, announce all calls ──────
        # Pre-parse every tool call up-front and emit a `tool_call` event for
        # each so the UI sees the full batch immediately. Independent calls
        # within a turn execute concurrently in Phase 2.
        calls_info: list[dict[str, Any]] = []  # parallel to msg.tool_calls
        for call in msg.tool_calls:
            name = call.function.name
            try:
                args = json.loads(call.function.arguments or "{}")
            except json.JSONDecodeError:
                args = {"_raw": call.function.arguments}
            total_tool_calls += 1
            yield {"type": "tool_call", "name": name, "args": args, "turn": turn}
            if total_tool_calls > MAX_TOOL_CALLS_PER_RUN:
                yield {"type": "error", "message": f"hit MAX_TOOL_CALLS_PER_RUN ({MAX_TOOL_CALLS_PER_RUN}); stopping to avoid infinite loop"}
                yield {"type": "done"}
                return
            sig = f"{name}:{json.dumps(args, sort_keys=True)}"
            local_handler = None
            pipedream_tool = None
            calls_info.append({
                "call": call, "name": name, "args": args, "sig": sig,
                "local": local_handler, "pipedream": pipedream_tool,
            })

        # ── Phase 2: classify each call (skip / unknown / execute) ───────
        # status: "skip" (already failed twice), "unknown" (no handler), "run"
        for ci in calls_info:
            if failure_signatures.get(ci["sig"], 0) >= 2:
                ci["status"] = "skip"
            elif ci["name"] not in GATEWAY_NAMES:
                ci["status"] = "unknown"
            else:
                ci["status"] = "run"

        # Submit runnable calls to a thread pool. I/O-bound work
        # (httpx, subprocess, Pipedream) overlaps; the slowest call becomes
        # the turn's wall-clock instead of the sum.
        runnable = [ci for ci in calls_info if ci["status"] == "run"]
        if runnable:
            workers = max(1, min(PARALLEL_TOOL_WORKERS, len(runnable)))
            with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
                fut_to_ci = {}
                for ci in runnable:
                    fut = pool.submit(execute_gateway, ci["name"], ci["args"], domain_ctx)
                    fut_to_ci[fut] = ci
                for fut in concurrent.futures.as_completed(fut_to_ci):
                    ci = fut_to_ci[fut]
                    try:
                        ci["result"] = fut.result()
                        ci["exc"] = None
                    except Exception as e:  # noqa: BLE001
                        ci["result"] = None
                        ci["exc"] = e

        # ── Phase 3: emit events + append tool messages in ORIGINAL order ──
        # OpenAI/tool-calling requires each assistant tool_use to be paired
        # with a tool message in the same order; preserve calls_info order.
        for ci in calls_info:
            name = ci["name"]
            sig = ci["sig"]
            call = ci["call"]
            context_content = ""

            if ci["status"] == "skip":
                content = (
                    f"ERROR: this exact call ({name} with these args) has already failed twice. "
                    "Stop retrying it. Either change the argument shape, try a different tool, "
                    "or answer the user with what you already have."
                )
                context_content = content
                yield {"type": "tool_error", "name": name, "error": content}

            elif ci["status"] == "unknown":
                if not pipedream_tool_map:
                    content = (
                        "ERROR: connected account tools are unavailable for this turn. "
                        "Ask the user to reconnect integration for account actions."
                    )
                else:
                    content = f"ERROR: unknown tool {name}"
                context_content = content
                yield {"type": "tool_error", "name": name, "error": content}

            elif ci["exc"] is None:
                result = ci["result"]
                if isinstance(result, dict) and result.get("error"):
                    detail = str(result.get("error"))
                    failure_signatures[sig] = failure_signatures.get(sig, 0) + 1
                    tool_failures_by_name[name] = tool_failures_by_name.get(name, 0) + 1
                    context_content = f"ERROR: {detail}"
                    yield {"type": "tool_error", "name": name, "error": detail}
                else:
                    content, context_content, truncated, raw_chars, warn = _prepare_tool_payloads(name, ci.get("args") or {}, result)
                    if warn:
                        yield {"type": "warning", "message": warn}
                    yield {
                        "type": "tool_result",
                        "name": name,
                        "preview": content[:RESULT_PREVIEW_CHARS],
                        "truncated": truncated,
                        "chars": len(content),
                        "raw_chars": raw_chars,
                    }
            else:
                e = ci["exc"]
                detail = _extract_error_detail(e)
                content = f"ERROR: {detail}"
                failure_signatures[sig] = failure_signatures.get(sig, 0) + 1
                tool_failures_by_name[name] = tool_failures_by_name.get(name, 0) + 1
                context_content = content
                yield {"type": "tool_error", "name": name, "error": detail}
                gateway_args = ci.get("args") if isinstance(ci.get("args"), dict) else {}
                raw_tool_name = str(gateway_args.get("tool_name") or "")
                gateway_action = str(gateway_args.get("action") or "")
                write_intent = gateway_action in {"create_branch", "update_file", "create_pull_request", "execute_tool"} and (
                    raw_tool_name.startswith("github_create")
                    or raw_tool_name.startswith("github_update")
                    or raw_tool_name.startswith("github_delete")
                    or raw_tool_name.startswith("github_merge")
                    or raw_tool_name == ""
                )
                repeated_write_fail = (
                    name == "github_agent_run"
                    and write_intent
                    and tool_failures_by_name[name] >= 2
                    and ("404" in detail or "403" in detail)
                )
                if repeated_write_fail:
                    # Still append this call's tool message before bailing,
                    # so the assistant tool_calls list stays paired in `messages`
                    # (some providers reject unpaired tool_calls on retry).
                    messages.append({"role": "tool", "tool_call_id": call.id, "content": context_content})
                    yield {
                        "type": "error",
                        "message": (
                            f"repeated {name} failures ({tool_failures_by_name[name]}x, 403/404). "
                            "Likely missing GitHub write permissions or unsupported action in current Pipedream connection. "
                            "Reconnect integration with write scopes and retry."
                        ),
                    }
                    yield {"type": "done"}
                    return

            messages.append({"role": "tool", "tool_call_id": call.id, "content": context_content})

    yield {"type": "error", "message": f"hit MAX_TURNS ({MAX_TURNS}) without final answer"}
    yield {"type": "done"}
