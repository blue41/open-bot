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


def mem_dirs(tmp_path):
    mem, team = tmp_path / "memories", tmp_path / "team"
    mem.mkdir(); team.mkdir()
    return mem, team


def test_memory_alias_maps_to_memories_dir(tmp_path):
    mem, team = mem_dirs(tmp_path)
    tools.run_memory({"command": "create", "path": "/memories/prefs.md", "file_text": "likes python"}, mem, team)
    assert (mem / "prefs.md").read_text() == "likes python"
    assert "prefs.md" in tools.run_memory({"command": "view", "path": "/memories"}, mem, team)
    with pytest.raises(ToolError):
        tools.run_memory({"command": "view", "path": "/memories/../other"}, mem, team)


def test_team_memory_is_shared_and_routed(tmp_path):
    a_mem, team = mem_dirs(tmp_path)
    b_mem = tmp_path / "b"; b_mem.mkdir()
    tools.run_memory({"command": "create", "path": "/memories/team/user.md", "file_text": "Name: Ian"}, a_mem, team)
    assert (team / "user.md").read_text() == "Name: Ian" and not (a_mem / "team").exists()
    # a different bot sees the same team note
    assert "Name: Ian" in tools.run_memory({"command": "view", "path": "/memories/team/user.md"}, b_mem, team)
    assert "user.md" in tools.run_memory({"command": "view", "path": "/memories/team"}, b_mem, team)
    # private notes stay private
    tools.run_memory({"command": "create", "path": "/memories/mine.md", "file_text": "x"}, a_mem, team)
    with pytest.raises(ToolError):
        tools.run_memory({"command": "view", "path": "/memories/mine.md"}, b_mem, team)


def test_root_view_lists_team_as_virtual_entry(tmp_path):
    mem, team = mem_dirs(tmp_path)
    assert tools.run_memory({"command": "view", "path": "/memories"}, mem, team).startswith("team/")
    tools.run_memory({"command": "create", "path": "/memories/a.md", "file_text": "x"}, mem, team)
    out = tools.run_memory({"command": "view", "path": "/memories"}, mem, team).splitlines()
    assert out[0].startswith("team/") and "a.md" in out


def test_team_name_is_reserved_and_cannot_be_dodged(tmp_path):
    mem, team = mem_dirs(tmp_path)
    for path in ["team/x.md", "/memories/./team/x.md", "/memories/a/../team/x.md", "/memories/team//x.md"]:
        tools.run_memory({"command": "create", "path": path, "file_text": path}, mem, team)
        assert not (mem / "team").exists(), path
    assert (team / "x.md").exists()


def test_rename_across_private_and_team_is_refused(tmp_path):
    mem, team = mem_dirs(tmp_path)
    tools.run_memory({"command": "create", "path": "/memories/p.md", "file_text": "x"}, mem, team)
    with pytest.raises(ToolError):
        tools.run_memory({"command": "rename", "path": "/memories/p.md", "new_path": "/memories/team/p.md"}, mem, team)
    tools.run_memory({"command": "create", "path": "/memories/team/t.md", "file_text": "x"}, mem, team)
    with pytest.raises(ToolError):
        tools.run_memory({"command": "rename", "path": "/memories/team/t.md", "new_path": "/memories/t.md"}, mem, team)
    tools.run_memory({"command": "rename", "path": "/memories/team/t.md", "new_path": "/memories/team/t2.md"}, mem, team)
    assert (team / "t2.md").exists()


def test_root_lock_serializes_concurrent_edits(tmp_path):
    """Two threads appending to the same note via str_replace: without the lock, one edit is lost."""
    import threading
    mem, team = mem_dirs(tmp_path)
    (team / "log.md").write_text("END")
    def add(tag):
        for i in range(40):
            tools.run_memory({"command": "str_replace", "path": "/memories/team/log.md",
                              "old_str": "END", "new_str": f"{tag}{i}\nEND"}, mem, team)
    ts = [threading.Thread(target=add, args=(t,)) for t in "AB"]
    [t.start() for t in ts]; [t.join() for t in ts]
    lines = (team / "log.md").read_text().splitlines()
    assert len(lines) == 81 and lines[-1] == "END"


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
