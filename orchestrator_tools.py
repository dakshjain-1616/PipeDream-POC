from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable


@dataclass(frozen=True)
class DomainContext:
    local_tools: dict[str, Callable[[dict[str, Any]], dict[str, Any]]]
    pipedream_tools: dict[str, Any] = field(default_factory=dict)
    pipedream_client: Any | None = None
    external_user_id: str | None = None
    account_by_provider: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class DomainSpec:
    name: str
    gateway_tool: str
    description: str
    primary_actions: dict[str, str]
    allowed_prefixes: tuple[str, ...]


DOMAIN_SPECS: tuple[DomainSpec, ...] = (
    DomainSpec(
        name="github",
        gateway_tool="github_agent_run",
        description="GitHub domain gateway. Use for repo/user/branch/PR operations.",
        primary_actions={
            "get_authenticated_user": "github_get_authenticated_user",
            "list_repositories": "github_list_authenticated_user_repositories",
            "get_repository": "github_get_repository",
            "list_repository_content": "github_get_repository_content",
            "create_branch": "github_create_branch",
            "update_file": "github_update_file",
            "create_pull_request": "github_create_pull_request",
            "list_pull_requests": "github_list_pull_requests",
        },
        allowed_prefixes=("github_",),
    ),
    DomainSpec(
        name="drive",
        gateway_tool="drive_agent_run",
        description="Google Drive domain gateway. Use for file listing/reads/writes/shares.",
        primary_actions={
            "list_files": "googledrive_list_files",
            "get_file": "googledrive_get_file",
            "create_file": "googledrive_create_file",
            "update_file": "googledrive_update_file",
            "share_file": "share_drive_file",
        },
        allowed_prefixes=("googledrive_", "share_drive_"),
    ),
    DomainSpec(
        name="local",
        gateway_tool="local_ops_run",
        description="Local workspace and utility operations gateway.",
        primary_actions={
            "now": "now",
            "calculator": "calculator",
            "summarize": "summarize",
            "extract": "extract",
            "regex_extract": "regex_extract",
            "diff_text": "diff_text",
            "markdown_table": "markdown_table",
            "filesystem_read": "filesystem_read",
            "filesystem_write": "filesystem_write",
            "shell_exec_safe": "shell_exec_safe",
            "json_schema_validate": "json_schema_validate",
            "html_to_markdown": "html_to_markdown",
            "url_metadata": "url_metadata",
        },
        allowed_prefixes=(
            "now",
            "calculator",
            "summarize",
            "extract",
            "regex_extract",
            "diff_text",
            "markdown_table",
            "filesystem_",
            "shell_exec_safe",
            "json_schema_validate",
            "html_to_markdown",
            "url_metadata",
        ),
    ),
    DomainSpec(
        name="web",
        gateway_tool="web_ops_run",
        description="Public web/data utilities gateway for search/fetch/metadata.",
        primary_actions={
            "web_search": "web_search",
            "fetch_url": "fetch_url",
            "wikipedia": "wikipedia",
            "http_request": "http_request",
            "url_metadata": "url_metadata",
            "html_to_markdown": "html_to_markdown",
        },
        allowed_prefixes=("web_", "fetch_url", "wikipedia", "http_request", "url_metadata", "html_to_markdown"),
    ),
)

DOMAIN_BY_GATEWAY: dict[str, DomainSpec] = {d.gateway_tool: d for d in DOMAIN_SPECS}


def _allowed_actions(spec: DomainSpec) -> list[str]:
    return sorted([*spec.primary_actions.keys(), "execute_tool"])


def _gateway_schema(spec: DomainSpec) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": spec.gateway_tool,
            "description": spec.description,
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": _allowed_actions(spec)},
                    "tool_name": {
                        "type": "string",
                        "description": "Required only when action=execute_tool; must belong to this domain.",
                    },
                    "params": {"type": "object", "default": {}},
                },
                "required": ["action"],
            },
        },
    }


GATEWAY_SCHEMAS: list[dict[str, Any]] = [_gateway_schema(spec) for spec in DOMAIN_SPECS]
GATEWAY_NAMES: set[str] = {s["function"]["name"] for s in GATEWAY_SCHEMAS}


def _matches_allowed_prefix(tool_name: str, prefixes: tuple[str, ...]) -> bool:
    for prefix in prefixes:
        if tool_name.startswith(prefix):
            return True
    return False


def _resolve_tool_name(spec: DomainSpec, args: dict[str, Any]) -> tuple[str | None, str | None]:
    action = str(args.get("action") or "").strip()
    if not action:
        return None, "missing required field: action"

    if action == "execute_tool":
        tool_name = str(args.get("tool_name") or "").strip()
        if not tool_name:
            return None, "action execute_tool requires tool_name"
        if not _matches_allowed_prefix(tool_name, spec.allowed_prefixes):
            return None, f"tool_name {tool_name!r} is not allowed in domain {spec.name}"
        return tool_name, None

    mapped = spec.primary_actions.get(action)
    if mapped is None:
        return None, f"unknown action: {action}; known_actions={_allowed_actions(spec)}"
    return mapped, None


def _pick_proxy_account(tool_name: str, ctx: DomainContext) -> tuple[str | None, str | None]:
    if tool_name.startswith("github_"):
        return ctx.account_by_provider.get("github"), "github"
    if tool_name.startswith("googledrive_") or tool_name.startswith("share_drive_"):
        return ctx.account_by_provider.get("google-drive"), "google-drive"
    return None, None


def _github_proxy_request(tool_name: str, params: dict[str, Any]) -> tuple[str, str, dict[str, Any] | None, dict[str, Any] | None]:
    if tool_name == "github_get_authenticated_user":
        return "get", "https://api.github.com/user", None, None

    if tool_name == "github_list_authenticated_user_repositories":
        query = params.get("query") if isinstance(params.get("query"), dict) else {}
        for k in ("per_page", "page", "sort", "direction", "type"):
            if k in params and k not in query:
                query[k] = params[k]
        return "get", "https://api.github.com/user/repos", query or None, None

    if tool_name == "github_get_repository":
        path = params.get("path") if isinstance(params.get("path"), dict) else {}
        owner = path.get("owner") or params.get("owner")
        repo = path.get("repo") or params.get("repo")
        return "get", f"https://api.github.com/repos/{owner}/{repo}", None, None

    if tool_name == "github_get_repository_content":
        path = params.get("path") if isinstance(params.get("path"), dict) else {}
        owner = path.get("owner") or params.get("owner")
        repo = path.get("repo") or params.get("repo")
        file_path = path.get("path") if isinstance(path.get("path"), str) else (params.get("file_path") or "")
        q = params.get("query") if isinstance(params.get("query"), dict) else {}
        return "get", f"https://api.github.com/repos/{owner}/{repo}/contents/{file_path}".rstrip("/"), q or None, None

    if tool_name == "github_create_branch":
        path = params.get("path") if isinstance(params.get("path"), dict) else {}
        body = params.get("body") if isinstance(params.get("body"), dict) else {}
        owner = path.get("owner") or params.get("owner")
        repo = path.get("repo") or params.get("repo")
        data = {"ref": body.get("ref") or body.get("name") or params.get("ref"), "sha": body.get("sha") or params.get("sha")}
        return "post", f"https://api.github.com/repos/{owner}/{repo}/git/refs", None, data

    if tool_name == "github_update_file":
        path = params.get("path") if isinstance(params.get("path"), dict) else {}
        body = params.get("body") if isinstance(params.get("body"), dict) else {}
        owner = path.get("owner") or params.get("owner")
        repo = path.get("repo") or params.get("repo")
        file_path = path.get("path") or params.get("file_path")
        return "put", f"https://api.github.com/repos/{owner}/{repo}/contents/{file_path}", None, body

    if tool_name == "github_create_pull_request":
        path = params.get("path") if isinstance(params.get("path"), dict) else {}
        body = params.get("body") if isinstance(params.get("body"), dict) else {}
        owner = path.get("owner") or params.get("owner")
        repo = path.get("repo") or params.get("repo")
        return "post", f"https://api.github.com/repos/{owner}/{repo}/pulls", None, body

    if tool_name == "github_list_pull_requests":
        path = params.get("path") if isinstance(params.get("path"), dict) else {}
        query = params.get("query") if isinstance(params.get("query"), dict) else {}
        owner = path.get("owner") or params.get("owner")
        repo = path.get("repo") or params.get("repo")
        return "get", f"https://api.github.com/repos/{owner}/{repo}/pulls", query or None, None

    raise ValueError(f"unsupported github tool {tool_name}")


def _drive_proxy_request(tool_name: str, params: dict[str, Any]) -> tuple[str, str, dict[str, Any] | None, dict[str, Any] | None]:
    if tool_name == "googledrive_list_files":
        query = params.get("query") if isinstance(params.get("query"), dict) else {}
        return "get", "https://www.googleapis.com/drive/v3/files", query or None, None

    if tool_name == "googledrive_get_file":
        file_id = params.get("file_id") or params.get("id")
        query = params.get("query") if isinstance(params.get("query"), dict) else {}
        return "get", f"https://www.googleapis.com/drive/v3/files/{file_id}", query or None, None

    if tool_name == "googledrive_create_file":
        body = params.get("body") if isinstance(params.get("body"), dict) else {}
        query = params.get("query") if isinstance(params.get("query"), dict) else {}
        return "post", "https://www.googleapis.com/drive/v3/files", query or None, body

    if tool_name == "googledrive_update_file":
        file_id = params.get("file_id") or params.get("id")
        body = params.get("body") if isinstance(params.get("body"), dict) else {}
        query = params.get("query") if isinstance(params.get("query"), dict) else {}
        return "patch", f"https://www.googleapis.com/drive/v3/files/{file_id}", query or None, body

    raise ValueError(f"unsupported drive tool {tool_name}")


def _execute_via_pipedream_proxy(tool_name: str, params: dict[str, Any], ctx: DomainContext) -> dict[str, Any]:
    if ctx.pipedream_client is None or not ctx.external_user_id:
        return {"error": "pipedream client not configured"}

    account_id, provider = _pick_proxy_account(tool_name, ctx)
    if not account_id:
        return {"error": f"no connected {provider or 'required'} account available"}

    if tool_name.startswith("github_"):
        method, url, query, body = _github_proxy_request(tool_name, params)
    elif tool_name.startswith("googledrive_"):
        method, url, query, body = _drive_proxy_request(tool_name, params)
    else:
        return {"error": f"unsupported proxied tool: {tool_name}"}

    proxy = ctx.pipedream_client.proxy
    kwargs: dict[str, Any] = {"external_user_id": ctx.external_user_id, "account_id": account_id}
    if query:
        kwargs["params"] = query
    if body:
        kwargs["body"] = body

    if method == "get":
        resp = proxy.get(url, **kwargs)
    elif method == "post":
        resp = proxy.post(url, **kwargs)
    elif method == "put":
        resp = proxy.put(url, **kwargs)
    elif method == "patch":
        resp = proxy.patch(url, **kwargs)
    elif method == "delete":
        resp = proxy.delete(url, **kwargs)
    else:
        return {"error": f"unsupported method {method}"}

    return {"executor": "pipedream_proxy", "provider": provider, "account_id": account_id, "result": resp}


def _execute_one(tool_name: str, params: Any, ctx: DomainContext) -> dict[str, Any]:
    safe_params = params if isinstance(params, dict) else {}

    if tool_name in ctx.local_tools:
        return {"executor": "local", "result": ctx.local_tools[tool_name](safe_params)}

    proxied = _execute_via_pipedream_proxy(tool_name, safe_params, ctx)
    if "error" not in proxied:
        return {"executor": proxied.get("executor", "pipedream_proxy"), "result": proxied.get("result")}

    tool = ctx.pipedream_tools.get(tool_name)
    if tool is None:
        return {"error": proxied["error"] if proxied.get("error") else f"underlying tool unavailable: {tool_name}"}
    return {"executor": "pipedream", "result": tool.execute(safe_params)}


def execute_gateway(name: str, args: dict[str, Any], ctx: DomainContext) -> dict[str, Any]:
    spec = DOMAIN_BY_GATEWAY.get(name)
    if spec is None:
        return {"error": f"unknown gateway: {name}"}

    tool_name, err = _resolve_tool_name(spec, args)
    if err:
        return {"error": err, "domain": spec.name}

    executed = _execute_one(str(tool_name), args.get("params") or {}, ctx)
    if "error" in executed:
        return {"error": executed["error"], "domain": spec.name, "raw_tool": tool_name}

    return {
        "domain": spec.name,
        "gateway_action": str(args.get("action") or ""),
        "raw_tool": str(tool_name),
        "executor": executed["executor"],
        "result": executed["result"],
    }


def build_pipedream_tool_map(tools_obj: Any | None) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if tools_obj is None:
        return out
    for item in getattr(tools_obj, "tools", []) or []:
        nm = getattr(item, "name", None)
        if not nm:
            continue
        try:
            out[str(nm)] = tools_obj.get_tool(str(nm))
        except Exception:
            continue
    return out


def compact_tool_context(raw_json: str, char_limit: int) -> str:
    if char_limit <= 0 or len(raw_json) <= char_limit:
        return raw_json
    return raw_json[:char_limit] + f"\n\n[TRUNCATED_FOR_MODEL_CONTEXT original_chars={len(raw_json)} limit={char_limit}]"
