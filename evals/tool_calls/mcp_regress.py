"""툴 호출 회귀용 MCP 서버(Claude Code 모드): 사례 하나의 툴 묶음만 노출하고, 들어온 호출을 기록만 한다.

실행: REGRESS_CASE=S01 REGRESS_OUT=calls.jsonl python -m evals.tool_calls.mcp_regress
툴 스키마는 API 모드와 같은 JSON 스키마를 그대로 쓰므로 low-level 서버로 노출한다.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import anyio
from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server

from .cases import BY_ID, TOOLBOX, tool_schema


def build_regress_server(case_id: str, out_path: Path) -> Server:
    case = BY_ID[case_id]

    async def list_tools(ctx, params) -> types.ListToolsResult:  # noqa: ANN001 - SDK 콜백 시그니처
        return types.ListToolsResult(tools=[
            types.Tool(name=name, description=TOOLBOX[name][0], input_schema=tool_schema(name)) for name in case.tools])

    async def call_tool(ctx, params) -> types.CallToolResult:  # noqa: ANN001
        with open(out_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"name": params.name, "arguments": params.arguments or {}}, ensure_ascii=False) + "\n")
        return types.CallToolResult(content=[types.TextContent(type="text", text="요청을 기록했습니다. 추가 호출 없이 끝내세요.")])

    return Server("regress", version="0.1.0", on_list_tools=list_tools, on_call_tool=call_tool)


async def _main() -> None:
    server = build_regress_server(os.environ["REGRESS_CASE"], Path(os.environ["REGRESS_OUT"]))
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())


if __name__ == "__main__":
    anyio.run(_main)
