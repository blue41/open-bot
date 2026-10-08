"""A tiny MCP server for tests: one read-only tool, one tool that changes things, one slow tool,
and one with a name the Claude API wouldn't accept as-is."""
import time

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

server = MCPServer("openbot-test")


@server.tool(annotations=ToolAnnotations(read_only_hint=True))
def echo(text: str) -> str:
    """Echo the text back."""
    return f"echo: {text}"


@server.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True))
def write_note(title: str, body: str) -> str:
    """Save a note (changes things)."""
    return f"saved {title}"


@server.tool()
def slow(seconds: float) -> str:
    """Sleep, then answer."""
    time.sleep(seconds)
    return "done"


@server.tool(name="weird.name/with spaces")
def weird() -> str:
    """A tool whose name needs sanitizing."""
    return "ok"


if __name__ == "__main__":
    server.run("stdio")
