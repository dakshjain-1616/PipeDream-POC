from __future__ import annotations

from pathlib import Path

from prompting import build_main_system_prompt
from tools_custom import (
    batch_file_replace,
    csv_to_json,
    file_stats_summary,
    filesystem_copy,
    filesystem_delete_safe,
    filesystem_move,
    json_path_extract,
    json_pretty_print,
    regex_find_all,
    repo_tree_snapshot,
    text_diff_unified,
)


def test_system_prompt_target_is_22k_plus_estimate() -> None:
    prompt = build_main_system_prompt()
    assert max(1, len(prompt) // 4) >= 22000


def test_new_read_tools_work() -> None:
    pretty = json_pretty_print({"value": {"b": 2, "a": 1}})
    assert '"a": 1' in pretty["json"]

    csv_rows = csv_to_json({"text": "name,age\nana,10\nbob,20\n"})
    assert csv_rows["row_count"] == 2
    assert csv_rows["rows"][0]["name"] == "ana"

    extracted = json_path_extract({"value": {"a": {"b": [{"id": 7}]}}, "path": "a.b.0.id"})
    assert extracted["value"] == 7

    rx = regex_find_all({"text": "v1 v2 v3", "pattern": r"v\d"})
    assert rx["count"] == 3

    d = text_diff_unified({"old": "a\nb\n", "new": "a\nc\n"})
    assert "@@" in d["diff"]


def test_new_write_tools_work(tmp_path: Path) -> None:
    # Keep all paths inside workspace root by creating under repo-local tests/.tmp
    base = Path("tests/tmp_tools")
    base.mkdir(parents=True, exist_ok=True)

    src = base / "src.txt"
    src.write_text("hello old world\n", encoding="utf-8")

    copy_out = filesystem_copy({"src": str(src), "dst": str(base / "copy.txt")})
    assert copy_out["ok"] is True

    move_out = filesystem_move({"src": str(base / "copy.txt"), "dst": str(base / "moved.txt")})
    assert move_out["ok"] is True

    rep = batch_file_replace({"path": str(base / "moved.txt"), "pattern": "old", "replacement": "new"})
    assert rep["ok"] is True
    assert rep["replacements"] == 1

    stats = file_stats_summary({"path": str(base / "moved.txt")})
    assert stats["size_bytes"] > 0
    assert stats["line_count"] >= 1

    tree = repo_tree_snapshot({"path": str(base), "max_entries": 20})
    assert any(e["path"].endswith("moved.txt") for e in tree["entries"])

    deleted = filesystem_delete_safe({"path": str(base / "moved.txt")})
    assert deleted["ok"] is True

    # Cleanup source file too
    filesystem_delete_safe({"path": str(src)})
