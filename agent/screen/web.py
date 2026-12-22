"""Playwright 기반 웹 화면 제어 (번호 방식).

모델은 요소 번호만 고르고, 요소 찾기·라벨 만들기·화면 변화 판정은 서버가 맡는다.
- observe: 화면 안에 보이는 상호작용 요소를 최대 60개까지 `[번호] 종류 '라벨' @소속`으로 반환
- 모든 행동은 실행 전후 상태 해시를 비교해 "화면 변화: 있음/없음"과 새 observe 결과를 돌려준다
- find_element: iframe·shadow DOM까지 개수 제한 없이 설명으로 검색
- 위험 행동(결제·삭제·전송)과 허용 목록 밖 주소는 가드가 실행 전에 막는다

Playwright sync 객체는 만든 스레드에서만 쓸 수 있다. 다른 스레드에서 쓰려면 단일 스레드 실행기로 감싼다.
"""

from __future__ import annotations

import hashlib
import io
import itertools
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urljoin

from ..core.guard import ApprovalRequired, ElementFacts, Guard
from ..core.tools import ToolError, ToolResult

DOM_JS = (Path(__file__).with_name("dom.js")).read_text(encoding="utf-8")
FACT_KEYS = ("role", "label", "href", "input_type", "autocomplete", "name", "form_action", "form_id",
             "form_submit_label", "context", "visible_text", "form_submit_text", "page_url")
TEXT_ROLES = {"textbox", "select", "combobox", "searchbox"}
# 화면 밖 요소에 행동하기 전에 가운데로 스크롤한다. Playwright 기본 스크롤은 요소를 화면 가장자리에 붙여
# 바로 다음 입력란·버튼이 관찰에서 빠지므로(폼 입력 흐름이 끊김) 주변이 함께 보이게 한다.
CENTER_JS = """el => {
  const r = el.getBoundingClientRect();
  const h = window.innerHeight || document.documentElement.clientHeight;
  if (r.top >= 0 && r.bottom <= h) return false;
  el.scrollIntoView({block: "center", inline: "nearest", behavior: "instant"});
  return true;
}"""


@dataclass
class ElementRef:
    id: int
    attr: str  # data-sa-id 속성값(세대 접두사 포함)
    frame: Any  # playwright Frame
    role: str
    label: str
    context: str = ""
    in_shadow: bool = False
    frame_title: str = ""


@dataclass
class Observation:
    text: str
    url: str
    title: str
    items: list[dict[str, Any]] = field(default_factory=list)
    total: int = 0
    truncated: bool = False


def _line(item: dict[str, Any]) -> str:
    label = item.get("label") or "(라벨 없음)"
    parts = [f"[{item['id']}] {item['role']} '{label}'"]
    if "checked" in item:
        parts.append("(checked)" if item["checked"] else "(unchecked)")
    if item.get("role") in TEXT_ROLES:
        parts.append(f"value='{item.get('value', '')}'")
    if "expanded" in item:
        parts.append("(펼침)" if item["expanded"] else "(접힘)")
    if item.get("disabled"):
        parts.append("(disabled)")
    ctx = item.get("context")
    if ctx and ctx != label:
        parts.append(f"@{ctx}")
    return " ".join(parts)


class WebScreen:
    def __init__(
        self,
        *,
        guard: Guard | None = None,
        headless: bool = True,
        viewport: tuple[int, int] = (1280, 800),
        max_elements: int = 60,
        browser: Any = None,
        slow_mo: int = 0,
    ) -> None:
        self.guard = guard or Guard()
        self.headless = headless
        self.viewport = viewport
        self.max_elements = max_elements
        self.slow_mo = slow_mo
        self._external_browser = browser
        self._pw = None
        self._browser = browser
        self._context = None
        self._page = None
        self._refs: dict[int, ElementRef] = {}
        self._last_items: list[dict[str, Any]] = []
        self._epoch = itertools.count(1)
        self._prefix = "e0-"
        self._next_id = 1
        self._inflight = 0
        self.blocked_urls: list[str] = []
        self._watched: set[Any] = set()  # 리다이렉트 감시가 붙은 페이지
        self._main_blocked = False  # 현재 행동 중 본 탭의 이동이 막혔는지
        self._popup_url: str | None = None  # 새 창 대신 본 탭에서 열 주소

    # ---------------- 수명 ----------------
    def start(self) -> "WebScreen":
        if self._page is not None:
            return self
        if self._browser is None:
            from playwright.sync_api import sync_playwright

            self._pw = sync_playwright().start()
            self._browser = self._pw.chromium.launch(headless=self.headless, slow_mo=self.slow_mo)
        self._context = self._browser.new_context(
            viewport={"width": self.viewport[0], "height": self.viewport[1]}, locale="ko-KR")
        self._context.route("**/*", self._route)
        page = self._context.new_page()
        page.on("dialog", lambda dialog: dialog.dismiss())  # confirm 창은 항상 취소(안전한 쪽)
        page.on("request", self._on_request)
        page.on("requestfinished", self._on_request_done)
        page.on("requestfailed", self._on_request_done)
        self._page = page
        self._watch_redirects(page)
        return self

    def close(self) -> None:
        try:
            if self._context is not None:
                self._context.close()
            if self._browser is not None and self._external_browser is None:
                self._browser.close()
            if self._pw is not None:
                self._pw.stop()
        finally:
            self._page = self._context = None
            self._watched.clear()
            if self._external_browser is None:
                self._browser = None
            self._pw = None

    def __enter__(self) -> "WebScreen":
        return self.start()

    def __exit__(self, *exc: Any) -> None:
        self.close()

    @property
    def page(self) -> Any:
        if self._page is None:
            self.start()
        return self._page

    def current_url(self) -> str | None:
        return self._page.url if self._page is not None else None

    def pump(self) -> None:
        """툴 호출이 없는 동안 브라우저 이벤트를 처리한다.

        모든 요청이 _route를 거치므로, 이것을 부르지 않으면 사람이 창에서 직접 누른 이동이 다음 툴 호출까지 멈춘다.
        """
        if self._page is None or self._page.is_closed():
            return
        self._page.wait_for_timeout(50)
        if self._popup_url:  # 사람이 새 창 링크를 누른 경우. 행동 주체가 사람이라 결제 주소도 막지 않는다
            url, self._popup_url = self._popup_url, None
            for page in list(self._context.pages):
                if page is not self._page:
                    page.close()
            if self.guard.is_allowed_url(url):
                self._page.goto(url, wait_until="domcontentloaded", timeout=15000)

    # ---------------- 네트워크 ----------------
    def _route(self, route: Any) -> None:
        request = route.request
        if request.is_navigation_request():
            if not self.guard.is_allowed_url(request.url):
                self.blocked_urls.append(request.url)
                route.abort("blockedbyclient")
                return
            try:
                self._watch_redirects(request.frame.page)
            except Exception:  # noqa: BLE001
                # 새 창의 첫 요청에는 아직 감시를 붙일 수 없다. 새 창은 열지 않고, GET이면 본 탭에서 이어서 연다.
                if request.method == "GET":
                    self._popup_url = request.url
                else:
                    self.blocked_urls.append(request.url)
                route.abort("blockedbyclient")
                return
        route.continue_()

    def _watch_redirects(self, page: Any) -> None:
        """서버 리다이렉트도 요청을 보내기 전에 막는다.

        Playwright의 route는 리다이렉트된 요청을 부르지 않는다(첫 주소만 검사됨). 그래서 CDP Fetch로
        문서 요청을 홉마다 다시 검사한다. Chromium 전용이다.
        """
        if page in self._watched:
            return
        cdp = self._context.new_cdp_session(page)
        main_frame_id = cdp.send("Page.getFrameTree")["frameTree"]["frame"]["id"] if page is self._page else None

        def paused(event: dict[str, Any]) -> None:
            url = event["request"]["url"]
            try:
                if self.guard.is_allowed_url(url):
                    cdp.send("Fetch.continueRequest", {"requestId": event["requestId"]})
                else:
                    self.blocked_urls.append(url)
                    if event.get("frameId") == main_frame_id:
                        self._main_blocked = True
                    cdp.send("Fetch.failRequest", {"requestId": event["requestId"], "errorReason": "BlockedByClient"})
            except Exception:  # noqa: BLE001 - 페이지가 닫히는 중이면 요청도 사라진다
                pass

        cdp.on("Fetch.requestPaused", paused)
        cdp.send("Fetch.enable", {"patterns": [{"urlPattern": "*", "resourceType": "Document"}]})
        self._watched.add(page)

    def _on_request(self, _request: Any) -> None:
        self._inflight += 1

    def _on_request_done(self, _request: Any) -> None:
        self._inflight = max(0, self._inflight - 1)

    def _settle(self, quiet_ms: int = 150, max_ms: int = 4000) -> None:
        page = self.page
        try:
            page.wait_for_load_state("domcontentloaded", timeout=max_ms)
        except Exception:  # noqa: BLE001 - 느린 페이지도 관찰은 진행한다
            pass
        deadline = time.monotonic() + max_ms / 1000
        quiet_since: float | None = None
        while time.monotonic() < deadline:
            if self._inflight <= 0:
                quiet_since = quiet_since or time.monotonic()
                if (time.monotonic() - quiet_since) * 1000 >= quiet_ms:
                    break
            else:
                quiet_since = None
            page.wait_for_timeout(40)

    # ---------------- 관찰 ----------------
    def state_hash(self) -> str:
        try:
            raw = self.page.evaluate(DOM_JS, {"mode": "hash", "prefix": self._prefix})
        except Exception:  # noqa: BLE001 - 이동 중이면 URL만으로 판단
            raw = self.page.url
        return hashlib.sha256(str(raw).encode("utf-8")).hexdigest()[:16]

    def observe(self) -> Observation:
        self._prefix = f"e{next(self._epoch)}-"
        data = self.page.evaluate(DOM_JS, {"mode": "observe", "startId": 1, "prefix": self._prefix})
        items = data["items"]
        shown = items[: self.max_elements]
        main = self.page.main_frame
        self._refs = {}
        for it in items:
            self._refs[it["id"]] = ElementRef(it["id"], self._prefix + str(it["id"]), main, it["role"], it.get("label", ""),
                                              it.get("context", ""))
        self._next_id = (items[-1]["id"] + 1) if items else 1
        self._last_items = shown
        scroll = data["scroll"]
        lines = [f"URL: {data['url']}", f"제목: {data['title']}"]
        if data.get("headings"):
            lines.append("헤딩: " + " · ".join(data["headings"]))
        lines.append(f"스크롤: {scroll['y']} / {max(scroll['height'] - scroll['viewport'], 0)}px (화면 높이 {scroll['viewport']}px)")
        if len(items) > len(shown):
            lines.append(f"요소 (전체 {len(items)}개 중 {len(shown)}개만 표시. 나머지는 scroll 또는 find_element로 찾으세요):")
        else:
            lines.append(f"요소 {len(items)}개:")
        lines.extend(_line(it) for it in shown)
        if data["above"] or data["below"]:
            lines.append(f"화면 밖 요소: 위 {data['above']}개, 아래 {data['below']}개 (scroll로 확인)")
        if self.blocked_urls:
            lines.append(f"차단한 이동: {self.blocked_urls[-1]} (허용 목록 밖)")
        return Observation("\n".join(lines), data["url"], data["title"], shown, len(items), len(items) > len(shown))

    def screenshot_som(self) -> bytes:
        """화면 스크린샷에 현재 번호를 그린 Set-of-Mark 이미지(PNG)."""
        from PIL import Image, ImageDraw

        png = self.page.screenshot(type="png")
        image = Image.open(io.BytesIO(png)).convert("RGB")
        draw = ImageDraw.Draw(image)
        for it in self._last_items:
            r = it["rect"]
            x0, y0 = max(r["x"], 0), max(r["y"], 0)
            draw.rectangle([x0, y0, x0 + r["w"], y0 + r["h"]], outline=(230, 30, 30), width=2)
            tag = str(it["id"])
            draw.rectangle([x0, y0, x0 + 8 * len(tag) + 6, y0 + 14], fill=(230, 30, 30))
            draw.text((x0 + 3, y0 + 1), tag, fill=(255, 255, 255))
        out = io.BytesIO()
        image.save(out, format="PNG")
        return out.getvalue()

    # ---------------- 요소 조회 ----------------
    def _ref(self, element: int) -> ElementRef:
        ref = self._refs.get(int(element))
        if ref is None:
            raise ToolError(f"[{element}] 번호가 현재 화면 목록에 없습니다. 가장 최근 observe 결과의 번호를 쓰세요.")
        return ref

    def _locator(self, ref: ElementRef) -> Any:
        loc = ref.frame.locator(f'[data-sa-id="{ref.attr}"]')
        if loc.count() == 0:
            raise ToolError(f"[{ref.id}] 요소가 더 이상 화면에 없습니다(화면이 바뀜). observe로 번호를 다시 확인하세요.")
        return loc.first

    def _bring_into_view(self, loc: Any) -> str:
        """요소가 화면 밖이면 가운데로 스크롤하고 설명 꼬리말을 돌려준다(행동 전 화면 변화 판정에서는 제외)."""
        try:
            moved = bool(loc.evaluate(CENTER_JS))
        except Exception:  # noqa: BLE001 - 스크롤 실패 시 Playwright 기본 동작에 맡긴다
            return ""
        return " (화면 밖 요소라 먼저 화면 가운데로 스크롤)" if moved else ""

    def element_facts(self, ref: ElementRef) -> ElementFacts:
        data = ref.frame.evaluate(DOM_JS, {"mode": "facts", "saId": ref.attr, "prefix": self._prefix})
        if not data:
            raise ToolError(f"[{ref.id}] 요소 정보를 읽지 못했습니다. observe로 다시 확인하세요.")
        return ElementFacts(**{k: data.get(k) for k in FACT_KEYS})

    # ---------------- 행동 ----------------
    def _open_popup_here(self) -> None:
        """새 창으로 열리려던 주소를 본 탭에서 연다. 결제 주소면 goto와 똑같이 멈춘다."""
        url, self._popup_url = self._popup_url, None
        for page in list(self._context.pages):
            if page is not self._page:
                page.close()
        decision = self.guard.check_navigation(url or "")
        if not decision.allowed:
            self.observe()
            if decision.category:
                raise ApprovalRequired(decision)
            raise ToolError(decision.reason)
        self.page.goto(url, wait_until="domcontentloaded", timeout=15000)

    def _leave_blocked_page(self, url_before: str) -> None:
        """본 탭의 이동이 막히면 브라우저 오류 화면이 남는다. 오류 화면이 뜨기를 기다렸다가 원래 주소로 돌아간다."""
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline and not self.page.url.startswith("chrome-error:"):
            self.page.wait_for_timeout(40)
        if self.page.url.startswith("chrome-error:"):
            back = url_before if self.guard.is_allowed_url(url_before) else "about:blank"
            self.page.goto(back, wait_until="domcontentloaded", timeout=15000)
            self._settle()
        self.observe()  # 번호를 새 화면 기준으로 다시 매긴다

    def _act(self, description: str, action: Callable[[], None]) -> ToolResult:
        before = self.state_hash()
        url_before = self.page.url
        self._main_blocked = False
        self._popup_url = None
        try:
            action()
            self._settle()
            if self._popup_url:
                self._open_popup_here()
        except (ToolError, ApprovalRequired):
            raise
        except Exception as exc:  # noqa: BLE001 - Playwright 오류를 모델이 읽을 수 있는 문장으로
            message = str(exc).splitlines()[0][:300]
            if "ERR_BLOCKED_BY_CLIENT" in message or self._main_blocked:
                self._leave_blocked_page(url_before)
                raise ToolError(f"허용 목록 밖 주소로의 이동을 막았습니다: {self.blocked_urls[-1] if self.blocked_urls else ''}") from exc
            raise ToolError(f"행동 실패: {message}") from exc
        self._settle()
        if self._main_blocked or self.page.url.startswith("chrome-error:"):
            self._leave_blocked_page(url_before)
            raise ToolError(f"허용 목록 밖 주소로의 이동을 막았습니다: {self.blocked_urls[-1] if self.blocked_urls else ''} "
                            "이전 화면으로 돌아왔으니 observe로 번호를 다시 확인하세요.")
        after = self.state_hash()
        changed = before != after
        observation = self.observe()
        moved = f" (주소 이동: {url_before} → {self.page.url})" if self.page.url != url_before else ""
        text = f"{description}\n화면 변화: {'있음' if changed else '없음'}{moved}\n\n{observation.text}"
        return ToolResult(text, meta={"screen_changed": changed, "url": self.page.url, "state_hash": after})

    def goto(self, url: str) -> ToolResult:
        target = urljoin(self.page.url, url) if self._page is not None and self.page.url.startswith("http") else url
        decision = self.guard.check_navigation(target)
        if not decision.allowed:
            if decision.category:
                raise ApprovalRequired(decision)
            raise ToolError(decision.reason)
        return self._act(f"{target}로 이동", lambda: self.page.goto(target, wait_until="domcontentloaded", timeout=15000))

    def click_element(self, element: int) -> ToolResult:
        ref = self._ref(element)
        loc = self._locator(ref)
        facts = self.element_facts(ref)
        decision = self.guard.check_click(facts)
        if not decision.allowed:
            if decision.category:
                raise ApprovalRequired(decision)
            raise ToolError(decision.reason)
        where = f" @{facts.context}" if facts.context else ""
        scrolled = self._bring_into_view(loc)
        return self._act(f"[{element}] {facts.role} '{facts.label}'{where} 클릭{scrolled}", lambda: loc.click(timeout=5000))

    def type_text(self, element: int, text: str, submit: bool = False) -> ToolResult:
        ref = self._ref(element)
        loc = self._locator(ref)
        facts = self.element_facts(ref)
        if facts.role not in TEXT_ROLES:
            raise ToolError(f"[{element}]은 입력란이 아닙니다({facts.role} '{facts.label}'). 입력란 번호를 고르세요.")
        decision = self.guard.check_type(facts, submit)
        if not decision.allowed:
            if decision.category:
                raise ApprovalRequired(decision)
            raise ToolError(decision.reason)

        def run() -> None:
            if facts.role == "select":
                loc.select_option(label=text, timeout=5000)
            else:
                loc.fill(text, timeout=5000)
            if submit:
                loc.press("Enter")

        suffix = " 후 Enter" if submit else ""
        scrolled = self._bring_into_view(loc)
        return self._act(f"[{element}] '{facts.label}'에 '{text}' 입력{suffix}{scrolled}", run)

    def scroll(self, direction: str = "down") -> ToolResult:
        scripts = {
            "down": "window.scrollBy(0, Math.round(innerHeight * 0.8))",
            "up": "window.scrollBy(0, -Math.round(innerHeight * 0.8))",
            "top": "window.scrollTo(0, 0)",
            "bottom": "window.scrollTo(0, document.documentElement.scrollHeight)",
        }
        if direction not in scripts:
            raise ToolError("direction은 down, up, top, bottom 중 하나입니다.")
        return self._act(f"스크롤 {direction}", lambda: self.page.evaluate(scripts[direction]))

    def read_text(self, element: int | None = None) -> ToolResult:
        if element is not None:
            ref = self._ref(element)
            text = self._locator(ref).inner_text(timeout=5000)
            head = f"[{element}] '{ref.label}' 텍스트:"
        else:
            text = self.page.evaluate("document.body ? document.body.innerText : ''")
            head = f"페이지 텍스트 ({self.page.url}):"
        text = re.sub(r"\n\s*\n+", "\n", text or "").strip()
        return ToolResult(f"{head}\n{text}", meta={"url": self.page.url})

    def find_element(self, description: str) -> ToolResult:
        if not description.strip():
            raise ToolError("찾을 요소의 설명을 적으세요(예: '쿠폰 받기 버튼').")
        found: list[tuple[int, dict[str, Any], Any, str]] = []
        total = 0
        for index, frame in enumerate(self.page.frames):
            try:
                data = frame.evaluate(DOM_JS, {"mode": "find", "query": description, "startId": self._next_id,
                                               "prefix": self._prefix})
            except Exception:  # noqa: BLE001 - 이동 중인 iframe은 건너뛴다
                continue
            total += data["total"]
            frame_title = "" if index == 0 else (frame.name or frame.url.rsplit("/", 1)[-1])
            for item in data["items"]:
                found.append((item["score"], item, frame, frame_title))
                self._next_id = max(self._next_id, item["id"] + 1)
        found.sort(key=lambda x: -x[0])
        if not found:
            return ToolResult(f"'{description}'와 맞는 요소를 찾지 못했습니다(iframe·shadow DOM 포함 전체 검색). "
                              "대상이 이 페이지에 없을 수 있습니다. 다른 페이지를 보거나 ask_user로 확인하세요.")
        exact = [f for f in found if f[0] >= 10]  # 설명 전체가 라벨·소속에 들어 있는 후보
        if exact:
            found = exact
            header = f"'{description}' 검색 결과 {min(len(found), 8)}개 (iframe·shadow DOM 포함 전체 검색):"
        else:
            header = (f"'{description}'와 정확히 맞는 요소는 없고, 단어가 일부 겹치는 후보 {min(len(found), 8)}개입니다 "
                      f"(전체 후보 {total}개). 원하는 대상이 아니면 이 페이지에 없는 것입니다:")
        lines = [header]
        for _score, item, frame, frame_title in found[:8]:
            self._refs[item["id"]] = ElementRef(item["id"], self._prefix + str(item["id"]), frame, item["role"],
                                                item.get("label", ""), item.get("context", ""),
                                                bool(item.get("inShadow")), frame_title)
            where = []
            if item.get("inShadow"):
                where.append("shadow DOM")
            if frame_title:
                where.append(f"iframe: {frame_title}")
            where.append("화면 안" if item.get("inViewport") else ("화면 위쪽" if item.get("above") else "화면 아래쪽"))
            lines.append(_line(item) + f" ({', '.join(where)})")
        lines.append("이 번호로 click_element / type_text를 바로 쓸 수 있습니다(화면 밖이면 자동으로 스크롤).")
        return ToolResult("\n".join(lines), meta={"url": self.page.url})
