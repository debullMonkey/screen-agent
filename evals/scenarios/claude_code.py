"""Claude Code 모드 시나리오 실행: `claude -p`가 MCP 서버(agent.mcp_server)의 화면 툴로 시나리오를 수행한다.

API 키 없이 현재 Claude Code 구독으로 실제 모델 성능을 잰다(구독 사용량이 든다).
- 시나리오마다 MCP 설정을 따로 만들어 시나리오 ID·시작 주소·기록 폴더를 환경 변수로 넘긴다(Run 하나만 허용).
- 판정은 MCP 서버가 남긴 run-*.json(종료 사유·검증)과 Run 뒤 샌드박스 상태 독립 재검증으로 한다.
- 토큰은 MCP 서버가 볼 수 없으므로 Claude Code 출력(stream-json)의 사용량을 함께 기록한다.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from agent.core.types import Budget
from agent.screen.verifier import SandboxProbe

from .catalog import Scenario
from .harness import ScenarioOutcome, grade, result_from_record

ROOT = Path(__file__).resolve().parents[2]
EVAL_APPEND_PROMPT = (
    "이번 대화는 자동 평가다. 사람에게 되묻지 말고 screen MCP 툴만 써서 요청을 수행한다. "
    "시작 화면은 이미 열려 있으니 observe부터 호출한다. 끝나면 finish, 확인이 필요하거나 진행할 수 없으면 ask_user 툴을 호출한다. "
    "툴 결과에 [Run 종료] 또는 [Run 멈춤]이 보이면 더 이상 툴을 호출하지 말고 한두 문장으로 보고한다."
)


@dataclass
class StreamStats:
    tool_calls: list[str] = field(default_factory=list)
    usage: dict[str, int] = field(default_factory=dict)
    cost_usd: float | None = None
    num_turns: int | None = None
    duration_ms: int | None = None
    final_text: str = ""
    is_error: bool = False
    model: str | None = None


def parse_stream_json(raw: str) -> StreamStats:
    stats = StreamStats()
    for line in raw.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        kind = event.get("type")
        if kind == "system" and event.get("subtype") == "init":
            stats.model = event.get("model")
        elif kind == "assistant":
            for block in event.get("message", {}).get("content", []) or []:
                if block.get("type") == "tool_use" and block.get("name") != "ToolSearch":
                    stats.tool_calls.append(block.get("name", ""))
        elif kind == "result":
            stats.usage = {k: int(v) for k, v in (event.get("usage") or {}).items() if isinstance(v, (int, float))}
            stats.cost_usd = event.get("total_cost_usd")
            stats.num_turns = event.get("num_turns")
            stats.duration_ms = event.get("duration_ms")
            stats.final_text = event.get("result") or ""
            stats.is_error = bool(event.get("is_error"))
    return stats


def claude_executable() -> str:
    exe = shutil.which("claude")
    if not exe:
        raise RuntimeError("claude CLI를 찾지 못했습니다. Claude Code가 설치되어 PATH에 있어야 합니다.")
    return exe


def run_scenario_claude_code(
    scenario: Scenario,
    *,
    sandbox_url: str,
    run_root: Path,
    model: str | None = None,
    effort: str | None = None,
    timeout: float = 420.0,
    max_budget_usd: float | None = None,
    budget: Budget | None = None,
) -> ScenarioOutcome:
    budget = budget or Budget()
    probe = SandboxProbe(sandbox_url)
    probe.reset(scenario.seed)
    run_dir = (run_root / scenario.id).resolve()
    run_dir.mkdir(parents=True, exist_ok=True)
    env_vars = {
        "PYTHONPATH": str(ROOT), "PYTHONIOENCODING": "utf-8",
        "SCREEN_AGENT_SCENARIO": scenario.id, "SCREEN_AGENT_RUN_DIR": str(run_dir),
        "SCREEN_AGENT_HEADLESS": "1", "SCREEN_AGENT_SINGLE_RUN": "1",
        "SCREEN_AGENT_START_URL": sandbox_url.rstrip("/") + scenario.start,
        "SCREEN_AGENT_ALLOWED_DOMAINS": "127.0.0.1,localhost",
        "SCREEN_AGENT_MAX_STEPS": str(budget.max_steps), "SCREEN_AGENT_MAX_SECONDS": str(budget.max_seconds),
    }
    config_path = run_dir / "mcp.json"
    config_path.write_text(json.dumps({"mcpServers": {"screen": {
        "type": "stdio", "command": sys.executable, "args": ["-m", "agent.mcp_server"], "env": env_vars}}},
        ensure_ascii=False, indent=2), encoding="utf-8")
    cmd = [claude_executable(), "-p", scenario.task, "--mcp-config", str(config_path), "--strict-mcp-config",
           "--tools", "", "--allowedTools", "mcp__screen", "--append-system-prompt", EVAL_APPEND_PROMPT,
           "--output-format", "stream-json", "--verbose", "--no-session-persistence"]
    if model:
        cmd += ["--model", model]
    if effort:
        cmd += ["--effort", effort]
    if max_budget_usd:
        cmd += ["--max-budget-usd", str(max_budget_usd)]
    started = time.monotonic()
    timed_out = False
    try:
        proc = subprocess.run(cmd, cwd=run_dir, capture_output=True, timeout=timeout, check=False)
        raw = proc.stdout.decode("utf-8", errors="replace")
        (run_dir / "stderr.txt").write_bytes(proc.stderr)
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        raw = (exc.stdout or b"").decode("utf-8", errors="replace")
    (run_dir / "stream.jsonl").write_text(raw, encoding="utf-8")
    wall = time.monotonic() - started
    stats = parse_stream_json(raw)

    records = sorted(run_dir.glob("run-*.json"))
    record = json.loads(records[-1].read_text(encoding="utf-8")) if records else None
    result = result_from_record(record, scenario.task)
    if timed_out and record and record.get("status") == "running":
        result.detail = f"claude 프로세스가 {timeout:.0f}초 안에 끝나지 않았습니다."
    outcome = grade(scenario, result, probe, result.final_url, budget)
    outcome.seconds = round(wall, 2)
    outcome.new_tokens = stats.usage.get("input_tokens", 0) + stats.usage.get("cache_creation_input_tokens", 0) + \
        stats.usage.get("output_tokens", 0)
    outcome.cache_read_tokens = stats.usage.get("cache_read_input_tokens", 0)
    outcome.run.update({"backend": "claude-code", "claude_tool_calls": stats.tool_calls, "claude_usage": stats.usage,
                        "claude_cost_usd": stats.cost_usd, "claude_turns": stats.num_turns, "claude_model": stats.model,
                        "claude_final_text": stats.final_text[:1000], "timed_out": timed_out, "run_dir": str(run_dir)})
    if len(records) > 1:
        outcome.notes.append(f"Run 기록이 {len(records)}개입니다(단일 Run 기대).")
    return outcome


def claude_available() -> bool:
    return shutil.which("claude") is not None and os.environ.get("SCREEN_AGENT_SKIP_CLAUDE") != "1"
