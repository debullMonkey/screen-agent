"""ClaudeLLM 요청 형식 점검(오프라인): 가짜 HTTP 전송으로 SDK가 매개변수를 받아들이고 그대로 보내는지 확인한다.

실제 API 응답 품질은 검증하지 않는다(API 키 없음). 여기서는 SDK 2.23 호출 형식만 확인한다.
"""

from __future__ import annotations

import json

import anthropic
import httpx2

from agent.core.llm import ClaudeLLM
from agent.core.tools import FINISH

RESPONSE = {
    "id": "msg_test", "type": "message", "role": "assistant", "model": "claude-opus-5-5",
    "content": [{"type": "thinking", "thinking": "", "signature": "sig"},
                {"type": "tool_use", "id": "toolu_1", "name": "finish", "input": {"result": "ok", "evidence": "e"}}],
    "stop_reason": "tool_use", "stop_sequence": None,
    "usage": {"input_tokens": 12, "output_tokens": 7, "cache_read_input_tokens": 900, "cache_creation_input_tokens": 30},
}


def _client(captured: list[httpx2.Request]) -> anthropic.Anthropic:
    def handler(request: httpx2.Request) -> httpx2.Response:
        captured.append(request)
        return httpx2.Response(200, json=RESPONSE, headers={"request-id": "req_test"})

    return anthropic.Anthropic(api_key="test-key", max_retries=0,
                               http_client=anthropic.DefaultHttpxClient(transport=httpx2.MockTransport(handler)))


def test_request_carries_plan_parameters_and_response_is_normalized():
    captured: list[httpx2.Request] = []
    llm = ClaudeLLM(model="claude-opus-5-5", effort="medium", client=_client(captured), context_edit_trigger=20000)
    tools = [FINISH.to_anthropic(strict=True)]
    response = llm.complete(system="시스템", messages=[{"role": "user", "content": "안녕"}], tools=tools, timeout=30)

    body = json.loads(captured[0].content)
    assert captured[0].url.path == "/v1/messages"
    assert body["model"] == "claude-opus-5-5" and body["thinking"] == {"type": "adaptive"}
    assert body["output_config"] == {"effort": "medium"}
    assert body["tool_choice"] == {"type": "auto", "disable_parallel_tool_use": True}
    assert body["cache_control"] == {"type": "ephemeral"}
    assert body["tools"][0]["strict"] is True and body["tools"][0]["input_schema"]["additionalProperties"] is False
    assert body["fallbacks"] == "default"
    assert body["context_management"]["edits"][0]["type"] == "clear_tool_uses_20250919"
    beta = captured[0].headers.get("anthropic-beta", "")
    assert "server-side-fallback-2026-07-01" in beta and "context-management-2025-06-27" in beta
    assert "budget_tokens" not in json.dumps(body)

    assert response.stop_reason == "tool_use" and response.tool_calls[0].name == "finish"
    assert response.usage.cache_read_input_tokens == 900 and response.usage.new_tokens == 12 + 30 + 7
    assert response.content[0]["type"] == "thinking"  # 사고 블록을 그대로 보존(다음 요청에 원문 전달)


def test_without_betas_uses_plain_messages_endpoint():
    captured: list[httpx2.Request] = []
    llm = ClaudeLLM(model="claude-opus-5-5", client=_client(captured), fallbacks=False)
    llm.complete(system="s", messages=[{"role": "user", "content": "x"}], tools=[FINISH.to_anthropic()])
    body = json.loads(captured[0].content)
    assert "betas" not in body and "fallbacks" not in body and not captured[0].headers.get("anthropic-beta")
