# Prompting Module

This folder owns prompt construction for the runtime agent.

- `system_prompt.py`: canonical production system prompt builder.
- `__init__.py`: package export for `build_main_system_prompt`.

The default prompt target is approximately 22000 tokens by default (estimated as chars/4).
Override with `AGENT_PROMPT_TARGET_TOKENS`.
