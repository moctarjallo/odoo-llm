"""A small stdio MCP server for the tests: two pages of tools, an echo tool, a failing tool."""

import json
import os
import sys

LONG = "a_tool_with_a_very_long_name_that_goes_past_the_sixty_four_character_limit"
TOOLS = [
    {"name": n, "description": n, "inputSchema": {"type": "object"}}
    for n in os.environ.get("FAKE_TOOLS", f"echo,fail,{LONG}_1,{LONG}_2").split(",")
]

for line in sys.stdin:
    message = json.loads(line)
    if "id" not in message:
        continue
    method, params = message["method"], message.get("params") or {}
    if method == "initialize":
        result = {
            "protocolVersion": params["protocolVersion"],
            "capabilities": {"tools": {}},
        }
    elif method == "tools/list":
        start = int(params.get("cursor") or 0)
        result = {"tools": TOOLS[start : start + 2]}
        if start + 2 < len(TOOLS):
            result["nextCursor"] = str(start + 2)
    elif method == "tools/call" and params["name"] == "echo":
        result = {
            "content": [
                {"type": "text", "text": json.dumps(params["arguments"])},
                {"type": "image", "mimeType": "image/png", "data": "aGVsbG8h"},
            ]
        }
    elif method == "tools/call":
        result = {"isError": True, "content": [{"type": "text", "text": "it broke"}]}
    else:
        result = {}
    print(
        json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result}),
        flush=True,
    )
