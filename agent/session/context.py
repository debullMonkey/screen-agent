"""컨텍스트 조립과 압축 단계(L1·L3).

조립 순서(계획서): 고정 영역(시스템 프롬프트·툴 — LLM 호출 쪽) → State·요약 → 최근 턴 → 현재 요청 → 현재 Run.
- 최근 6턴은 원문 보존 구역이다. 그보다 오래된 미압축 턴은 아래 단계에서 줄인다.
- 컨텍스트 창 32K 기준 60%면 L1: 보존 구역 밖의 긴 턴(툴 결과가 담긴 Run 보고 등)을 Artifact로 내보내고 머리말만 남김
- 80%면 L3: 보존 구역 밖 턴을 롤링 요약 + State 갱신으로 접는다. 자르는 위치는 항상 사용자 턴의 시작이다.
- L2는 Run 안의 관찰값 오프로딩(1,000토큰 초과 read_text → Artifact, RunController)이다.
- Run 안의 오래된 툴 결과 정리는 API 서버의 context editing(clear_tool_uses)이 맡는다(ClaudeLLM 옵션).
압축은 Run 경계에서만 한다(Run 도중 메시지를 바꾸면 프롬프트 캐시·사고 블록 보존이 깨진다).
"""

from __future__ import annotations

from dataclasses import dataclass, field

from ..core.types import estimate_tokens
from .compressor import RuleSummarizer, Summarizer, identifiers, render_turns, verify_identifiers
from .state import SessionState
from .store import SessionStore, Turn

CONTEXT_WINDOW = 32_000
RECENT_TURNS = 6
L1_RATIO = 0.6
L3_RATIO = 0.8
SUMMARY_RATIO = 0.25  # 요약 본문 상한(창의 25%). 넘으면 오래된 줄부터 덜어낸다(식별자·원문 참조 줄은 유지)
L1_MIN_CHARS = 600
IDS_PREFIX = "[원문 식별자] "
REFS_PREFIX = "(압축 원문: "


def split_summary(summary: str) -> tuple[str, list[str], list[str]]:
    """요약 = 본문 + [원문 식별자] 줄 + (압축 원문: ...) 줄. 뒤 두 줄은 압축할 때마다 합쳐서 계속 유지한다."""
    body, ids, refs = [], [], []
    for line in (summary or "").splitlines():
        if line.startswith(IDS_PREFIX):
            ids.extend(x.strip() for x in line[len(IDS_PREFIX):].split(", ") if x.strip())
        elif line.startswith(REFS_PREFIX):
            refs.extend(x.strip() for x in line[len(REFS_PREFIX):].rstrip(")").split(", ") if x.strip())
        else:
            body.append(line)
    return "\n".join(body).strip(), ids, refs


def join_summary(body: str, ids: list[str], refs: list[str]) -> str:
    parts = [body.strip()] if body.strip() else []
    if ids:
        parts.append(IDS_PREFIX + ", ".join(dict.fromkeys(ids)))
    if refs:
        parts.append(REFS_PREFIX + ", ".join(dict.fromkeys(refs)) + ")")
    return "\n".join(parts)


def fit_body(body: str, max_tokens: int) -> str:
    lines = body.splitlines()
    while len(lines) > 1 and estimate_tokens("\n".join(lines)) > max_tokens:
        lines.pop(0)
    return "\n".join(lines)


@dataclass
class BuiltContext:
    text: str
    tokens: int
    turns_included: int


@dataclass
class MaintenanceReport:
    tokens_before: int
    tokens_after: int
    l1_cleaned: int = 0
    l3_compacted: int = 0
    corrections: list[str] = field(default_factory=list)
    cut_seq: int | None = None  # L3에서 보존 구역이 시작한 턴(항상 사용자 턴)
    artifact_id: str | None = None


class ContextManager:
    def __init__(self, store: SessionStore, summarizer: Summarizer | None = None, *, window: int = CONTEXT_WINDOW,
                 recent_turns: int = RECENT_TURNS, l1_ratio: float = L1_RATIO, l3_ratio: float = L3_RATIO,
                 fixed_tokens: int = 0) -> None:
        self.store = store
        self.summarizer = summarizer or RuleSummarizer()
        self.window, self.recent_turns = window, recent_turns
        self.l1_ratio, self.l3_ratio = l1_ratio, l3_ratio
        self.fixed_tokens = fixed_tokens  # 시스템 프롬프트 + 툴 정의 추정치

    # ---------------- 조립 ----------------
    @staticmethod
    def render(state: SessionState, summary: str, turns: list[Turn], request: str) -> str:
        recent = "\n".join(f"{'사용자' if t.role == 'user' else '에이전트'}: {t.text}" for t in turns) or "(없음)"
        return (f"[세션 상태]\n{state.to_json()}\n\n[이전 대화 요약]\n{summary or '(없음)'}\n\n"
                f"[최근 대화]\n{recent}\n\n[현재 요청]\n{request}")

    def build(self, session_id: str, request: str) -> BuiltContext:
        row = self.store.session(session_id)
        turns = self.store.turns(session_id)
        text = self.render(row["state"], row["summary"], turns, request)
        return BuiltContext(text, self.fixed_tokens + estimate_tokens(text), len(turns))

    def usage_tokens(self, session_id: str) -> int:
        return self.build(session_id, "").tokens

    # ---------------- 압축 ----------------
    def _boundary(self, turns: list[Turn]) -> int:
        """보존 구역 시작 위치. 최근 N턴 앞에서, 사용자 턴에서 시작하도록 앞쪽으로 당긴다."""
        cut = max(0, len(turns) - self.recent_turns)
        while cut > 0 and turns[cut].role != "user":
            cut -= 1
        return cut

    def maintain(self, session_id: str) -> MaintenanceReport:
        before = self.usage_tokens(session_id)
        report = MaintenanceReport(before, before)
        if before >= self.l1_ratio * self.window:
            report.l1_cleaned = self._l1(session_id)
        if self.usage_tokens(session_id) >= self.l3_ratio * self.window:
            self._l3(session_id, report)
        report.tokens_after = self.usage_tokens(session_id)
        if report.l1_cleaned or report.l3_compacted:
            self.store.append_event(session_id, None, "context_compacted", {
                "tokens_before": report.tokens_before, "tokens_after": report.tokens_after, "l1": report.l1_cleaned,
                "l3": report.l3_compacted, "corrections": report.corrections, "cut_seq": report.cut_seq})
        return report

    def _l1(self, session_id: str) -> int:
        turns = self.store.turns(session_id)
        cleaned = 0
        for turn in turns[: self._boundary(turns)]:
            if turn.cleaned is None and turn.role == "assistant" and len(turn.content) > L1_MIN_CHARS:
                artifact_id = self.store.put_artifact(session_id, "turn", turn.content, turn.run_id)
                self.store.set_cleaned(turn.seq, f"{turn.content[:200]}…(원문: artifact:{artifact_id})")
                cleaned += 1
        return cleaned

    def _l3(self, session_id: str, report: MaintenanceReport) -> None:
        turns = self.store.turns(session_id)
        cut = self._boundary(turns)
        old = turns[:cut]
        if not old:
            return
        row = self.store.session(session_id)
        state: SessionState = row["state"]
        source = render_turns(old)
        artifact_id = self.store.put_artifact(session_id, "compacted_turns", source)
        prev_body, ids, refs = split_summary(row["summary"])
        result = self.summarizer.summarize(previous_summary=prev_body, state=state, turns=old)
        state.apply(result.update)
        body = fit_body(result.summary, int(self.window * SUMMARY_RATIO))
        refs = refs + [f"artifact:{artifact_id}"]
        # 보정 횟수 = 요약기가 빠뜨린 식별자. 다음 압축에서 본문 줄이 덜려도 사라지지 않게,
        # State에 없는 원문 식별자는 모두 [원문 식별자] 줄에 원문 그대로 남긴다.
        _, missing = verify_identifiers(source, join_summary(body, ids, refs), state)
        state_json = state.to_json()
        keep = [i for i in identifiers(source) if i not in state_json]
        summary = join_summary(body, ids + keep, refs)
        self.store.save_state(session_id, state, summary)
        self.store.mark_compacted(session_id, [t.seq for t in old])
        self.store.bump(session_id, corrections=len(missing), compactions=1)
        report.l3_compacted = len(old)
        report.corrections = missing
        report.cut_seq = turns[cut].seq if cut < len(turns) else None
        report.artifact_id = artifact_id
