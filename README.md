# Pipedream Engineering Console

POC for a Pipedream Connect + gateway-orchestrated chat runtime.

Primary runtime surfaces:
- `server.py`: authoritative web/API runtime
- `agent.py`: agent orchestration loop
- `prompting/system_prompt.py`: canonical large system prompt builder

## Setup

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -e .
cp .env.example .env
```

Required env vars in `.env`:
- `PIPEDREAM_CLIENT_ID`
- `PIPEDREAM_CLIENT_SECRET`
- `PIPEDREAM_PROJECT_ID`
- `OPENROUTER_API_KEY`

Optional prompt/persona tuning:
- `AGENT_PROMPT_TARGET_TOKENS` (default: `22000`)
- `AGENT_PERSONA_NAME` (default: `Forge`)

## Run

```bash
cd /home/daksh/StackOne
.venv/bin/uvicorn server:app --host 127.0.0.1 --port 9010
```

Open:
- `http://127.0.0.1:9010/`

## Behavior notes

- Simple greetings (`hi`, `hello`, etc.) return immediately through a fast path.
- If connected-account tools fail, chat still works via local/web fallback.
- Connection state is normalized (`github`, `google-drive`) to prevent UI disconnect flicker.

## Local toolset highlights

Model-visible tool catalog is now gateway-based:
- `github_agent_run(action, params)`
- `drive_agent_run(action, params)`
- `local_ops_run(action, params)`
- `web_ops_run(action, params)`

Underlying local tools include web/search/extract/diff/math plus:
- `filesystem_read`, `filesystem_write`, `filesystem_copy`, `filesystem_move`, `filesystem_delete_safe`
- `batch_file_replace`, `file_stats_summary`, `repo_tree_snapshot`
- `json_pretty_print`, `csv_to_json`, `json_path_extract`, `regex_find_all`
- `text_diff_unified`, `shell_exec_safe`, `json_schema_validate`, `html_to_markdown`, `url_metadata`

## Health + chat smoke checks

```bash
curl -sS http://127.0.0.1:9010/api/health

curl -N -X POST http://127.0.0.1:9010/api/chat \
  -H 'Content-Type: application/json' \
  -d '{"prompt":"hello"}'
```
