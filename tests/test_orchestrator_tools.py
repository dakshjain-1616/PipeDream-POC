from __future__ import annotations

from orchestrator_tools import DomainContext, execute_gateway


class DummyTool:
    def __init__(self, out):
        self.out = out

    def execute(self, args):
        return {"out": self.out, "args": args}


def test_primary_action_maps_to_pipedream_tool():
    ctx = DomainContext(local_tools={}, pipedream_tools={"github_get_repository": DummyTool("ok")})
    res = execute_gateway(
        "github_agent_run",
        {"action": "get_repository", "params": {"path": {"owner": "a", "repo": "b"}}},
        ctx,
    )
    assert res["raw_tool"] == "github_get_repository"
    assert res["executor"] == "pipedream"
    assert res["result"]["out"] == "ok"


def test_execute_tool_fallback_allows_domain_tool_name():
    ctx = DomainContext(local_tools={}, pipedream_tools={"github_list_issues": DummyTool("issues")})
    res = execute_gateway(
        "github_agent_run",
        {"action": "execute_tool", "tool_name": "github_list_issues", "params": {"query": {"state": "open"}}},
        ctx,
    )
    assert res["raw_tool"] == "github_list_issues"
    assert res["result"]["out"] == "issues"


def test_execute_tool_rejects_cross_domain_tool_name():
    ctx = DomainContext(local_tools={}, pipedream_tools={})
    res = execute_gateway(
        "github_agent_run",
        {"action": "execute_tool", "tool_name": "googledrive_list_files", "params": {}},
        ctx,
    )
    assert "error" in res
    assert "not allowed" in res["error"]


def test_gateway_reports_missing_action():
    ctx = DomainContext(local_tools={}, pipedream_tools={})
    res = execute_gateway("local_ops_run", {"params": {}}, ctx)
    assert "error" in res


def test_local_tool_path_is_supported():
    ctx = DomainContext(local_tools={"now": lambda args: {"iso_utc": "x"}}, pipedream_tools={})
    res = execute_gateway("local_ops_run", {"action": "now", "params": {}}, ctx)
    assert res["executor"] == "local"
    assert res["result"]["iso_utc"] == "x"
