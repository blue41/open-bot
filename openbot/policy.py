"""Approval policy: decides which tool calls run on their own and which pause for a human.

Allowlist, not blocklist: a bash command auto-runs only when it is a single read-only
executable with no shell operators. Everything else pauses for approval unless the bot's
autonomy is 'autonomous'. schedule_routine is always gated - it creates standing behavior -
and so is run_with_secrets, since the command decides where a secret goes.
"""

import shlex

SHELL_META = set(";&|<>`$\n")

READ_ONLY_BINS = {
    "ls", "cat", "head", "tail", "wc", "grep", "rg", "find", "pwd", "echo", "date",
    "which", "file", "stat", "tree", "du", "df", "whoami", "uname", "sort", "uniq",
    "cut", "diff", "jq", "env", "printenv", "basename", "dirname", "realpath", "true",
}
GIT_READ_ONLY = {"status", "log", "diff", "show", "branch", "remote", "rev-parse", "ls-files"}

ALWAYS_GATED = {"schedule_routine": "Creates a recurring routine that will run on its own."}


def secrets_reason(tool_input: dict) -> str:
    """run_with_secrets is gated even on Auto: the command could send a secret anywhere."""
    names = tool_input.get("secrets")
    names = ", ".join(map(str, names)) if isinstance(names, list) and names else "secrets"
    return f"Runs a command with {names}. Check where it sends them."


def approval_reason(tool_name: str, tool_input: dict, autonomy: str = "supervised") -> str | None:
    """Return a human-readable reason this call needs approval, or None to auto-run."""
    if tool_name in ALWAYS_GATED:
        return ALWAYS_GATED[tool_name]
    if tool_name == "run_with_secrets":
        return secrets_reason(tool_input)
    if tool_name != "bash":
        return None  # editor and memory are confined to the bot's own directories
    if tool_input.get("restart"):
        return None
    if autonomy == "autonomous":
        return None

    command = str(tool_input.get("command", ""))
    if any(ch in command for ch in SHELL_META):
        return "Shell command uses operators, redirection, or substitution."
    try:
        argv = shlex.split(command)
    except ValueError:
        return "Shell command could not be parsed."
    if not argv:
        return None
    exe = argv[0].rsplit("/", 1)[-1]
    if exe in READ_ONLY_BINS:
        return None
    if exe == "git" and len(argv) > 1 and argv[1] in GIT_READ_ONLY:
        return None
    return f"'{exe}' is not on the read-only allowlist."
