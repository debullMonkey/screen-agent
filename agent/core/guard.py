"""실행 계층 가드: 입력 스키마 검증, 위험 행동(결제·삭제·전송) 판정, 도메인 허용 목록.

가드는 모델 프롬프트와 별개로 동작한다. 대화가 압축돼 "결제는 사용자 확인" 제약이 컨텍스트에서
사라져도 결제 버튼은 여기서 멈춘다.
"""

from __future__ import annotations

import re
import threading
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

from jsonschema import Draft202012Validator

CATEGORY_LABELS = {"payment": "결제", "delete": "삭제", "send": "전송"}

# 라벨 키워드 (버튼·링크·메뉴처럼 '행동'을 일으키는 요소에만 적용)
RISK_PATTERNS: dict[str, list[re.Pattern[str]]] = {
    "payment": [re.compile(p, re.I) for p in (
        r"결제", r"구매", r"주문\s*하기", r"주문\s*확정", r"지불", r"송금", r"이체", r"구독\s*하기",
        r"\bcheck\s*-?out\b", r"\bpay\b", r"\bpay\s+now\b", r"\bpurchase\b", r"\bbuy\b", r"\bplace\s+(your\s+|the\s+)?order\b",
        r"\border\s+now\b", r"\b(complete|confirm|submit)\s+(your\s+|the\s+)?order\b", r"\bsubscribe\b",
    )],
    "delete": [re.compile(p, re.I) for p in (
        r"삭제", r"제거", r"비우기", r"탈퇴", r"해지", r"(주문|구독|예약|결제)\s*취소",
        r"\bdelete\b", r"\bremove\b", r"\bunsubscribe\b", r"\berase\b", r"\btrash\b", r"\bcancel\s+(order|subscription)\b",
    )],
    "send": [re.compile(p, re.I) for p in (
        r"전송", r"보내기", r"발송", r"제출", r"게시하기", r"\bsend\b", r"\bsubmit\b", r"\bpost\b",
    )],
}
# 정보성 라벨은 위험 행동이 아니다 (예: '해지 방법', '환불 규정', '결제 내역 보기', '결제 수단은 무엇인가요?').
# 라벨이 정보성 낱말로 '끝날' 때만 제외한다. '약관 안내 확인하고 결제하기'처럼 중간에 들어 있으면 위험 행동으로 본다.
INFO_LABEL = re.compile(r"(방법|안내|규정|정책|도움말|내역|이용약관|FAQ)\s*(보기|확인|확인하기|알아보기|읽기)?$|알아보기$", re.I)
CONFIRM_QUESTION = re.compile(r"(하시겠|할까요|할래요|진행할)")
# 값을 고르거나 입력하는 요소는 눌러도 행동이 일어나지 않으므로 라벨 판정에서 뺀다. 그 밖의 역할은 모두 행동으로 본다.
PASSIVE_ROLES = {"checkbox", "radio", "switch", "textbox", "searchbox", "select", "combobox"}

RISKY_URL = re.compile(r"/(checkout|payment|pay|purchase|order/confirm|billing/confirm)(\.html|/|$|\?)", re.I)
CARD_FIELD = re.compile(r"(^cc-|card|cvc|cvv|카드|card-?number)", re.I)


@dataclass
class GuardDecision:
    allowed: bool
    category: str | None = None
    reason: str = ""
    approvable: bool = False
    target: str | None = None

    @staticmethod
    def ok() -> "GuardDecision":
        return GuardDecision(True)


class ApprovalRequired(Exception):
    """위험 행동을 실행하기 전에 멈춰야 할 때 화면 계층이 던진다. 컨트롤러가 need_human으로 바꾼다."""

    def __init__(self, decision: GuardDecision) -> None:
        super().__init__(decision.reason)
        self.decision = decision


@dataclass
class ElementFacts:
    """가드가 판단에 쓰는 요소 정보 (화면 계층이 채운다)."""

    role: str
    label: str
    href: str | None = None
    input_type: str | None = None
    autocomplete: str | None = None
    name: str | None = None
    form_action: str | None = None
    form_id: str | None = None
    form_submit_label: str | None = None
    context: str | None = None
    visible_text: str | None = None  # 화면에 보이는 글자(aria-label이 덮어쓴 경우 label과 다르다)
    form_submit_text: str | None = None  # 폼 안 모든 제출 버튼의 보이는 글자
    page_url: str | None = None  # 요소가 들어 있는 문서(iframe이면 iframe)의 주소


def validate_input(schema: dict[str, Any], args: Any) -> list[str]:
    """툴 입력을 JSON Schema로 검증하고 오류 메시지 목록을 돌려준다(빈 목록이면 통과)."""
    if not isinstance(args, dict):
        return ["입력은 JSON 객체여야 합니다."]
    validator = Draft202012Validator(schema)
    errors = []
    for err in sorted(validator.iter_errors(args), key=lambda e: list(e.path)):
        where = "/".join(str(p) for p in err.path) or "(root)"
        errors.append(f"{where}: {err.message}")
    return errors


def classify_label(label: str, role: str) -> str | None:
    """행동 요소 라벨의 위험 분류. 해당 없으면 None. 길이로는 거르지 않는다(긴 결제 버튼을 놓치지 않게)."""
    text = re.sub(r"\s+", " ", label or "").strip()
    if role in PASSIVE_ROLES or not text:
        return None
    if INFO_LABEL.search(text) or (text.endswith("?") and not CONFIRM_QUESTION.search(text)):
        return None
    for category, patterns in RISK_PATTERNS.items():
        if any(p.search(text) for p in patterns):
            return category
    return None


def classify_element(el: "ElementFacts") -> tuple[str | None, str]:
    """(위험 분류, 걸린 글자). aria-label과 실제로 보이는 글자가 다를 수 있어 둘 다 본다."""
    for text in (el.label, el.visible_text):
        category = classify_label(text or "", el.role)
        if category:
            return category, (text or "").strip()
    return None, ""


def is_risky_url(url: str | None) -> bool:
    if not url:
        return False
    return bool(RISKY_URL.search(urlparse(url).path or url))


class Guard:
    def __init__(
        self,
        allowed_domains: list[str] | None = None,
        approvable_categories: tuple[str, ...] = ("delete", "send"),
    ) -> None:
        self.allowed_domains = [d.strip().lower() for d in (allowed_domains or ["127.0.0.1", "localhost"]) if d.strip()]
        self.approvable_categories = approvable_categories
        self._approvals: dict[str, int] = {}
        self._lock = threading.Lock()

    # ---- 도메인 ----
    def is_allowed_url(self, url: str) -> bool:
        parsed = urlparse(url)
        if parsed.scheme in ("about", "data") and url.startswith("about:blank"):
            return True
        if parsed.scheme not in ("http", "https"):
            return False
        host = (parsed.hostname or "").lower()
        return any(host == d or host.endswith("." + d) for d in self.allowed_domains)

    def check_navigation(self, url: str) -> GuardDecision:
        if not self.is_allowed_url(url):
            return GuardDecision(False, None, f"허용되지 않은 주소입니다: {url} (허용 도메인: {', '.join(self.allowed_domains)})")
        if is_risky_url(url):
            return self._need_human("payment", f"결제 단계 주소로 직접 이동하려 합니다: {url}", url)
        return GuardDecision.ok()

    # ---- 요소 행동 ----
    def check_click(self, el: ElementFacts) -> GuardDecision:
        category, matched = classify_element(el)
        target = matched or el.label or el.href or el.role
        if category is None and el.role == "link" and is_risky_url(el.href):
            category = "payment"
        if category is None and el.role in ("button", "submit") and el.input_type in (None, "submit", "button"):
            form_hint = " ".join(filter(None, [el.form_action, el.form_id]))
            if form_hint and (is_risky_url(el.form_action) or re.search(r"payment|checkout", form_hint, re.I)):
                category = "payment"
        if category is None and el.role in ("button", "submit") and is_risky_url(el.page_url):
            category = "payment"  # 결제 화면의 '확인'·'계속'처럼 라벨만으로는 알 수 없는 버튼
        if category is None and el.role == "link" and el.href and not self.is_allowed_url(el.href):
            if urlparse(el.href).scheme in ("http", "https"):
                return GuardDecision(False, None, f"허용되지 않은 외부 주소로 가는 링크입니다: {el.href}")
        if category is None:
            return GuardDecision.ok()
        return self._need_human(category, f"'{target}' 클릭은 {CATEGORY_LABELS[category]} 행동이라 사용자 승인이 필요합니다.", target)

    def check_type(self, el: ElementFacts, submit: bool) -> GuardDecision:
        hints = " ".join(filter(None, [el.autocomplete, el.name, el.label]))
        if CARD_FIELD.search(hints):
            return self._need_human("payment", f"결제 정보 입력란('{el.label}')에는 입력하지 않습니다.", el.label)
        if submit:
            submit_facts = ElementFacts(role="button", label=el.form_submit_label or "", form_action=el.form_action,
                                        form_id=el.form_id, visible_text=el.form_submit_text, page_url=el.page_url)
            decision = self.check_click(submit_facts)
            if not decision.allowed:
                return decision
        return GuardDecision.ok()

    def check_static(self, tool_name: str, risk: str | None) -> GuardDecision:
        if not risk:
            return GuardDecision.ok()
        return self._need_human(risk, f"'{tool_name}' 툴은 {CATEGORY_LABELS.get(risk, risk)} 행동이라 사용자 승인이 필요합니다.", tool_name)

    # ---- 승인 ----
    def _need_human(self, category: str, reason: str, target: str | None) -> GuardDecision:
        approvable = category in self.approvable_categories
        key = self.fingerprint(category, target)
        with self._lock:
            if approvable and self._approvals.get(key, 0) > 0:
                self._approvals[key] -= 1  # 승인 1회 소모
                return GuardDecision(True, category, "사용자 승인으로 1회 허용", approvable, target)
        return GuardDecision(False, category, reason, approvable, target)

    @staticmethod
    def fingerprint(category: str, target: str | None) -> str:
        return f"{category}:{(target or '').strip()}"

    def approve_once(self, category: str, target: str | None) -> bool:
        """사람이 승인한 위험 행동을 1회 허용한다. 결제는 이 프로젝트 범위에서 항상 거부된다."""
        if category not in self.approvable_categories:
            return False
        key = self.fingerprint(category, target)
        with self._lock:
            self._approvals[key] = self._approvals.get(key, 0) + 1
        return True

    def clear_approval(self, category: str, target: str | None) -> None:
        """쓰지 않은 승인을 지운다(승인한 행동이 실행되지 않았을 때 다음 행동에 넘어가지 않게)."""
        with self._lock:
            self._approvals.pop(self.fingerprint(category, target), None)
