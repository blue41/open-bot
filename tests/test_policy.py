from openbot.policy import approval_reason


def test_read_only_commands_auto_run():
    assert approval_reason("bash", {"command": "ls -la"}) is None
    assert approval_reason("bash", {"command": "git status"}) is None
    assert approval_reason("bash", {"command": "/bin/cat notes.txt"}) is None
    assert approval_reason("bash", {"restart": True}) is None


def test_mutating_or_unknown_commands_are_gated():
    assert approval_reason("bash", {"command": "rm -rf build"})
    assert approval_reason("bash", {"command": "python3 script.py"})
    assert approval_reason("bash", {"command": "git push origin main"})


def test_shell_operators_are_gated_even_with_safe_binaries():
    assert approval_reason("bash", {"command": "ls && rm -rf /"})
    assert approval_reason("bash", {"command": "cat a > b"})
    assert approval_reason("bash", {"command": "echo $(whoami)"})
    assert approval_reason("bash", {"command": "ls | head"})


def test_autonomous_bots_skip_bash_gate_but_not_routines():
    assert approval_reason("bash", {"command": "rm -rf build"}, autonomy="autonomous") is None
    assert approval_reason("schedule_routine", {"name": "x", "cron": "* * * * *", "prompt": "y"}, autonomy="autonomous")


def test_editor_and_memory_are_not_gated():
    assert approval_reason("str_replace_based_edit_tool", {"command": "create", "path": "a.txt"}) is None
    assert approval_reason("memory", {"command": "view", "path": "/memories"}) is None
