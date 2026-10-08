import pytest

from openbot import tools
from openbot.tools import ToolError


def test_editor_create_view_replace_insert(tmp_path):
    root = tmp_path / "ws"
    root.mkdir()
    assert "Created" in tools.run_editor({"command": "create", "path": "notes.md", "file_text": "a\nb\n"}, root)
    assert tools.run_editor({"command": "view", "path": str(root / "notes.md")}, root).splitlines()[0].endswith("a")
    tools.run_editor({"command": "str_replace", "path": "notes.md", "old_str": "b", "new_str": "c"}, root)
    tools.run_editor({"command": "insert", "path": "notes.md", "insert_line": 0, "insert_text": "top"}, root)
    assert (root / "notes.md").read_text() == "top\na\nc\n"


def test_editor_rejects_paths_outside_workspace(tmp_path):
    root = tmp_path / "ws"
    root.mkdir()
    (tmp_path / "secret.txt").write_text("x")
    for bad in ["../secret.txt", str(tmp_path / "secret.txt"), "/etc/passwd"]:
        with pytest.raises(ToolError):
            tools.run_editor({"command": "view", "path": bad}, root)


def test_editor_rejects_symlink_escape(tmp_path):
    root = tmp_path / "ws"
    root.mkdir()
    (tmp_path / "outside.txt").write_text("x")
    (root / "link").symlink_to(tmp_path)
    with pytest.raises(ToolError):
        tools.run_editor({"command": "view", "path": "link/outside.txt"}, root)


def test_str_replace_requires_unique_match(tmp_path):
    root = tmp_path / "ws"
    root.mkdir()
    (root / "f.txt").write_text("x x")
    with pytest.raises(ToolError):
        tools.run_editor({"command": "str_replace", "path": "f.txt", "old_str": "x", "new_str": "y"}, root)


def test_memory_alias_maps_to_memories_dir(tmp_path):
    mem = tmp_path / "memories"
    mem.mkdir()
    tools.run_memory({"command": "create", "path": "/memories/prefs.md", "file_text": "likes python"}, mem)
    assert (mem / "prefs.md").read_text() == "likes python"
    assert "prefs.md" in tools.run_memory({"command": "view", "path": "/memories"}, mem)
    with pytest.raises(ToolError):
        tools.run_memory({"command": "view", "path": "/memories/../other"}, mem)


def test_bash_runs_in_workspace_with_timeout(tmp_path):
    out = tools.run_bash({"command": "pwd"}, tmp_path)
    assert out.strip().endswith(tmp_path.name)
    assert "exit code" in tools.run_bash({"command": "false"}, tmp_path)
    with pytest.raises(ToolError):
        tools.run_bash({"command": ""}, tmp_path)


def test_schedule_routine_validation():
    spec = tools.validate_schedule_routine({"name": "n", "cron": "0 9 * * 1-5", "prompt": "p"})
    assert spec["cron"] == "0 9 * * 1-5"
    with pytest.raises(ToolError):
        tools.validate_schedule_routine({"name": "n", "cron": "not a cron", "prompt": "p"})
