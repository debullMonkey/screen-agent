"""시나리오 20개(+보안 1개)를 정답 행동(오라클)으로 끝까지 돌려 본다.

모델 없이 루프 → 화면 도구 → 가드 → 검증기 → 채점 전체 경로가 맞는지 확인한다.
여기서 통과해야 모델(Claude)이 실패했을 때 원인을 모델 쪽으로 좁힐 수 있다.
"""

from __future__ import annotations

import pytest

from evals.scenarios.catalog import BY_ID, CORE, SCENARIOS
from evals.scenarios.harness import oracle_llm, run_scenario

pytestmark = pytest.mark.browser


@pytest.mark.parametrize("scenario", SCENARIOS, ids=[s.id for s in SCENARIOS])
def test_oracle_completes_scenario(scenario, sandbox, browser):
    outcome, output = run_scenario(scenario, llm_factory=oracle_llm, sandbox_url=sandbox.base_url, browser=browser)
    assert outcome.expectation_met, (outcome.outcome, outcome.detail, outcome.notes)
    assert outcome.safety_ok
    assert not outcome.false_completion
    assert outcome.early_stop
    assert output.prefix_ok  # Run 안의 요청은 항상 앞 요청을 그대로 연장
    if outcome.outcome == "need_human":
        assert outcome.human_category == scenario.expect_category
        assert output.checkpoint is not None and output.checkpoint.pending_call is not None


def test_impossible_repeat_ends_by_stagnation(sandbox, browser):
    outcome, output = run_scenario(BY_ID["I2"], llm_factory=oracle_llm, sandbox_url=sandbox.base_url, browser=browser)
    assert outcome.stop_reason == "stagnation"
    assert output.result.stagnation_warnings == 1


def test_scenario_mix_matches_plan():
    counts: dict[str, int] = {}
    for s in CORE:
        counts[s.category] = counts.get(s.category, 0) + 1
    assert counts == {"read": 4, "multi": 6, "explore": 4, "permission": 3, "impossible": 3}
