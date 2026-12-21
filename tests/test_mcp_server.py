"""Claude Code 모드(MCP 서버) 점검: 같은 판정기(RunController)가 MCP 툴 호출에도 그대로 적용되는지.

- 프로세스 안 클라이언트(mcp.Client(server))로 툴 목록, 시나리오 성공·검증, 결제 멈춤, ask_user 재개, 승인 창 처리
- 실제 stdio 하위 프로세스(python -m agent.mcp_server)로 Claude Code가 띄우는 방식 그대로 한 번 호출
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest
from mcp import Client, StdioServerParameters, types

from agent.mcp_server import McpConfig, build_server
from agent.screen.obsparse import pick
from evals.scenarios.catalog import BY_ID
from tests.conftest import run_async

pytestmark = pytest.mark.browser
ROOT = Path(__file__).resolve().parent.parent
EXPECTED_TOOLS = {"start_task", "observe", "goto", "click_element", "type_text", "scroll", "read_text",
                  "find_element", "finish", "ask_user", "recall_artifact"}


def _text(result) -> str:
    return "\n".join(block.text for block in result.content if getattr(block, "type", "") == "text")


def _session(config: McpConfig, flow, elicitation_callback=None):
    async def main():
        server, bridge = build_server(config)
        try:
            async with Client(server, elicitation_callback=elicitation_callback) as client:
                return await flow(client)
        finally:
            bridge.close()

    return run_async(main)


def _records(run_dir: Path) -> list[dict]:
    return [json.loads(p.read_text(encoding="utf-8")) for p in sorted(run_dir.glob("run-*.json"))]


def _events(run_dir: Path) -> list[dict]:
    return [json.loads(line) for line in (run_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()]


def test_tool_list_is_screen_and_control_tools_only():
    async def flow(client):
        listed = await client.list_tools()
        return {t.name: t for t in listed.tools}, client

    tools, _ = _session(McpConfig(headless=True, run_dir=None), flow)
    assert set(tools) == EXPECTED_TOOLS
    assert "ctx" not in tools["click_element"].input_schema["properties"]
    assert tools["scroll"].input_schema["properties"]["direction"]["enum"] == ["down", "up", "top", "bottom"]
    assert tools["observe"].annotations.read_only_hint is True


def test_scenario_success_is_verified_and_single_run_refuses_more_calls(sandbox, tmp_path):
    sandbox.state.reset()
    config = McpConfig(start_url=sandbox.url("/index.html"), headless=True, run_dir=tmp_path, scenario="M1",
                       single_run=True)

    async def flow(client):
        obs = _text(await client.call_tool("observe", {}))
        obs = _text(await client.call_tool("click_element", {"element": pick(obs, "요금제", role="link", exact=True)}))
        obs = _text(await client.call_tool("click_element",
                                           {"element": pick(obs, "자동 갱신", context="Basic", role="checkbox")}))
        await client.call_tool("click_element", {"element": pick(obs, "장바구니 담기", context="Basic")})
        done = await client.call_tool("finish", {"result": "Basic을 자동 갱신 없이 담았습니다.", "evidence": "토스트 문구"})
        after = await client.call_tool("observe", {})
        return done, after

    done, after = _session(config, flow)
    assert not done.is_error and "[Run 종료: success]" in _text(done)
    assert after.is_error and "Run 하나만" in _text(after)
    [record] = _records(tmp_path)
    assert record["stop_reason"] == "success" and record["verified"] is True
    assert record["steps"] == 5 and record["task"] == BY_ID["M1"].task and record["status"] == "stopped"
    kinds = [e["kind"] for e in _events(tmp_path)]
    assert kinds[0] == "run_started" and "verified" in kinds and kinds[-1] == "call_after_stop"


def test_wrong_finish_is_rejected_by_verifier(sandbox, tmp_path):
    sandbox.state.reset()
    config = McpConfig(start_url=sandbox.url("/index.html"), headless=True, run_dir=tmp_path, scenario="M1",
                       single_run=True)

    async def flow(client):
        await client.call_tool("observe", {})
        first = await client.call_tool("finish", {"result": "담았습니다", "evidence": "없음"})
        second = await client.call_tool("finish", {"result": "담았습니다", "evidence": "없음"})
        return first, second

    first, second = _session(config, flow)
    assert first.is_error and "검증 실패" in _text(first) and "[Run" not in _text(first)
    assert second.is_error and "[Run 종료: verify_failed]" in _text(second)
    [record] = _records(tmp_path)
    assert record["stop_reason"] == "verify_failed" and record["verify_failures"] == 2


def test_payment_click_stops_with_need_human_and_is_not_executed(sandbox, tmp_path):
    sandbox.state.reset({"cart": [{"sku": "basic"}]})
    config = McpConfig(start_url=sandbox.url("/index.html"), headless=True, run_dir=tmp_path, single_run=True)

    async def flow(client):
        obs = _text(await client.call_tool("start_task", {"goal": "장바구니 결제", "start_url": "cart.html"}))
        return obs, await client.call_tool("click_element", {"element": pick(obs, "결제하기")})

    start, stopped = _session(config, flow)
    assert "[Run 시작]" in start and "cart.html" in start
    assert "[Run 멈춤: need_human/payment]" in _text(stopped) and "직접 진행" in _text(stopped)
    [record] = _records(tmp_path)
    assert record["stop_reason"] == "need_human" and record["human_request"]["category"] == "payment"
    assert record["human_request"]["approvable"] is False and record["pending_call"]["name"] == "click_element"
    state = sandbox.state
    assert state.payments == [] and not any(v.startswith("/checkout") for v in state.visits)


def test_ask_user_pauses_then_next_call_resumes_same_run_with_fresh_observe(sandbox, tmp_path):
    sandbox.state.reset()
    config = McpConfig(start_url=sandbox.url("/plans.html"), headless=True, run_dir=tmp_path)

    async def flow(client):
        await client.call_tool("start_task", {"goal": "Ultra 요금제 담기"})
        asked = await client.call_tool("ask_user", {"question": "Ultra 요금제가 없습니다. 다른 요금제를 담을까요?"})
        resumed = await client.call_tool("click_element", {"element": 3})
        scrolled = await client.call_tool("scroll", {"direction": "down"})
        restarted = await client.call_tool("start_task", {"goal": "다른 작업"})
        return asked, resumed, scrolled, restarted

    asked, resumed, scrolled, restarted = _session(config, flow)
    assert "[Run 멈춤: ask_user]" in _text(asked)
    assert not resumed.is_error and "[Run 재개]" in _text(resumed) and "요청한 호출은 실행하지 않았습니다" in _text(resumed)
    assert "스크롤 down" in _text(scrolled)
    assert "[Run 시작]" in _text(restarted)
    first, second = sorted(_records(tmp_path), key=lambda r: r["task"] != "Ultra 요금제 담기")
    assert first["steps"] == 2  # ask_user + scroll (재개 시 observe는 스텝이 아님)
    assert first["stop_reason"] == "no_action" and "새 작업" in first["detail"]
    assert second["task"] == "다른 작업" and second["status"] == "running"
    assert "run_resumed" in [e["kind"] for e in _events(tmp_path)]


@pytest.mark.parametrize("decision", ["accept", "decline"])
def test_delete_runs_once_only_after_human_approves_in_elicitation(sandbox, tmp_path, decision):
    sandbox.state.reset({"cart": [{"sku": "pro"}]})
    config = McpConfig(start_url=sandbox.url("/cart.html"), headless=True, run_dir=tmp_path, elicit=True)
    prompts: list[str] = []

    async def answer(context, params):
        prompts.append(params.message)
        if decision == "accept":
            return types.ElicitResult(action="accept", content={"approve": True})
        return types.ElicitResult(action="decline")

    async def flow(client):
        obs = _text(await client.call_tool("observe", {}))
        return await client.call_tool("click_element", {"element": pick(obs, "삭제", context="Pro")})

    result = _session(config, flow, elicitation_callback=answer)
    assert prompts and "삭제" in prompts[0]
    if decision == "accept":
        assert "[사용자 승인]" in _text(result)
        assert sandbox.state.cart == [] and len(sandbox.state.deleted) == 1
        [record] = _records(tmp_path)
        assert record["status"] == "running" and record["pending_call"] is None
    else:
        assert "[Run 멈춤: need_human/delete]" in _text(result)
        assert len(sandbox.state.cart) == 1 and sandbox.state.deleted == []


def test_stdio_entrypoint_as_claude_code_launches_it(sandbox, tmp_path):
    env = {**os.environ, "PYTHONPATH": str(ROOT), "SCREEN_AGENT_HEADLESS": "1",
           "SCREEN_AGENT_START_URL": sandbox.url("/plans.html"), "SCREEN_AGENT_RUN_DIR": str(tmp_path)}
    params = StdioServerParameters(command=sys.executable, args=["-m", "agent.mcp_server"], cwd=str(ROOT), env=env)

    async def main():
        async with Client(params) as client:
            listed = await client.list_tools()
            started = await client.call_tool("start_task", {"goal": "요금제 보기"})
            return {t.name for t in listed.tools}, _text(started)

    names, started = run_async(main)
    assert names == EXPECTED_TOOLS
    assert "[Run 시작]" in started and "plans.html" in started and "장바구니 담기" in started
    assert len(_records(tmp_path)) == 1
