# Pipedream Agent Architecture

## Runtime files
- `server.py`: FastAPI API surface (connections, webhook, chat SSE).
- `agent.py`: generator-based orchestration loop for LLM + tools.
- `tools_custom.py`: local non-Pipedream tools (web utilities, parsing, formatting, helpers).
- `pipedream_api.py`: direct Pipedream hub/session/account API adapter.
- `store.py`: local persistence for operators, links, sessions, and logs.

## Prompt files
- `prompting/system_prompt.py`: identity, role, greeting, and hallucination controls.

## High-level loop
1. Resolve connected providers/accounts from `server.py` and `store.py`.
2. Fetch/cached tool schemas from Pipedream in `agent.py`.
3. Build canonical large system prompt from `prompting/system_prompt.py`.
4. Expose only gateway tools (`github_agent_run`, `drive_agent_run`, `local_ops_run`, `web_ops_run`) to the model.
5. Route gateway actions to raw Pipedream/local tools via deterministic domain handlers.
6. Execute iterative tool-call loop until final answer or max turns.
7. Stream events over SSE for UI observability.
