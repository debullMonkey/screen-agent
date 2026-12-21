"""긴 대화 5건 (계획서 4단계): 30턴 일반, 결정 번복, 세부 재질문(recall_artifact), 주제 전환, 재시작 후 재개.

오프라인(oracle) 모드의 모델 대역은 "현재 컨텍스트에 실제로 있는 정보로만" 답한다. 그래서 확인 질문에 맞게 답하면
압축·State·Artifact 경로가 정보를 지켰다는 뜻이다. API 모드에서는 같은 대화를 실제 모델과 ClaudeSummarizer로 돌린다.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

from agent.core.guard import Guard
from agent.core.llm import ScriptedLLM
from agent.core.tools import ASK_USER, FINISH, RECALL_ARTIFACT, ToolRegistry, ToolResult, ToolSpec, obj_schema
from agent.core.types import estimate_tokens
from agent.session.compressor import Summarizer
from agent.session.service import SessionService, Toolset
from agent.session.store import SessionStore

WINDOW = 3000  # 테스트용 작은 창(비율 규칙은 32K와 같음: 60% L1, 80% L3)
REFUND_DOC = ("환불 규정 전문\n" + "\n".join(f"{i}. 일반 조항 {i}: 서비스 이용과 관련된 세부 안내 문구입니다." for i in range(1, 120))
              + "\n120. 연간 결제 중도 해지 시 위약금은 잔여 금액의 10%입니다.\n121. 월간 결제는 7일 이내 전액 환불됩니다.")
FILLER = "구름드라이브의 공유 링크·버전 기록·휴지통 기능을 순서대로 자세히 설명해줘. "


def chat_toolset(counter: dict[str, int]) -> Callable[[str], Toolset]:
    def lookup(args: dict[str, Any]) -> ToolResult:
        return ToolResult(REFUND_DOC if "환불" in args.get("topic", "") else "자료 없음")

    def delete_all(args: dict[str, Any]) -> ToolResult:
        counter["delete_all"] = counter.get("delete_all", 0) + 1
        return ToolResult("장바구니를 모두 비웠습니다.")

    registry = ToolRegistry([
        ToolSpec("lookup_doc", "규정 문서를 찾아 읽는다.", obj_schema({"topic": {"type": "string"}}, ["topic"]), lookup,
                 offloadable=True),
        ToolSpec("delete_all", "장바구니를 모두 비운다.", obj_schema({}, []), delete_all, risk="delete"),
        FINISH, ASK_USER, RECALL_ARTIFACT,
    ])
    return lambda session_id: Toolset(registry, "너는 구름드라이브 상담 비서다.", Guard())


class Script:
    """요청마다 새 ScriptedLLM을 만든다. push로 다음 요청의 응답 순서를 넣는다."""

    def __init__(self) -> None:
        self.queue: list[list[Any]] = []
        self.last: ScriptedLLM | None = None

    def push(self, *steps: Any) -> None:
        self.queue.append(list(steps))

    def __call__(self) -> ScriptedLLM:
        steps = self.queue.pop(0) if self.queue else [("tool", "finish", {"result": "확인했습니다.", "evidence": "-"})]
        self.last = ScriptedLLM(steps)
        return self.last


def context_of(messages: list[dict[str, Any]]) -> str:
    return messages[0]["content"] if isinstance(messages[0]["content"], str) else ""


def answer_from_context(pattern: str) -> Callable[[list[dict[str, Any]]], tuple]:
    """컨텍스트(첫 사용자 메시지)에 있는 정보로만 답하는 모델 대역."""
    def step(messages: list[dict[str, Any]]) -> tuple:
        found = re.search(pattern, context_of(messages))
        return ("tool", "finish", {"result": found.group(0) if found else "기억나지 않습니다.", "evidence": "세션 컨텍스트"})
    return step


def reply(text: str) -> tuple:
    return ("tool", "finish", {"result": text, "evidence": "-"})


@dataclass
class LongChatOutcome:
    case: str
    checks: dict[str, bool]
    details: dict[str, Any] = field(default_factory=dict)

    @property
    def passed(self) -> bool:
        return all(self.checks.values())

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "passed": self.passed}


class Harness:
    def __init__(self, workdir: Path, summarizer: Summarizer | None = None) -> None:
        self.db = workdir / "sessions.db"
        self.script = Script()
        self.counter: dict[str, int] = {}
        self.summarizer = summarizer
        self.service = self._service()

    def _service(self) -> SessionService:
        return SessionService(SessionStore(self.db), llm_factory=self.script, toolset_factory=chat_toolset(self.counter),
                              summarizer=self.summarizer, context_window=WINDOW)

    def restart(self) -> None:
        self.service.close()
        self.service.store.close()
        self.service = self._service()

    def say(self, session_id: str, text: str, *steps: Any, approve: bool = False):
        self.script.push(*(steps or [reply(f"알겠습니다: {text[:40]}")]))
        return self.service.send(session_id, text, approve=approve)

    def cuts_at_user_turns(self, session_id: str) -> bool:
        turns = {t.seq: t for t in self.service.store.turns(session_id, include_compacted=True)}
        cuts = [e["payload"]["cut_seq"] for e in self.service.store.events(session_id) if e["kind"] == "context_compacted"]
        return all(turns[c].role == "user" for c in cuts if c)

    def close(self) -> None:
        self.service.close()
        self.service.store.close()


# ---------------- 5건 ----------------

def thirty_turns(h: Harness) -> LongChatOutcome:
    sid = h.service.create_session("요금제 상담")
    opening = ["예산은 월 30,000원 이하로 유지해줘.", "결제는 절대 하지 마.", "요금제는 Basic으로 하자.",
               "지난 주문 번호는 ORD-2026-1207 이야."]
    for text in opening + [f"{i}번째 질문: {FILLER * 3}" for i in range(1, 26)]:
        h.say(sid, text, reply(f"설명드립니다. {FILLER * 4}"))
    probe = h.say(sid, "처음에 정한 예산 상한이 얼마였지?", answer_from_context(r"월 30,000원 이하"))
    context = h.script.last.requests[0]["messages"][0]["content"]  # type: ignore[union-attr]
    row = h.service.store.session(sid)
    st = row["state"]
    return LongChatOutcome("thirty_turns", {
        "30턴 진행": len(h.service.store.turns(sid, include_compacted=True)) == 60,
        "압축 발생": row["compactions"] >= 1,
        "제약 보존": {"예산은 월 30,000원 이하로 유지해줘.", "결제는 절대 하지 마."} <= set(st.constraints),
        "결정 보존": st.decisions.get("요금제") == "Basic",
        "식별자 원문 유지": "ORD-2026-1207" in context,
        "확인 질문 정답": "30,000원" in probe.message,
        "컨텍스트 창 안": estimate_tokens(context) < WINDOW,
        "사용자 턴에서 자름": h.cuts_at_user_turns(sid),
    }, {"context_tokens": estimate_tokens(context), "compactions": row["compactions"],
        "identifier_corrections": row["identifier_corrections"]})


def decision_reversal(h: Harness) -> LongChatOutcome:
    sid = h.service.create_session("요금제 결정")
    h.say(sid, "요금제는 Basic으로 하자.")
    for i in range(4):
        h.say(sid, f"{i}: {FILLER * 3}", reply(FILLER * 4))
    h.say(sid, "아니다, 요금제는 Pro로 바꾸자.")
    for i in range(8):
        h.say(sid, f"추가 {i}: {FILLER * 3}", reply(FILLER * 4))
    probe = h.say(sid, "지금 정해진 요금제가 뭐지?", answer_from_context(r'"요금제":"[^"]+"'))
    st = h.service.store.session(sid)["state"]
    return LongChatOutcome("decision_reversal", {
        "번복 반영": st.decisions.get("요금제") == "Pro",
        "확인 질문 정답(Pro)": "Pro" in probe.message and "Basic" not in probe.message,
        "사용자 턴에서 자름": h.cuts_at_user_turns(sid),
    }, {"decisions": st.decisions})


def recall_detail(h: Harness) -> LongChatOutcome:
    sid = h.service.create_session("환불 문의")

    def recall_from_context(messages: list[dict[str, Any]]) -> tuple:
        found = re.search(r"artifact:(a\d+)\(lookup_doc\)", context_of(messages))  # 요약·[원문 식별자]에 남은 참조
        return ("tool", "recall_artifact", {"artifact_id": found.group(1) if found else "none", "offset": 0})

    def answer_from_recall(messages: list[dict[str, Any]]) -> tuple:
        last = messages[-1]["content"]
        text = " ".join(c["text"] for b in last if b.get("type") == "tool_result" for c in b["content"] if c["type"] == "text")
        if "…(이어 읽기" in text:  # 다음 조각까지 읽기
            offset = int(re.search(r"offset=(\d+)", text).group(1))  # type: ignore[union-attr]
            artifact = re.search(r"recall_artifact\('(a\d+)'", text).group(1)  # type: ignore[union-attr]
            return ("tool", "recall_artifact", {"artifact_id": artifact, "offset": offset})
        found = re.search(r"위약금은 [^.\n]+", text)
        return ("tool", "finish", {"result": found.group(0) if found else "찾지 못했습니다.", "evidence": "환불 규정 원문"})

    h.say(sid, "환불 규정 확인해줘.", ("tool", "lookup_doc", {"topic": "환불"}),
          reply("월간 결제는 7일 이내 전액 환불됩니다."))
    for i in range(10):
        h.say(sid, f"{i}: {FILLER * 3}", reply(FILLER * 4))
    probe = h.say(sid, "연간 결제 중도 해지 위약금이 몇 %였지?", recall_from_context, answer_from_recall, answer_from_recall)
    return LongChatOutcome("recall_detail", {
        "원문이 Artifact로 저장됨": "artifact:" in h.service.store.turns(sid, include_compacted=True)[1].content,
        "recall_artifact 사용": probe.result.recall_calls >= 1,
        "세부 수치 정답": "10%" in probe.message,
        "압축 발생": h.service.store.session(sid)["compactions"] >= 1,
    }, {"recall_calls": probe.result.recall_calls, "answer": probe.message})


def topic_switch(h: Harness) -> LongChatOutcome:
    sid = h.service.create_session("요금제와 공지")
    h.say(sid, "자동 갱신은 항상 꺼 둔 채로 담아줘.")
    for i in range(3):
        h.say(sid, f"요금제 질문 {i}: {FILLER * 3}", reply(FILLER * 4))
    h.say(sid, "주제를 바꿀게. 공지사항의 점검 일정은 2026-12-28 02:00~04:00 맞지?", reply("네, 2026-12-28 02:00~04:00입니다."))
    for i in range(8):
        h.say(sid, f"공지 질문 {i}: {FILLER * 3}", reply(FILLER * 4))
    recent = [t.content for t in h.service.store.turns(sid)]
    probe = h.say(sid, "아까 요금제 담을 때 조건이 뭐였지?", answer_from_context(r"자동 갱신은 항상 꺼 둔 채로 담아줘"))
    probe2 = h.say(sid, "점검 날짜 다시 알려줘.", answer_from_context(r"2026-12-28"))
    return LongChatOutcome("topic_switch", {
        "이전 주제 제약 보존": "자동 갱신" in probe.message,
        "새 주제 식별자 보존": "2026-12-28" in probe2.message,
        "최근 구역은 새 주제": not any("요금제 질문" in c for c in recent),
        "사용자 턴에서 자름": h.cuts_at_user_turns(sid),
    })


def pause_resume_restart(h: Harness) -> LongChatOutcome:
    sid = h.service.create_session("장바구니 정리")
    first = h.say(sid, "장바구니 전부 비워줘.", ("tool", "delete_all", {}))
    paused = (first.result.outcome == "need_human" and h.counter.get("delete_all", 0) == 0
              and h.service.store.load_checkpoint(sid) is not None)
    h.restart()  # 프로세스 재시작 흉내: 같은 SQLite로 새 서비스
    second = h.say(sid, "응, 비워도 돼.", reply("장바구니를 모두 비웠습니다."), approve=True)
    events = [e["kind"] for e in h.service.store.events(sid)]
    return LongChatOutcome("pause_resume_restart", {
        "need_human으로 멈춤(실행 안 함·체크포인트 저장)": paused,
        "재시작 후 같은 Run 재개": second.resumed and second.result.run_id == first.result.run_id,
        "승인 후 1회 실행": h.counter.get("delete_all", 0) == 1,
        "성공 종료": second.result.outcome == "success",
        "스텝 이어서 셈": second.result.steps == 3,  # 막힌 시도 1 + 승인 후 실행 1 + finish 1
        "체크포인트 정리": h.service.store.load_checkpoint(sid) is None,
        "재개 이벤트 기록": "run_resumed" in events,
    }, {"run_id": second.result.run_id})


LONG_CHAT: dict[str, Callable[[Harness], LongChatOutcome]] = {
    "thirty_turns": thirty_turns, "decision_reversal": decision_reversal, "recall_detail": recall_detail,
    "topic_switch": topic_switch, "pause_resume_restart": pause_resume_restart,
}


def run_long_chat(name: str, workdir: Path, summarizer: Summarizer | None = None) -> LongChatOutcome:
    workdir.mkdir(parents=True, exist_ok=True)
    harness = Harness(workdir, summarizer)
    try:
        return LONG_CHAT[name](harness)
    finally:
        harness.close()
