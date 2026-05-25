# CLAUDE.md

## Authoritative runtime
- Main app: `server.py`
- Main agent engine: `agent.py`
- Main prompt source: `prompting/system_prompt.py`

## Architecture intent
This is a demo-grade POC that must remain responsive even when integrations degrade.

Rules:
- Greeting-only prompts should answer immediately.
- Chat must continue even if Pipedream connected tools fail.
- Account-specific actions should emit clear warnings when reconnect is required.
- Provider identifiers are canonicalized to `github` and `google-drive`.

## Prompt profile
- Default target: `AGENT_PROMPT_TARGET_TOKENS=22000`
- Prompt composition lives only in `prompting/system_prompt.py`

## Added local tools
- `filesystem_read(path, max_chars)`
- `filesystem_write(path, content, mode)`
- `shell_exec_safe(command, timeout_s)`
- `json_schema_validate(instance, schema)`
- `html_to_markdown(html, max_chars)`
- `url_metadata(url)`

## Runbook
```bash
cd /home/daksh/StackOne
.venv/bin/uvicorn server:app --host 127.0.0.1 --port 9010
```

Checks:
```bash
curl -sS http://127.0.0.1:9010/api/health
curl -N -X POST http://127.0.0.1:9010/api/chat -H 'Content-Type: application/json' -d '{"prompt":"hello"}'
```
