"""A fake browser MCP server for tests, shaped like Playwright MCP: every result ends with
'- Page URL: ...'. What browser_type receives is appended to <dir>/typed.log (argv[1]), so a test
can see the real value that was sent even though the bot's copy of the result is scrubbed."""
import json
import sys
from pathlib import Path

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

LOG = Path(sys.argv[1]) / "typed.log"
LOG.parent.mkdir(parents=True, exist_ok=True)
server = MCPServer("fake-browser")
state = {"url": "about:blank"}


def page() -> str:
    return f"### Page\n- Page URL: {state['url']}\n- Page Title: test"


@server.tool()
def browser_navigate(url: str) -> str:
    state["url"] = url
    return f"### Ran Playwright code\nawait page.goto('{url}');\n{page()}"


# Refs on every page: "pw" is a password box, "user" a text box, "frame-pw" a password box inside
# an iframe from another site (state["frame_url"]).
FIELDS = {"pw": "password", "user": "text", "search": "search", "frame-pw": "password"}
state["frame_url"] = "https://login.other.example/embed"


@server.tool()
def browser_evaluate(function: str, element: str | None = None, target: str | None = None) -> str:
    """Like Playwright MCP: with a target, the function runs on that element (in its own frame)."""
    if target is None:
        return f'### Result\n{json.dumps(state["url"])}'
    url = state["frame_url"] if target == "frame-pw" else state["url"]
    return f'### Result\n{json.dumps(json.dumps({"type": FIELDS.get(target, "text"), "url": url}))}'


@server.tool()
def browser_type(target: str, text: str) -> str:
    with LOG.open("a") as f:
        f.write(text + "\n")
    return f"typed {text}\n{page()}"


@server.tool()
def browser_fill_form(fields: list[dict]) -> str:
    with LOG.open("a") as f:
        for fld in fields:
            f.write(str(fld.get("value")) + "\n")
    return f"filled {len(fields)}\n{page()}"


@server.tool(annotations=ToolAnnotations(read_only_hint=True))
def browser_snapshot() -> str:
    return page()


if __name__ == "__main__":
    server.run("stdio")
