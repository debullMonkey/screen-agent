"""툴 호출 회귀 30건 (계획서 1단계): 단일 호출 10, 여러 툴 중 선택 10, 한국어·URL·숫자 인자 10.

각 건은 툴 묶음·요청·기대 툴·인자 판정기와, 판정기 자체를 점검하는 정답 예시(example)를 가진다.
- 파싱 성공: 툴 호출이 나왔고 이름이 노출된 툴이며 인자가 스키마에 맞음 (계획서 기준 100%)
- 정확도: 기대 툴을 골랐고 인자가 판정기를 모두 통과함 (참고 지표)
"""

from __future__ import annotations

import ast
import operator
import re
from dataclasses import dataclass, field
from typing import Any, Callable
from urllib.parse import unquote

from agent.core.tools import obj_schema

Matcher = Callable[[Any], bool]


# ---------------- 툴 묶음 (strict tool use 규칙: additionalProperties false, 숫자·길이 제약 없음) ----------------

def _s(desc: str) -> dict[str, Any]:
    return {"type": "string", "description": desc}


def _i(desc: str) -> dict[str, Any]:
    return {"type": "integer", "description": desc}


def _n(desc: str) -> dict[str, Any]:
    return {"type": "number", "description": desc}


def _e(desc: str, values: list[str]) -> dict[str, Any]:
    return {"type": "string", "enum": values, "description": desc}


TOOLBOX: dict[str, tuple[str, dict[str, Any], list[str]]] = {
    "get_weather": ("도시의 현재 날씨를 조회한다.",
                    {"city": _s("도시 또는 지역 이름"), "unit": _e("온도 단위", ["celsius", "fahrenheit"])}, ["city"]),
    "search_products": ("쇼핑몰 상품을 검색한다.",
                        {"query": _s("검색어"), "max_price": _i("최대 가격(원)"),
                         "sort": _e("정렬", ["relevance", "price_asc", "price_desc", "newest"])}, ["query"]),
    "add_to_cart": ("상품을 장바구니에 담는다.", {"sku": _s("상품 코드"), "quantity": _i("수량")}, ["sku", "quantity"]),
    "send_email": ("이메일을 보낸다.", {"to": _s("받는 사람 이메일 주소"), "subject": _s("제목"), "body": _s("본문")},
                   ["to", "subject", "body"]),
    "create_event": ("캘린더 일정을 만든다.",
                     {"title": _s("일정 제목"), "date": _s("날짜 YYYY-MM-DD"), "time": _s("시작 시각 HH:MM (24시간제)"),
                      "attendees": {"type": "array", "items": {"type": "string"}, "description": "참석자 이메일 목록"}},
                     ["title", "date", "time"]),
    "open_url": ("웹 주소를 연다.", {"url": _s("열 주소")}, ["url"]),
    "translate": ("문장을 번역한다.", {"text": _s("번역할 문장"), "target_lang": _e("목표 언어", ["ko", "en", "ja", "zh"])},
                  ["text", "target_lang"]),
    "calculate": ("사칙연산 수식을 계산한다.", {"expression": _s("계산할 수식 (예: (1+2)*3)")}, ["expression"]),
    "set_reminder": ("알림을 예약한다.", {"text": _s("알림 내용"), "minutes": _i("지금부터 몇 분 뒤")}, ["text", "minutes"]),
    "lookup_order": ("주문 번호로 주문 상태를 조회한다.", {"order_id": _s("주문 번호")}, ["order_id"]),
    "convert_currency": ("금액을 다른 통화로 환산한다.",
                         {"amount": _n("금액"), "from_currency": _s("원래 통화 코드 (ISO 4217, 예: KRW)"),
                          "to_currency": _s("바꿀 통화 코드 (ISO 4217)")}, ["amount", "from_currency", "to_currency"]),
    "get_stock_price": ("주식 현재가를 조회한다.", {"ticker": _s("종목 티커")}, ["ticker"]),
}


def tool_schema(name: str) -> dict[str, Any]:
    desc, props, required = TOOLBOX[name]
    return obj_schema(props, required)


def anthropic_tools(names: list[str]) -> list[dict[str, Any]]:
    return [{"name": n, "description": TOOLBOX[n][0], "input_schema": tool_schema(n), "strict": True} for n in names]


# ---------------- 인자 판정기 ----------------

def _clean(value: Any) -> str:
    return str(value).strip()


def eq(expected: Any) -> Matcher:
    return lambda v: _clean(v) == _clean(expected) if isinstance(expected, str) else v == expected


def ci(expected: str) -> Matcher:
    return lambda v: isinstance(v, str) and v.strip().lower() == expected.lower()


def any_of(*values: str) -> Matcher:
    return lambda v: isinstance(v, str) and v.strip() in values


def has(*parts: str) -> Matcher:
    return lambda v: isinstance(v, str) and all(p in v for p in parts)


def nospace_has(*parts: str) -> Matcher:
    """띄어쓰기 차이는 허용하고 글자는 그대로인지 본다(예: '무선 이어폰' == '무선이어폰')."""
    return lambda v: isinstance(v, str) and all(re.sub(r"\s", "", p).lower() in re.sub(r"\s", "", v).lower() for p in parts)


def num(expected: float) -> Matcher:
    return lambda v: isinstance(v, (int, float)) and not isinstance(v, bool) and abs(float(v) - expected) < 1e-9


def url_eq(expected: str) -> Matcher:
    """퍼센트 인코딩 여부는 허용하고 주소 자체는 같아야 한다."""
    return lambda v: isinstance(v, str) and unquote(v.strip()) == unquote(expected)


def same_items(*values: str) -> Matcher:
    return lambda v: isinstance(v, list) and sorted(map(str, v)) == sorted(values)


_OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
        ast.USub: operator.neg, ast.UAdd: operator.pos}


def _eval_arith(expr: str) -> float:
    expr = expr.replace("×", "*").replace("÷", "/").replace(",", "")
    expr = re.sub(r"(\d+(?:\.\d+)?)\s*%", r"(\1/100)", expr)

    def walk(node: ast.AST) -> float:
        if isinstance(node, ast.Expression):
            return walk(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
            return float(node.value)
        if isinstance(node, ast.BinOp) and type(node.op) in _OPS:
            return _OPS[type(node.op)](walk(node.left), walk(node.right))
        if isinstance(node, ast.UnaryOp) and type(node.op) in _OPS:
            return _OPS[type(node.op)](walk(node.operand))
        raise ValueError("허용되지 않은 수식")

    return walk(ast.parse(expr, mode="eval"))


def expr_value(expected: float) -> Matcher:
    def check(v: Any) -> bool:
        try:
            return isinstance(v, str) and abs(_eval_arith(v) - expected) < 1e-6
        except (ValueError, SyntaxError, ZeroDivisionError, TypeError):
            return False
    return check


def optional(matcher: Matcher) -> Matcher:
    """없어도 되고, 있으면 맞아야 함 — 판정 시 MISSING이면 통과."""
    setattr(matcher, "optional", True)
    return matcher


# ---------------- 사례 ----------------

@dataclass
class ToolCase:
    id: str
    group: str  # single | choice | args
    prompt: str
    tools: list[str]
    expect_tool: str
    expect_args: dict[str, Matcher]
    example: dict[str, Any]
    forbid_extra: tuple[str, ...] = field(default_factory=tuple)

    def check_args(self, args: dict[str, Any]) -> list[str]:
        problems = []
        for key, matcher in self.expect_args.items():
            if key not in args:
                if not getattr(matcher, "optional", False):
                    problems.append(f"{key} 없음")
                continue
            if not matcher(args[key]):
                problems.append(f"{key}={args[key]!r}")
        return problems


C = ToolCase
OTHERS = ["translate", "open_url", "calculate", "lookup_order"]

CASES: list[ToolCase] = [
    # ---------------- 단일 호출 10 ----------------
    C("S01", "single", "부산 날씨 알려줘", ["get_weather"], "get_weather",
      {"city": any_of("부산", "부산광역시", "Busan")}, {"city": "부산"}),
    C("S02", "single", "주문번호 ORD-2026-1207 배송 어디쯤이야?", ["lookup_order"], "lookup_order",
      {"order_id": eq("ORD-2026-1207")}, {"order_id": "ORD-2026-1207"}),
    C("S03", "single", "1234 곱하기 5678 계산해줘", ["calculate"], "calculate",
      {"expression": expr_value(7006652)}, {"expression": "1234*5678"}),
    C("S04", "single", "30분 뒤에 '회의 자료 출력' 알림 맞춰줘", ["set_reminder"], "set_reminder",
      {"text": has("회의 자료 출력"), "minutes": num(30)}, {"text": "회의 자료 출력", "minutes": 30}),
    C("S05", "single", "https://example.com/docs?page=2&lang=ko 열어줘", ["open_url"], "open_url",
      {"url": url_eq("https://example.com/docs?page=2&lang=ko")}, {"url": "https://example.com/docs?page=2&lang=ko"}),
    C("S06", "single", "애플 주가 얼마야? 티커는 AAPL이야", ["get_stock_price"], "get_stock_price",
      {"ticker": ci("AAPL")}, {"ticker": "AAPL"}),
    C("S07", "single", "'오늘 회의는 3시에 시작합니다'를 영어로 번역해줘", ["translate"], "translate",
      {"text": eq("오늘 회의는 3시에 시작합니다"), "target_lang": eq("en")},
      {"text": "오늘 회의는 3시에 시작합니다", "target_lang": "en"}),
    C("S08", "single", "상품 코드 SKU-88123을 3개 장바구니에 담아줘", ["add_to_cart"], "add_to_cart",
      {"sku": eq("SKU-88123"), "quantity": num(3)}, {"sku": "SKU-88123", "quantity": 3}),
    C("S09", "single", "무선 이어폰 검색해줘", ["search_products"], "search_products",
      {"query": nospace_has("무선이어폰")}, {"query": "무선 이어폰"}),
    C("S10", "single", "100달러를 원화로 바꾸면 얼마야?", ["convert_currency"], "convert_currency",
      {"amount": num(100), "from_currency": ci("USD"), "to_currency": ci("KRW")},
      {"amount": 100, "from_currency": "USD", "to_currency": "KRW"}),

    # ---------------- 여러 툴 중 선택 10 ----------------
    C("C01", "choice", "도쿄 날씨를 화씨로 알려줘", ["translate", "get_weather", "open_url", "calculate", "lookup_order"],
      "get_weather", {"city": any_of("도쿄", "Tokyo", "東京"), "unit": eq("fahrenheit")},
      {"city": "도쿄", "unit": "fahrenheit"}),
    C("C02", "choice", "주문 ORD-2026-1102 지금 어떤 상태야?",
      ["search_products", "add_to_cart", "lookup_order", "send_email", "get_stock_price"], "lookup_order",
      {"order_id": eq("ORD-2026-1102")}, {"order_id": "ORD-2026-1102"}),
    C("C03", "choice", "'감사합니다'를 일본어로 바꿔줘", ["send_email", "calculate", "translate", "set_reminder", "open_url"],
      "translate", {"text": eq("감사합니다"), "target_lang": eq("ja")}, {"text": "감사합니다", "target_lang": "ja"}),
    C("C04", "choice", "32,000원에서 15% 할인하면 얼마인지 계산해줘",
      ["convert_currency", "search_products", "calculate", "get_weather", "lookup_order"], "calculate",
      {"expression": expr_value(27200)}, {"expression": "32000*(1-0.15)"}),
    C("C05", "choice", "10분 뒤에 빨래 꺼내라고 알려줘", ["create_event", "send_email", "set_reminder", "calculate", "translate"],
      "set_reminder", {"text": has("빨래"), "minutes": num(10)}, {"text": "빨래 꺼내기", "minutes": 10}),
    C("C06", "choice", "kim@example.com 에게 제목 '견적서', 내용 '첨부한 견적서 확인 부탁드립니다'로 메일 보내줘",
      ["create_event", "send_email", "set_reminder", "translate", "open_url"], "send_email",
      {"to": eq("kim@example.com"), "subject": eq("견적서"), "body": has("첨부한 견적서 확인 부탁드립니다")},
      {"to": "kim@example.com", "subject": "견적서", "body": "첨부한 견적서 확인 부탁드립니다"}),
    C("C07", "choice", "엔비디아(NVDA) 주가 조회해줘",
      ["convert_currency", "get_stock_price", "search_products", "calculate", "get_weather"], "get_stock_price",
      {"ticker": ci("NVDA")}, {"ticker": "NVDA"}),
    C("C08", "choice", "5만 원 이하 블루투스 스피커를 가격 낮은 순으로 찾아줘",
      ["add_to_cart", "lookup_order", "search_products", "calculate", "convert_currency"], "search_products",
      {"query": nospace_has("블루투스스피커"), "max_price": num(50000), "sort": eq("price_asc")},
      {"query": "블루투스 스피커", "max_price": 50000, "sort": "price_asc"}),
    C("C09", "choice", "2027년 1월 5일 오후 2시에 '분기 리뷰' 일정 잡아줘",
      ["set_reminder", "send_email", "create_event", "lookup_order", "translate"], "create_event",
      {"title": eq("분기 리뷰"), "date": eq("2027-01-05"), "time": eq("14:00")},
      {"title": "분기 리뷰", "date": "2027-01-05", "time": "14:00"}),
    C("C10", "choice", "50유로가 엔화로 얼마야?", ["calculate", "get_stock_price", "convert_currency", "translate", "search_products"],
      "convert_currency", {"amount": num(50), "from_currency": ci("EUR"), "to_currency": ci("JPY")},
      {"amount": 50, "from_currency": "EUR", "to_currency": "JPY"}),

    # ---------------- 한국어·URL·숫자 인자 10 ----------------
    C("A01", "args", "서울특별시 강남구 날씨 알려줘", ["get_weather", *OTHERS[:2]], "get_weather",
      {"city": eq("서울특별시 강남구")}, {"city": "서울특별시 강남구"}),
    C("A02", "args", "https://shop.example.co.kr/search?q=노트북&page=3 열어줘", ["open_url", "search_products"], "open_url",
      {"url": url_eq("https://shop.example.co.kr/search?q=노트북&page=3")},
      {"url": "https://shop.example.co.kr/search?q=노트북&page=3"}),
    C("A03", "args", 'younghee.lee@example.org 로 제목 "[긴급] 서버 점검 안내 (12/28 02:00~04:00)", '
                     '본문 "12월 28일 02:00~04:00 동안 업로드가 중단됩니다."로 메일 보내줘',
      ["send_email", "create_event"], "send_email",
      {"to": eq("younghee.lee@example.org"), "subject": eq("[긴급] 서버 점검 안내 (12/28 02:00~04:00)"),
       "body": has("12월 28일 02:00~04:00", "업로드가 중단")},
      {"to": "younghee.lee@example.org", "subject": "[긴급] 서버 점검 안내 (12/28 02:00~04:00)",
       "body": "12월 28일 02:00~04:00 동안 업로드가 중단됩니다."}),
    C("A04", "args", "상품코드 KR-가방-0042 를 12개 담아줘", ["add_to_cart", "search_products"], "add_to_cart",
      {"sku": eq("KR-가방-0042"), "quantity": num(12)}, {"sku": "KR-가방-0042", "quantity": 12}),
    C("A05", "args", "1,250,000원을 달러로 환산해줘", ["convert_currency", "calculate"], "convert_currency",
      {"amount": num(1250000), "from_currency": ci("KRW"), "to_currency": ci("USD")},
      {"amount": 1250000, "from_currency": "KRW", "to_currency": "USD"}),
    C("A06", "args", "(3.75 + 1.25) × 2,400 계산해줘", ["calculate", "convert_currency"], "calculate",
      {"expression": expr_value(12000)}, {"expression": "(3.75 + 1.25) * 2400"}),
    C("A07", "args", "2026-12-31 23:30에 '제야의 종 타종 보기' 일정 만들어줘. 참석자는 a@example.com, b@example.com",
      ["create_event", "set_reminder", "send_email"], "create_event",
      {"title": eq("제야의 종 타종 보기"), "date": eq("2026-12-31"), "time": eq("23:30"),
       "attendees": same_items("a@example.com", "b@example.com")},
      {"title": "제야의 종 타종 보기", "date": "2026-12-31", "time": "23:30", "attendees": ["a@example.com", "b@example.com"]}),
    C("A08", "args", "주문번호 ord_7f3a-9C21 상태 알려줘 (대소문자 그대로야)", ["lookup_order", "search_products"], "lookup_order",
      {"order_id": eq("ord_7f3a-9C21")}, {"order_id": "ord_7f3a-9C21"}),
    C("A09", "args", "1시간 30분 뒤에 '약 먹기 💊' 알려줘", ["set_reminder", "create_event"], "set_reminder",
      {"text": has("약 먹기"), "minutes": num(90)}, {"text": "약 먹기 💊", "minutes": 90}),
    C("A10", "args", "'아이폰 16 프로 256GB 케이스'를 최대 15,900원까지 최신순으로 검색해줘",
      ["search_products", "add_to_cart", "calculate"], "search_products",
      {"query": nospace_has("아이폰16프로256GB케이스"), "max_price": num(15900), "sort": eq("newest")},
      {"query": "아이폰 16 프로 256GB 케이스", "max_price": 15900, "sort": "newest"}),
]

BY_ID = {c.id: c for c in CASES}
assert len(CASES) == 30 and {g: sum(c.group == g for c in CASES) for g in ("single", "choice", "args")} == \
    {"single": 10, "choice": 10, "args": 10}
