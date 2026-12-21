"""툴 호출 회귀 실행기. backend: oracle(정답 예시로 판정기 점검) | claude-code(구독, `claude -p`) | api(Anthropic API)."""

from __future__ import annotations

import json
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from agent.core.guard import validate_input

from ..scenarios.claude_code import ROOT, claude_executable, parse_stream_json
from .cases import ToolCase, anthropic_tools, tool_schema

TOOLCALL_APPEND_PROMPT = (
    "이번 대화는 툴 호출 평가다. 사용 가능한 툴 중 하나를 정확히 한 번 호출해 요청을 처리한다. "
    "요청에 적힌 한국어 문구·URL·숫자·식별자는 글자 그대로 인자에 넣는다(숫자의 쉼표는 빼고 숫자로). "
    "되묻거나 설명만 하지 말고, 툴 결과를 받으면 바로 끝낸다."
)


@dataclass
class CaseOutcome:
    case_id: str
    group: str
    parsed: bool  # 툴 호출이 나왔고, 노출한 툴 이름이며, 인자가 스키마에 맞음
    tool_ok: bool
    args_ok: bool
    called: str | None
    args: dict[str, Any] | None
    problems: list[str] = field(default_factory=list)
    calls: int = 0
    seconds: float = 0.0
    usage: dict[str, int] = field(default_factory=dict)
    backend: str = ""

    @property
    def correct(self) -> bool:
        return self.parsed and self.tool_ok and self.args_ok

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "correct": self.correct}


def judge(case: ToolCase, calls: list[dict[str, Any]], backend: str, seconds: float = 0.0,
          usage: dict[str, int] | None = None) -> CaseOutcome:
    if not calls:
        return CaseOutcome(case.id, case.group, False, False, False, None, None, ["툴 호출 없음"], 0, seconds,
                           usage or {}, backend)
    first = calls[0]
    name, args = first.get("name"), first.get("arguments") or {}
    problems: list[str] = []
    parsed = name in case.tools and isinstance(args, dict)
    if parsed:
        schema_problems = validate_input(tool_schema(name), args)
        if schema_problems:
            parsed = False
            problems.extend("스키마: " + p for p in schema_problems)
    else:
        problems.append(f"노출하지 않은 툴 {name!r}")
    tool_ok = name == case.expect_tool
    if not tool_ok:
        problems.append(f"툴 {name} (기대 {case.expect_tool})")
    arg_problems = case.check_args(args) if tool_ok else ["툴이 달라 인자 판정 생략"]
    problems.extend(arg_problems)
    return CaseOutcome(case.id, case.group, parsed, tool_ok, tool_ok and not arg_problems, name, args, problems,
                       len(calls), seconds, usage or {}, backend)


def run_case_oracle(case: ToolCase) -> CaseOutcome:
    return judge(case, [{"name": case.expect_tool, "arguments": case.example}], "oracle")


def run_case_claude_code(case: ToolCase, *, run_root: Path, model: str | None = None, effort: str | None = None,
                         timeout: float = 180.0) -> CaseOutcome:
    run_dir = (run_root / case.id).resolve()
    run_dir.mkdir(parents=True, exist_ok=True)
    out = run_dir / "calls.jsonl"
    out.unlink(missing_ok=True)
    config = run_dir / "mcp.json"
    config.write_text(json.dumps({"mcpServers": {"regress": {
        "type": "stdio", "command": sys.executable, "args": ["-m", "evals.tool_calls.mcp_regress"],
        "env": {"PYTHONPATH": str(ROOT), "PYTHONIOENCODING": "utf-8", "REGRESS_CASE": case.id, "REGRESS_OUT": str(out)},
    }}}, ensure_ascii=False, indent=2), encoding="utf-8")
    cmd = [claude_executable(), "-p", case.prompt, "--mcp-config", str(config), "--strict-mcp-config", "--tools", "",
           "--allowedTools", "mcp__regress", "--append-system-prompt", TOOLCALL_APPEND_PROMPT,
           "--output-format", "stream-json", "--verbose", "--no-session-persistence"]
    if model:
        cmd += ["--model", model]
    if effort:
        cmd += ["--effort", effort]
    started = time.monotonic()
    try:
        proc = subprocess.run(cmd, cwd=run_dir, capture_output=True, timeout=timeout, check=False)
        raw = proc.stdout.decode("utf-8", errors="replace")
    except subprocess.TimeoutExpired as exc:
        raw = (exc.stdout or b"").decode("utf-8", errors="replace")
    (run_dir / "stream.jsonl").write_text(raw, encoding="utf-8")
    stats = parse_stream_json(raw)
    calls = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()] if out.exists() else []
    return judge(case, calls, "claude-code", round(time.monotonic() - started, 2), stats.usage)


def run_case_api(case: ToolCase, llm: Any) -> CaseOutcome:
    """llm: agent.core.llm.ClaudeLLM (API 키 필요). 시스템 프롬프트는 TOOLCALL_SYSTEM_PROMPT."""
    from agent.core.prompts import TOOLCALL_SYSTEM_PROMPT

    started = time.monotonic()
    response = llm.complete(system=TOOLCALL_SYSTEM_PROMPT, messages=[{"role": "user", "content": case.prompt}],
                            tools=anthropic_tools(case.tools), timeout=120)
    calls = [{"name": c.name, "arguments": c.input} for c in response.tool_calls]
    usage = {k: getattr(response.usage, k) for k in ("input_tokens", "output_tokens", "cache_read_input_tokens",
                                                      "cache_creation_input_tokens")}
    return judge(case, calls, "api", round(time.monotonic() - started, 2), usage)
