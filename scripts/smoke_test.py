"""End-to-end smoke test for the multi-tool agent.

Runs a realistic multi-step prompt against the live agent (Pipedream tools +
local web_search/fetch_url) and prints the event stream as it streams.

Usage:
    .venv/bin/python scripts/smoke_test.py
    .venv/bin/python scripts/smoke_test.py --prompt "your custom prompt"

Requires:
- PIPEDREAM_CLIENT_ID / PIPEDREAM_CLIENT_SECRET / PIPEDREAM_PROJECT_ID and OPENROUTER_API_KEY in env (loaded from .env)
- At least one provider linked for the local "me" operator
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

# allow running from repo root or scripts/
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv

load_dotenv(ROOT / ".env")

import store  # noqa: E402
from agent import run_agent_with_ids  # noqa: E402

DEFAULT_PROMPT = (
    "Find my repo whose name contains 'calorie' or 'tracker' (case-insensitive). "
    "If you find one, fetch the latest stable Node.js LTS version from nodejs.org. "
    "Summarise: repo name + default branch + current LTS. Do NOT open a PR yet."
)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--prompt", default=DEFAULT_PROMPT)
    ap.add_argument("--op-id", default="me")
    args = ap.parse_args()

    links = store.links_for(args.op_id)
    if not links:
        print(f"ERROR: no integrations linked for op_id={args.op_id!r}.")
        print("Connect at least one provider through the UI first.")
        return 2

    # Internal store keys (`github`, `google-drive`) → Pipedream SDK keys.
    _PIPEDREAM_KEY = {"github": "github", "google-drive": "googledrive"}
    providers = sorted({_PIPEDREAM_KEY.get(l["provider"], l["provider"]) for l in links})
    account_id_by_provider = {}
    for l in links:
        account_id_by_provider[l["provider"]] = l["account_id"]
    account_ids = list(account_id_by_provider.values())

    print(f"= prompt =\n{args.prompt}\n")
    print(f"= providers = {providers}")
    print(f"= account_ids = {account_ids}\n")

    for event in run_agent_with_ids(
        args.prompt, account_ids, providers, op_id=args.op_id, account_by_provider=account_id_by_provider
    ):
        t = event.get("type", "?")
        if t == "tools_loaded":
            print(f"[{t}] count={event['count']} sample={event['sample']}")
        elif t == "tool_call":
            print(f"[{t}] {event['name']}  args={json.dumps(event['args'])[:200]}")
        elif t == "tool_result":
            mark = " (truncated)" if event.get("truncated") else ""
            print(f"[{t}] {event['name']}{mark}\n    preview: {event['preview']}")
        elif t == "tool_error":
            print(f"[{t}] {event['name']}\n    error: {event['error'][:400]}")
        elif t == "answer":
            print("\n= answer =\n" + event["content"])
        elif t == "error":
            print(f"[{t}] {event['message']}")
        elif t == "done":
            print("\n[done]")
        else:
            print(f"[{t}] {event}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
