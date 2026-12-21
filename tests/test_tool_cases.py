"""툴 호출 회귀 30건 자체 점검(오프라인): 정답 예시가 스키마·판정기를 통과하고, 흔한 오답은 걸러지는지."""

from __future__ import annotations

import json

import pytest
from mcp import Client

from tests.conftest import run_async

from agent.core.guard import validate_input
from evals.tool_calls.cases import BY_ID, CASES, anthropic_tools, tool_schema
from evals.tool_calls.mcp_regress import build_regress_server
from evals.tool_calls.runner import judge, run_case_oracle


@pytest.mark.parametrize("case", CASES, ids=[c.id for c in CASES])
def test_example_passes_schema_and_matchers(case):
    assert case.expect_tool in case.tools
    assert validate_input(tool_schema(case.expect_tool), case.example) == []
    outcome = run_case_oracle(case)
    assert outcome.correct, outcome.problems


def test_tool_schemas_follow_strict_rules():
    for tool in anthropic_tools(sorted({n for c in CASES for n in c.tools})):
        schema = tool["input_schema"]
        assert schema["additionalProperties"] is False and tool["strict"] is True
        for prop in schema["properties"].values():
            assert not {"minimum", "maximum", "minLength", "maxLength"} & set(prop)


@pytest.mark.parametrize("case_id,call,reason", [
    ("A05", {"name": "convert_currency", "arguments": {"amount": "1,250,000", "from_currency": "KRW", "to_currency": "USD"}},
     "스키마"),  # 숫자를 문자열로
    ("A08", {"name": "lookup_order", "arguments": {"order_id": "ORD_7F3A-9C21"}}, "order_id"),  # 대소문자 바뀜
    ("C04", {"name": "convert_currency", "arguments": {"amount": 32000, "from_currency": "KRW", "to_currency": "KRW"}},
     "툴"),  # 다른 툴
    ("A02", {"name": "open_url", "arguments": {"url": "https://shop.example.co.kr/search?q=노트북"}}, "url"),  # 인자 누락
])
def test_common_mistakes_are_caught(case_id, call, reason):
    outcome = judge(BY_ID[case_id], [call], "test")
    assert not outcome.correct and any(reason in p for p in outcome.problems), outcome.problems


def test_no_call_is_parse_failure():
    outcome = judge(BY_ID["S01"], [], "test")
    assert not outcome.parsed and outcome.problems == ["툴 호출 없음"]


def test_percent_encoded_url_is_accepted():
    url = "https://shop.example.co.kr/search?q=%EB%85%B8%ED%8A%B8%EB%B6%81&page=3"
    assert judge(BY_ID["A02"], [{"name": "open_url", "arguments": {"url": url}}], "test").correct


def test_regress_mcp_server_exposes_case_tools_and_records_calls(tmp_path):
    out = tmp_path / "calls.jsonl"

    async def main():
        async with Client(build_regress_server("C08", out)) as client:
            listed = await client.list_tools()
            await client.call_tool("search_products", {"query": "블루투스 스피커", "max_price": 50000, "sort": "price_asc"})
            return listed

    listed = run_async(main)
    assert [t.name for t in listed.tools] == BY_ID["C08"].tools
    calls = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]
    assert judge(BY_ID["C08"], calls, "test").correct
