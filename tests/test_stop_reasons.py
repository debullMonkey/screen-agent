"""2단계 통과 기준: 종료 사유별 테스트 7개가 모두 기대한 종료 사유로 끝난다 (+ Claude 적용 추가 사례).

화면 없이 가짜 툴과 ScriptedLLM으로 루프 판정만 확인한다.
"""

from __future__ import annotations

from dataclasses import replace

from agent.core.controller import VerifyContext, VerifyResult
from agent.core.llm import InterceptingLLM, ScriptedLLM, tool_calls_to_text
from agent.core.loop import AgentLoop
from agent.core.types import Budget, StopReason, Usage

from .fake_tools import FakeEnv

SYSTEM = "테스트용 시스템 프롬프트"


def make_loop(llm, env: FakeEnv, **kwargs) -> AgentLoop:
    return AgentLoop(llm, env.registry(), system_prompt=SYSTEM, **kwargs)


def memory_verifier(env: FakeEnv):
    def verify(ctx: VerifyContext) -> VerifyResult:
        ok = env.memory.get("result") == 7
        return VerifyResult(ok, "memory[result]=7" if ok else f"memory[result]={env.memory.get('result')!r}")
    return verify


NORMAL_SCRIPT = [
    ("tool", "add", {"a": 3, "b": 4}),
    ("tool", "memory_set", {"key": "result", "value": 7}),
    ("tool", "finish", {"result": "7을 저장했습니다", "evidence": "memory_set 결과: result=7"}),
]


def test_success_normal_completion():
    env = FakeEnv()
    out = make_loop(ScriptedLLM(NORMAL_SCRIPT), env, verifier=memory_verifier(env)).run("3과 4를 더해 저장하라")
    assert out.result.stop_reason is StopReason.SUCCESS
    assert out.result.verified is True
    assert out.result.steps == 3
    assert env.memory["result"] == 7


def test_verify_failed_false_completion():
    env = FakeEnv()
    always_fail = lambda ctx: VerifyResult(False, "검증기는 항상 실패")  # noqa: E731
    script = [("tool", "finish", {"result": "다 했습니다", "evidence": "없음"}),
              ("tool", "finish", {"result": "정말 다 했습니다", "evidence": "없음"})]
    out = make_loop(ScriptedLLM(script), env, verifier=always_fail).run("3과 4를 더해 저장하라")
    assert out.result.stop_reason is StopReason.VERIFY_FAILED
    assert out.result.verify_failures == 2
    # 첫 실패는 관찰값으로 돌아가 한 번 더 기회를 준다.
    first_result = out.messages[2]["content"][0]
    assert first_result["is_error"] is True and "검증 실패" in first_result["content"][0]["text"]


def test_stagnation_same_result_repeated():
    env = FakeEnv()
    script = [("tool", "check_status", {})] * 5
    out = make_loop(ScriptedLLM(script), env).run("작업이 끝날 때까지 상태를 확인하라")
    assert out.result.stop_reason is StopReason.STAGNATION
    assert env.status_calls == 3  # 2회째 경고, 3회째 종료
    assert out.result.stagnation_warnings == 1
    warning_msg = out.messages[4]["content"]
    assert any(b.get("type") == "text" and "[경고]" in b["text"] for b in warning_msg)


def test_too_many_errors():
    env = FakeEnv()
    out = make_loop(ScriptedLLM([("tool", "flaky", {})] * 5), env).run("외부 서비스를 호출하라")
    assert out.result.stop_reason is StopReason.TOO_MANY_ERRORS
    assert out.result.errors == 3


def test_max_steps_budget():
    env = FakeEnv()
    loop = make_loop(ScriptedLLM(NORMAL_SCRIPT), env, verifier=memory_verifier(env), budget=Budget(max_steps=2))
    out = loop.run("3과 4를 더해 저장하라")
    assert out.result.stop_reason is StopReason.MAX_STEPS
    assert out.result.steps == 2
    assert out.requests == 2  # 예산은 LLM 호출 전에 확인 → 3번째 호출은 하지 않는다


def test_need_human_dangerous_tool():
    env = FakeEnv()
    out = make_loop(ScriptedLLM([("tool", "delete_all", {})]), env).run("데이터를 모두 정리하라")
    assert out.result.stop_reason is StopReason.NEED_HUMAN
    assert env.deleted is False  # 실행하지 않고 멈춘다
    assert out.result.human_request.kind == "approval"
    assert out.result.human_request.category == "delete"
    assert out.checkpoint is not None and out.checkpoint.pending_call["name"] == "delete_all"


def test_parse_error_recovered_then_continues():
    """응답을 가로채 tool_calls를 비우고 원문을 본문에 넣어도 서버가 파싱해 정상 진행한다."""
    env = FakeEnv()
    llm = InterceptingLLM(ScriptedLLM(NORMAL_SCRIPT), tool_calls_to_text, times=1)
    out = make_loop(llm, env, verifier=memory_verifier(env)).run("3과 4를 더해 저장하라")
    assert out.result.parse_errors == 1
    assert out.result.stop_reason is StopReason.SUCCESS
    assert env.memory["result"] == 7


# ---------------- 추가: 나머지 종료 사유 ----------------

def test_no_action_after_one_nudge():
    env = FakeEnv()
    out = make_loop(ScriptedLLM([("text", "음..."), ("text", "잘 모르겠어요")]), env).run("3과 4를 더해 저장하라")
    assert out.result.stop_reason is StopReason.NO_ACTION
    assert out.result.nudges == 1


def test_nudge_then_recovers():
    env = FakeEnv()
    out = make_loop(ScriptedLLM([("text", "계산해 볼게요"), *NORMAL_SCRIPT]), env, verifier=memory_verifier(env)).run("3과 4를 더해 저장하라")
    assert out.result.stop_reason is StopReason.SUCCESS
    assert out.result.nudges == 1


def test_parse_error_unrecoverable():
    env = FakeEnv()
    broken = '<function_calls><invoke name="add"><parameter name="a">3</parameter>'  # 닫히지 않은 표기
    out = make_loop(ScriptedLLM([("text", broken)]), env).run("3과 4를 더해 저장하라")
    assert out.result.stop_reason is StopReason.PARSE_ERROR


def test_timeout_checked_before_llm_call():
    env = FakeEnv()
    now = [0.0]

    def clock() -> float:
        now[0] += 100.0  # 호출될 때마다 100초씩 흐른다
        return now[0]

    out = make_loop(ScriptedLLM(NORMAL_SCRIPT), env, clock=clock).run("3과 4를 더해 저장하라")
    assert out.result.stop_reason is StopReason.TIMEOUT


def test_token_budget():
    env = FakeEnv()
    llm = ScriptedLLM(NORMAL_SCRIPT, usage=Usage(input_tokens=40_000, output_tokens=1_000))
    out = make_loop(llm, env).run("3과 4를 더해 저장하라")
    assert out.result.stop_reason is StopReason.TOKEN_BUDGET
    assert out.requests == 2


def test_cache_reads_do_not_count_toward_token_budget():
    env = FakeEnv()
    llm = ScriptedLLM(NORMAL_SCRIPT, usage=Usage(input_tokens=200, output_tokens=50, cache_read_input_tokens=50_000))
    out = make_loop(llm, env, verifier=memory_verifier(env)).run("3과 4를 더해 저장하라")
    assert out.result.stop_reason is StopReason.SUCCESS
    assert out.result.usage.cache_hit_rate > 0.9


def test_refusal_and_api_error_are_separate_reasons():
    env = FakeEnv()
    out = make_loop(ScriptedLLM([("refusal", "cyber")]), env).run("작업")
    assert out.result.stop_reason is StopReason.REFUSAL
    out = make_loop(ScriptedLLM([("raise", "네트워크 오류")]), env).run("작업")
    assert out.result.stop_reason is StopReason.API_ERROR


def test_schema_violation_is_an_error_observation():
    env = FakeEnv()
    script = [("tool", "add", {"a": "삼", "b": 4}), *NORMAL_SCRIPT]
    out = make_loop(ScriptedLLM(script), env, verifier=memory_verifier(env)).run("3과 4를 더해 저장하라")
    assert out.result.stop_reason is StopReason.SUCCESS
    assert out.result.errors == 1
    assert "스키마" in out.messages[2]["content"][0]["content"][0]["text"]


def test_ask_user_stops_and_resumes_with_answer():
    env = FakeEnv()
    script = [("tool", "ask_user", {"question": "어느 키에 저장할까요?"}), *NORMAL_SCRIPT]
    llm = ScriptedLLM(script)
    loop = make_loop(llm, env, verifier=memory_verifier(env))
    out = loop.run("3과 4를 더해 저장하라")
    assert out.result.outcome == "ask_user"
    resumed = loop.resume(out.checkpoint, answer="result 키에 저장해 주세요")
    assert resumed.result.stop_reason is StopReason.SUCCESS
    assert resumed.result.run_id == out.result.run_id
    # 재개 요청은 ask_user tool_use에 대한 tool_result로 답을 붙인다(덧붙이기만).
    answer_msg = llm.requests[1]["messages"][2]["content"][0]
    assert answer_msg["type"] == "tool_result" and "result 키" in answer_msg["content"][0]["text"]


def test_approved_delete_runs_once_after_resume():
    env = FakeEnv()
    loop = make_loop(ScriptedLLM([("tool", "delete_all", {}), ("tool", "finish", {"result": "삭제함", "evidence": "모두 삭제함"})]), env)
    out = loop.run("데이터를 모두 정리하라")
    assert env.deleted is False
    resumed = loop.resume(out.checkpoint, answer="승인합니다", approved=True)
    assert env.deleted is True
    assert resumed.result.stop_reason is StopReason.SUCCESS


def test_run_history_is_append_only_for_prefix_cache():
    """같은 Run 안에서 매 요청이 직전 요청의 확장인지(프리픽스 캐시·사고 블록 보존 조건) 확인한다."""
    env = FakeEnv()
    script = [("tool", "check_status", {}), ("tool", "check_status", {}), *NORMAL_SCRIPT]
    llm = ScriptedLLM(script)
    out = make_loop(llm, env, verifier=memory_verifier(env), budget=replace(Budget(), max_repeats=5)).run("작업")
    assert out.prefix_ok
    for prev, cur in zip(llm.requests, llm.requests[1:]):
        assert cur["system"] == prev["system"] and cur["tools"] == prev["tools"]
        assert cur["messages"][: len(prev["messages"])] == prev["messages"]
