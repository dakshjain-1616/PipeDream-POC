"""Multi-persona test harness for the Pipedream workflow agent.

Drives the agent through several realistic personas in sequence and reports a
verdict per scenario. Each scenario declares:

    - persona: who is asking (shapes the system-prompt suffix)
    - prompt: the user message
    - must_call_any / must_call_all: tool-name globs the run must include
    - must_not_call: tool-name globs that should NOT fire
    - max_turns_budget: soft cap; warn if exceeded
    - expect_keywords: optional substrings the final answer should contain

The harness prints a structured report and exits non-zero if any scenario
fails on the hard assertions.

Usage:
    .venv/bin/python scripts/test_harness.py
    .venv/bin/python scripts/test_harness.py --only "tech writer"
    .venv/bin/python scripts/test_harness.py --reset-history --reset-cache
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(ROOT / ".env")

import store  # noqa: E402
from agent import clear_history, run_agent_with_ids  # noqa: E402
from tools_custom import cache_clear  # noqa: E402


# ─── personas ───


PERSONAS = {
    "eng-manager": (
        "You are addressed by an engineering manager. They care about portfolio-level "
        "summaries, project health, and prioritisation. Default to concise lists and "
        "tables. Always cite sources."
    ),
    "ic-engineer": (
        "You are addressed by an individual contributor. They care about repo-level "
        "details and concrete commands. Be specific about file paths and versions."
    ),
    "tech-writer": (
        "You are addressed by a technical writer maintaining docs. They want clean diffs, "
        "current version numbers, and well-formatted markdown output."
    ),
    "sre": (
        "You are addressed by an SRE. They care about reliability, recent failures, and "
        "exact timestamps. Use the now() tool for date math."
    ),
}


# ─── scenarios ───


@dataclass
class Scenario:
    id: str
    persona: str
    prompt: str
    must_call_any: list[str] = field(default_factory=list)
    must_call_all: list[str] = field(default_factory=list)
    must_not_call: list[str] = field(default_factory=list)
    max_turns_budget: int = 8
    expect_keywords: list[str] = field(default_factory=list)


SCENARIOS: list[Scenario] = [
    Scenario(
        id="eng-mgr.portfolio",
        persona="eng-manager",
        prompt=(
            "Give me a markdown table of my 5 most recently updated repos with "
            "columns: name, default_branch, visibility."
        ),
        must_call_any=["github_list_*repositor*", "github_*list*repos*"],
        # markdown output is acceptable whether produced directly or via the helper tool
        expect_keywords=["|", "---"],
        max_turns_budget=6,
    ),
    Scenario(
        id="ic.versions",
        persona="ic-engineer",
        prompt=(
            "What's the current latest stable version of Python? Use the calculator to "
            "tell me how many releases ago 3.10 was if each minor release is ~12 months."
        ),
        must_call_any=["web_search", "wikipedia", "fetch_url", "http_request"],
        must_call_all=["calculator"],
        max_turns_budget=8,
    ),
    Scenario(
        id="tech-writer.diff",
        persona="tech-writer",
        prompt=(
            "Here are two README snippets:\n"
            "OLD:\n# Project\nRequires Node 18.\n\n"
            "NEW:\n# Project\nRequires Node 24 LTS.\n\n"
            "Compute a unified diff and tell me the count of added/removed lines."
        ),
        must_call_all=["diff_text"],
        must_not_call=["web_search", "fetch_url"],
        expect_keywords=["added", "removed"],
        max_turns_budget=4,
    ),
    Scenario(
        id="sre.timecheck",
        persona="sre",
        prompt="What's the current UTC time, and what day of the week is it?",
        must_call_all=["now"],
        must_not_call=["github_*", "web_search", "fetch_url"],
        expect_keywords=[":"],
        max_turns_budget=3,
    ),
    Scenario(
        id="eng-mgr.extract",
        persona="eng-manager",
        prompt=(
            "Look up FastAPI on Wikipedia and return JSON with these keys: creator, "
            "initial_release_year, programming_language."
        ),
        must_call_all=["wikipedia"],
        expect_keywords=["creator", "initial_release_year", "programming_language"],
        max_turns_budget=5,
    ),
]


# ─── runner ───


@dataclass
class ScenarioResult:
    id: str
    ok: bool
    turns: int
    tool_calls: list[str]
    tool_errors: list[tuple[str, str]]
    final_answer: str
    duration_s: float
    notes: list[str]


def _glob_any(name: str, patterns: list[str]) -> bool:
    return any(fnmatch.fnmatch(name, p) for p in patterns)


def _run_one(
    scen: Scenario, account_ids: list[str], providers: list[str], op_id: str
) -> ScenarioResult:
    notes: list[str] = []
    tool_calls: list[str] = []
    tool_errors: list[tuple[str, str]] = []
    final_answer = ""
    turns = 0
    persona_pre = PERSONAS.get(scen.persona, "")
    prompt = (persona_pre + "\n\n" + scen.prompt).strip() if persona_pre else scen.prompt

    t0 = time.time()
    try:
        for event in run_agent_with_ids(prompt, account_ids, providers, op_id=op_id):
            t = event.get("type")
            if t == "thinking":
                turns = max(turns, int(event.get("turn", 0)) + 1)
            elif t == "tool_call":
                tool_calls.append(event["name"])
            elif t == "tool_error":
                tool_errors.append((event["name"], event["error"][:200]))
            elif t == "answer":
                final_answer = event.get("content") or ""
            elif t == "error":
                notes.append(f"stream error: {event.get('message')}")
    except Exception as e:  # noqa: BLE001
        notes.append(f"exception: {e}")
    duration = time.time() - t0

    ok = True
    if scen.must_call_all:
        for pat in scen.must_call_all:
            if not any(fnmatch.fnmatch(c, pat) for c in tool_calls):
                ok = False
                notes.append(f"missing required tool match for pattern {pat!r}")
    if scen.must_call_any:
        if not any(_glob_any(c, scen.must_call_any) for c in tool_calls):
            ok = False
            notes.append(f"none of these tool patterns called: {scen.must_call_any}")
    if scen.must_not_call:
        for c in tool_calls:
            if _glob_any(c, scen.must_not_call):
                ok = False
                notes.append(f"forbidden tool called: {c}")
                break
    if scen.expect_keywords:
        low = final_answer.lower()
        missing = [k for k in scen.expect_keywords if k.lower() not in low]
        if missing:
            ok = False
            notes.append(f"final answer missing keywords: {missing}")
    if turns > scen.max_turns_budget:
        notes.append(f"WARN: used {turns} turns (budget {scen.max_turns_budget})")

    return ScenarioResult(
        id=scen.id,
        ok=ok,
        turns=turns,
        tool_calls=tool_calls,
        tool_errors=tool_errors,
        final_answer=final_answer,
        duration_s=duration,
        notes=notes,
    )


def _print_result(r: ScenarioResult) -> None:
    badge = "PASS" if r.ok else "FAIL"
    print(f"\n[{badge}] {r.id}  turns={r.turns}  time={r.duration_s:.1f}s")
    print(f"  tool_calls ({len(r.tool_calls)}): {r.tool_calls}")
    if r.tool_errors:
        print(f"  tool_errors ({len(r.tool_errors)}):")
        for name, err in r.tool_errors:
            print(f"    - {name}: {err[:160]}")
    for n in r.notes:
        print(f"  note: {n}")
    if r.final_answer:
        snippet = r.final_answer.replace("\n", " ")
        print(f"  answer: {snippet[:240]}{'…' if len(snippet) > 240 else ''}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", help="Substring filter on scenario id.")
    ap.add_argument("--op-id", default="me")
    ap.add_argument("--reset-history", action="store_true")
    ap.add_argument("--reset-cache", action="store_true")
    args = ap.parse_args()

    links = store.links_for(args.op_id)
    if not links:
        print(f"ERROR: no integrations linked for op_id={args.op_id!r}.")
        return 2
    # Internal store keys (`github`, `google-drive`) → Pipedream SDK keys.
    _PIPEDREAM_KEY = {"github": "github", "google-drive": "googledrive"}
    providers = sorted({_PIPEDREAM_KEY.get(l["provider"], l["provider"]) for l in links})
    account_ids = [l["account_id"] for l in links]

    if args.reset_history:
        clear_history(args.op_id)
        print("(history cleared)")
    if args.reset_cache:
        cache_clear()
        print("(cache cleared)")

    scenarios = SCENARIOS
    if args.only:
        scenarios = [s for s in SCENARIOS if args.only.lower() in s.id.lower()]
        if not scenarios:
            print(f"no scenarios match --only {args.only!r}")
            return 2

    print(f"= harness =  providers={providers}  scenarios={len(scenarios)}")
    results: list[ScenarioResult] = []
    for scen in scenarios:
        # Each scenario starts fresh (no prior history) so failures isolate cleanly.
        clear_history(args.op_id)
        r = _run_one(scen, account_ids, providers, args.op_id)
        results.append(r)
        _print_result(r)

    passes = sum(1 for r in results if r.ok)
    fails = sum(1 for r in results if not r.ok)
    total_tools = sum(len(r.tool_calls) for r in results)
    total_errs = sum(len(r.tool_errors) for r in results)
    avg_turns = sum(r.turns for r in results) / max(1, len(results))
    print("\n= summary =")
    print(f"  pass={passes}  fail={fails}  total_tool_calls={total_tools}  "
          f"tool_errors={total_errs}  avg_turns={avg_turns:.1f}")
    print(json.dumps(
        {"results": [
            {"id": r.id, "ok": r.ok, "turns": r.turns,
             "tools": r.tool_calls, "duration_s": round(r.duration_s, 2)}
            for r in results
        ]},
        indent=2,
    ))
    return 0 if fails == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
