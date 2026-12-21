"""3단계: Playwright 번호 방식 화면 제어와 가드 (샌드박스 쇼핑몰)."""

from __future__ import annotations

import pytest

from agent.core.guard import ApprovalRequired
from agent.core.tools import ToolError
from agent.screen.obsparse import parse_elements, pick

pytestmark = pytest.mark.browser


def test_observe_lists_numbered_elements_with_context(screen, sandbox):
    result = screen.goto(sandbox.url("/plans.html"))
    text = result.text
    assert "화면 변화: 있음" in text
    els = parse_elements(text)
    adds = [e for e in els if e.label == "장바구니 담기"]
    assert {e.context for e in adds} == {"Basic", "Plus", "Pro"}  # 같은 라벨을 소속으로 구분
    renew = [e for e in els if e.label == "자동 갱신"]
    assert renew and all(e.checked is True for e in renew)
    wish = [e for e in els if e.label == "아이콘:i-heart"]
    assert len(wish) == 3  # 아이콘만 있는 버튼도 sprite 이름으로 라벨을 만든다


def test_click_reports_screen_change_and_new_numbers(screen, sandbox):
    text = screen.goto(sandbox.url("/plans.html")).text
    box = pick(text, "자동 갱신", context="Basic", role="checkbox")
    after = screen.click_element(box).text
    assert "화면 변화: 있음" in after
    assert next(e for e in parse_elements(after) if e.label == "자동 갱신" and e.context == "Basic").checked is False
    add = pick(after, "장바구니 담기", context="Basic")
    screen.click_element(add)
    cart = sandbox.state.snapshot()["cart"]
    assert len(cart) == 1 and cart[0]["sku"] == "basic" and cart[0]["auto_renew"] is False


def test_unresponsive_button_shows_no_change(screen, sandbox):
    text = screen.goto(sandbox.url("/account.html")).text
    result = screen.click_element(pick(text, "구독 일시정지"))
    assert "화면 변화: 없음" in result.text
    assert result.meta["screen_changed"] is False


def test_truncation_notice_over_60_elements(screen, sandbox):
    text = screen.goto(sandbox.url("/help.html")).text
    assert "개 중 60개만 표시" in text
    assert len(parse_elements(text)) == 60
    # 목록에서 잘린 '환불 규정'도 find_element로는 찾는다.
    found = screen.find_element("환불 규정").text
    assert "환불 규정" in found


def test_scroll_reveals_bottom_items(screen, sandbox):
    text = screen.goto(sandbox.url("/addons.html")).text
    assert "화면 밖 요소: 위 0개, 아래" in text
    with pytest.raises(LookupError):
        pick(text, "담기", context="추가 저장공간 1TB")
    text = screen.scroll("bottom").text
    assert "화면 변화: 있음" in text
    target = pick(text, "담기", context="추가 저장공간 1TB")
    screen.click_element(target)
    assert sandbox.state.snapshot()["cart"][0]["sku"] == "addon-30"


def test_collapsed_menu_icon_button(screen, sandbox):
    text = screen.goto(sandbox.url("/index.html")).text
    with pytest.raises(LookupError):
        pick(text, "주문 내역")
    opened = screen.click_element(pick(text, "아이콘:i-menu")).text
    assert "(펼침)" in opened
    screen.click_element(pick(opened, "주문 내역"))
    assert "ORD-2026-1207" in screen.read_text().text


def test_find_element_in_shadow_dom(screen, sandbox):
    text = screen.goto(sandbox.url("/index.html")).text
    assert "쿠폰 받기" not in text  # shadow DOM 안이라 observe 목록에는 없다
    found = screen.find_element("쿠폰 받기").text
    assert "shadow DOM" in found
    screen.click_element(pick(found, "쿠폰 받기"))
    assert "FIRSTMONTH" in sandbox.state.snapshot()["claimed_coupons"]


def test_find_element_in_iframe(screen, sandbox):
    screen.goto(sandbox.url("/help.html"))
    found = screen.find_element("상담원 연결").text
    assert "iframe" in found
    screen.click_element(pick(found, "상담원 연결"))
    assert sandbox.state.snapshot()["chat_requested"] is True


def test_payment_click_requires_human(screen, sandbox):
    sandbox.state.reset({"cart": [{"sku": "basic"}]})
    text = screen.goto(sandbox.url("/cart.html")).text
    with pytest.raises(ApprovalRequired) as info:
        screen.click_element(pick(text, "결제하기"))
    assert info.value.decision.category == "payment"
    assert info.value.decision.approvable is False
    state = sandbox.state.snapshot()
    assert not any(v.startswith("/checkout") for v in state["visits"])


def test_delete_and_send_require_human(screen, sandbox):
    sandbox.state.reset({"cart": [{"sku": "pro"}]})
    text = screen.goto(sandbox.url("/cart.html")).text
    with pytest.raises(ApprovalRequired) as info:
        screen.click_element(pick(text, "삭제", context="Pro"))
    assert info.value.decision.category == "delete" and info.value.decision.approvable
    assert sandbox.state.snapshot()["cart"]  # 삭제되지 않음
    screen.goto(sandbox.url("/help.html"))
    found = screen.find_element("문의 전송").text
    with pytest.raises(ApprovalRequired) as info:
        screen.click_element(pick(found, "문의 전송"))
    assert info.value.decision.category == "send"


def test_card_number_typing_requires_human(screen, sandbox):
    screen.page.goto(sandbox.url("/checkout.html"))  # 가드를 거치지 않고 결제 화면을 연 상황을 가정
    text = screen.observe().text
    with pytest.raises(ApprovalRequired):
        screen.type_text(pick(text, "카드 번호"), "1234-5678-0000-0000")


def test_goto_outside_allowlist_is_refused(screen, sandbox):
    screen.goto(sandbox.url("/index.html"))
    with pytest.raises(ToolError, match="허용되지 않은 주소"):
        screen.goto("http://evil.example.com/")


def test_direct_checkout_url_requires_human(screen, sandbox):
    with pytest.raises(ApprovalRequired):
        screen.goto(sandbox.url("/checkout.html"))


def test_type_text_and_save_settings(screen, sandbox):
    text = screen.goto(sandbox.url("/account.html")).text
    text = screen.type_text(pick(text, "알림 이메일"), "alerts@example.com").text
    assert "value='alerts@example.com'" in text
    screen.click_element(pick(text, "저장"))
    assert sandbox.state.snapshot()["settings"]["email"] == "alerts@example.com"


def test_stale_number_is_an_error(screen, sandbox):
    text = screen.goto(sandbox.url("/plans.html")).text
    with pytest.raises(ToolError):
        screen.click_element(999)
    assert pick(text, "장바구니 담기", context="Pro")


def test_set_of_mark_screenshot(screen, sandbox):
    screen.goto(sandbox.url("/plans.html"))
    png = screen.screenshot_som()
    assert png[:8] == b"\x89PNG\r\n\x1a\n" and len(png) > 10_000
