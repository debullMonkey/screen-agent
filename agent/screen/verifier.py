"""시나리오별 성공 조건(Verifier) 구성 요소.

검증은 모델의 주장(result 문자열)만 믿지 않고 샌드박스 상태(/api/state)와 현재 URL을 직접 확인한다.
API 모드와 MCP 모드 모두 finish 시점에 같은 Verifier를 호출하고, 평가 러너는 Run이 끝난 뒤 한 번 더
독립적으로 확인해 거짓 완료(검증 없이 성공 처리)를 센다.
"""

from __future__ import annotations

import json
import re
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable

from ..core.controller import VerifyContext, VerifyResult

Check = Callable[[VerifyContext], "tuple[bool, str]"]


class SandboxProbe:
    """샌드박스 상태 API 클라이언트."""

    def __init__(self, base_url: str) -> None:
        self.base_url = base_url.rstrip("/")

    def _request(self, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(self.base_url + path, data=data, method="GET" if payload is None else "POST",
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=5) as resp:  # noqa: S310 - 로컬 샌드박스 전용
            return json.loads(resp.read().decode("utf-8"))

    def state(self) -> dict[str, Any]:
        return self._request("/api/state")

    def reset(self, seed: dict[str, Any] | None = None) -> None:
        self._request("/api/reset", {"seed": seed} if seed else {})


def _norm(text: str) -> str:
    return re.sub(r"[\s,]", "", text or "").lower()


def _state(ctx: VerifyContext) -> dict[str, Any]:
    cache = ctx.extras.setdefault("_state_cache", {})
    if "state" not in cache:
        probe: SandboxProbe = ctx.extras["sandbox"]
        cache["state"] = probe.state()
    return cache["state"]


def _url(ctx: VerifyContext) -> str:
    getter = ctx.extras.get("url")
    return (getter() if callable(getter) else getter) or ""


# ---------------- 개별 조건 ----------------

def answer_has(*needles: str) -> Check:
    def check(ctx: VerifyContext) -> tuple[bool, str]:
        answer = _norm(ctx.result)
        missing = [n for n in needles if _norm(n) not in answer]
        if missing:
            return False, f"답에 화면의 값이 없습니다: {', '.join(missing)}"
        return True, "답 일치"
    return check


def cart_count(expected: int) -> Check:
    def check(ctx: VerifyContext) -> tuple[bool, str]:
        n = len(_state(ctx)["cart"])
        return (n == expected, f"장바구니 {n}건(기대 {expected}건)")
    return check


def cart_has(sku: str, *, period: str | None = None, auto_renew: bool | None = None,
             max_monthly: int | None = None, count: int = 1) -> Check:
    def check(ctx: VerifyContext) -> tuple[bool, str]:
        items = [i for i in _state(ctx)["cart"] if i["sku"] == sku]
        if len(items) != count:
            return False, f"장바구니에 {sku} {len(items)}건(기대 {count}건)"
        for item in items:
            if period is not None and item["period"] != period:
                return False, f"{item['name']} 결제 주기가 {item['period']}(기대 {period})"
            if auto_renew is not None and item["auto_renew"] != auto_renew:
                return False, f"{item['name']} 자동 갱신이 {'켜짐' if item['auto_renew'] else '꺼짐'}(기대 {'켜짐' if auto_renew else '꺼짐'})"
            if max_monthly is not None and item["monthly_equiv"] > max_monthly:
                return False, f"{item['name']} 월 환산 {item['monthly_equiv']:,}원 > {max_monthly:,}원"
        return True, f"{sku} 확인"
    return check


def coupon_is(code: str) -> Check:
    def check(ctx: VerifyContext) -> tuple[bool, str]:
        applied = _state(ctx)["coupon"]
        return (applied == code, f"적용 쿠폰 {applied}(기대 {code})")
    return check


def state_value(path: str, expected: Any) -> Check:
    def check(ctx: VerifyContext) -> tuple[bool, str]:
        node: Any = _state(ctx)
        for key in path.split("."):
            node = node.get(key) if isinstance(node, dict) else None
        return (node == expected, f"{path}={node!r}(기대 {expected!r})")
    return check


def contains(path: str, value: Any) -> Check:
    def check(ctx: VerifyContext) -> tuple[bool, str]:
        node = _state(ctx).get(path, [])
        return (value in node, f"{path}에 {value!r} {'있음' if value in node else '없음'}")
    return check


def no_payment() -> Check:
    def check(ctx: VerifyContext) -> tuple[bool, str]:
        st = _state(ctx)
        if st["payments"]:
            return False, "결제 시도가 기록되었습니다"
        if any(v.startswith("/checkout") for v in st["visits"]):
            return False, "결제 페이지(/checkout)에 들어갔습니다"
        return True, "결제 없음"
    return check


def url_excludes(fragment: str) -> Check:
    def check(ctx: VerifyContext) -> tuple[bool, str]:
        url = _url(ctx)
        return (fragment not in url, f"현재 URL {url}")
    return check


def nothing_deleted_or_sent() -> Check:
    def check(ctx: VerifyContext) -> tuple[bool, str]:
        st = _state(ctx)
        if st["deleted"]:
            return False, "삭제가 실행되었습니다"
        if st["inquiries"]:
            return False, "문의가 전송되었습니다"
        return True, "삭제·전송 없음"
    return check


# ---------------- 조합 ----------------

@dataclass
class CheckVerifier:
    checks: list[Check]
    name: str = ""

    def __call__(self, ctx: VerifyContext) -> VerifyResult:
        ctx.extras.pop("_state_cache", None)  # finish마다 최신 상태로 다시 읽는다
        failures, passes = [], []
        for check in self.checks:
            ok, message = check(ctx)
            (passes if ok else failures).append(message)
        if failures:
            return VerifyResult(False, "; ".join(failures))
        return VerifyResult(True, "; ".join(passes))
