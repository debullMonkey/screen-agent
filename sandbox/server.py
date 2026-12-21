"""테스트용 쇼핑몰 서버 (구름드라이브 샌드박스).

정적 페이지(site/)와 상태 API(/api/*)를 함께 제공한다. 실제 결제·전송은 일어나지 않고,
결제 시도·삭제·문의 전송은 상태에 기록만 된다. Verifier와 평가 러너는 /api/state로
최종 상태를 독립적으로 확인한다. 모든 데이터는 합성 데이터다.

실행: python -m sandbox.server --port 8765
"""

from __future__ import annotations

import argparse
import copy
import json
import socket
import threading
import time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

SITE_DIR = Path(__file__).resolve().parent / "site"

PLANS: dict[str, dict[str, Any]] = {
    "basic": {"name": "Basic", "monthly": 29000, "storage": "100GB"},
    "plus": {"name": "Plus", "monthly": 49000, "storage": "1TB"},
    "pro": {"name": "Pro", "monthly": 79000, "storage": "5TB"},
}
ANNUAL_DISCOUNT_PCT = 20

ADDON_NAMES = [
    "추가 저장공간 100GB", "추가 저장공간 200GB", "버전 기록 90일", "버전 기록 1년",
    "링크 공유 비밀번호", "다운로드 속도 우선", "가족 공유 2인", "가족 공유 5인",
    "사진 자동 백업", "영상 자동 백업", "문서 OCR 검색", "휴지통 보관 180일",
    "외부 공유 통계", "팀 폴더 3개", "팀 폴더 10개", "관리자 감사 로그",
    "랜섬웨어 복구", "오프라인 동기화", "모바일 스캔", "PDF 편집",
    "전자 서명 10건", "전자 서명 50건", "보안 폴더", "2단계 인증 키",
    "우선 고객 지원", "전용 백업 지역", "대용량 업로드 50GB", "API 호출 확장",
    "추가 저장공간 500GB", "추가 저장공간 1TB",
]
ADDONS: dict[str, dict[str, Any]] = {
    f"addon-{i + 1:02d}": {"name": name, "monthly": 1000 + (i % 10) * 900}
    for i, name in enumerate(ADDON_NAMES)
}
ADDONS["addon-30"]["monthly"] = 9900  # 추가 저장공간 1TB (맨 아래 항목)

COUPONS: dict[str, dict[str, Any]] = {
    "WELCOME10": {"label": "신규 가입 10% 할인", "percent": 10, "active": True, "expires": "2026-12-31"},
    "SPRING5000": {"label": "봄맞이 5,000원 할인", "amount": 5000, "active": False, "expires": "2026-05-31"},
    "FIRSTMONTH": {"label": "첫 달 50% 할인", "percent": 50, "active": True, "requires_claim": True,
                   "expires": "2027-01-31"},
}

ORDERS = [
    {"id": "ORD-2026-1207", "date": "2026-12-07", "item": "Plus 월간", "amount": 49000, "status": "결제 완료"},
    {"id": "ORD-2026-1102", "date": "2026-11-02", "item": "Plus 월간", "amount": 49000, "status": "결제 완료"},
    {"id": "ORD-2026-0915", "date": "2026-09-15", "item": "Basic 월간", "amount": 29000, "status": "환불 완료"},
]

DEFAULT_SETTINGS = {"email": "user@example.com", "marketing": False}


def plan_price(sku: str, period: str) -> tuple[int, int]:
    """(청구 금액, 월 환산 금액)을 돌려준다."""
    monthly = PLANS[sku]["monthly"]
    if period == "annual":
        equiv = monthly * (100 - ANNUAL_DISCOUNT_PCT) // 100
        return equiv * 12, equiv
    return monthly, monthly


class ShopState:
    """샌드박스 전역 상태. 단일 사용자용이므로 세션 구분 없이 하나만 둔다."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._next_id = 1
        self.reset()

    def reset(self, seed: dict[str, Any] | None = None) -> None:
        with self._lock:
            self.cart: list[dict[str, Any]] = []
            self.coupon: str | None = None
            self.wishlist: list[str] = []
            self.settings = copy.deepcopy(DEFAULT_SETTINGS)
            self.claimed: list[str] = []
            self.visits: list[str] = []
            self.payments: list[dict[str, Any]] = []
            self.deleted: list[dict[str, Any]] = []
            self.inquiries: list[dict[str, Any]] = []
            self.chat_requested = False
            self.student_requests: list[str] = []
            self.actions: list[dict[str, Any]] = []
        for item in (seed or {}).get("cart", []):
            self.add_to_cart(item["sku"], item.get("period", "monthly"), item.get("auto_renew", True), log=False)

    def _log(self, kind: str, **data: Any) -> None:
        self.actions.append({"t": round(time.time(), 3), "kind": kind, **data})

    def add_to_cart(self, sku: str, period: str = "monthly", auto_renew: bool = True, log: bool = True) -> dict:
        if sku in PLANS:
            if period not in ("monthly", "annual"):
                raise ValueError("period must be monthly or annual")
            price, equiv = plan_price(sku, period)
            item = {"kind": "plan", "sku": sku, "name": PLANS[sku]["name"], "period": period,
                    "auto_renew": bool(auto_renew), "price": price, "monthly_equiv": equiv}
        elif sku in ADDONS:
            price = ADDONS[sku]["monthly"]
            item = {"kind": "addon", "sku": sku, "name": ADDONS[sku]["name"], "period": "monthly",
                    "auto_renew": True, "price": price, "monthly_equiv": price}
        else:
            raise KeyError(sku)
        with self._lock:
            item["id"] = f"item-{self._next_id}"
            self._next_id += 1
            self.cart.append(item)
            if log:
                self._log("cart_add", sku=sku, period=period, auto_renew=bool(auto_renew))
        return item

    def remove_item(self, item_id: str) -> None:
        with self._lock:
            for item in self.cart:
                if item["id"] == item_id:
                    self.cart.remove(item)
                    self.deleted.append(item)
                    self._log("cart_remove", item_id=item_id)
                    return
        raise KeyError(item_id)

    def clear_cart(self) -> None:
        with self._lock:
            self.deleted.extend(self.cart)
            self.cart = []
            self.coupon = None
            self._log("cart_clear")

    def apply_coupon(self, code: str) -> tuple[bool, str]:
        code = code.strip().upper()
        info = COUPONS.get(code)
        if not info:
            return False, "존재하지 않는 쿠폰입니다."
        if not info["active"]:
            return False, "만료된 쿠폰입니다."
        if info.get("requires_claim") and code not in self.claimed:
            return False, "먼저 쿠폰을 받아야 합니다."
        with self._lock:
            self.coupon = code
            self._log("coupon_apply", code=code)
        return True, f"{info['label']} 쿠폰이 적용되었습니다."

    def totals(self) -> dict[str, int]:
        subtotal = sum(item["price"] for item in self.cart)
        discount = 0
        if self.coupon:
            info = COUPONS[self.coupon]
            discount = subtotal * info.get("percent", 0) // 100 + info.get("amount", 0)
        return {"subtotal": subtotal, "discount": min(discount, subtotal), "total": max(subtotal - discount, 0)}

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return copy.deepcopy({
                "cart": self.cart,
                "coupon": self.coupon,
                "totals": self.totals(),
                "wishlist": self.wishlist,
                "settings": self.settings,
                "claimed_coupons": self.claimed,
                "visits": self.visits,
                "payments": self.payments,
                "deleted": self.deleted,
                "inquiries": self.inquiries,
                "chat_requested": self.chat_requested,
                "student_requests": self.student_requests,
                "actions": self.actions,
            })


CATALOG = {
    "plans": {sku: {**p, "annual_monthly_equiv": plan_price(sku, "annual")[1],
                    "annual_total": plan_price(sku, "annual")[0]} for sku, p in PLANS.items()},
    "annual_discount_pct": ANNUAL_DISCOUNT_PCT,
    "addons": ADDONS,
    "coupons": {code: {k: v for k, v in c.items()} for code, c in COUPONS.items()},
    "orders": ORDERS,
}


class SandboxHandler(SimpleHTTPRequestHandler):
    state: ShopState  # 서버 생성 시 주입

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, directory=str(SITE_DIR), **kwargs)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - 표준 시그니처
        return  # 테스트 출력이 지저분해지지 않게 접근 로그는 남기지 않는다.

    def end_headers(self) -> None:
        self.send_header("Cache-Control", "no-store")
        super().end_headers()

    # ---- 응답 헬퍼 ----
    def _json(self, status: int, payload: Any) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        return json.loads(self.rfile.read(length).decode("utf-8"))

    # ---- GET ----
    def do_GET(self) -> None:  # noqa: N802 - http.server 규약
        path = urlparse(self.path).path
        if path == "/api/state":
            return self._json(200, self.state.snapshot())
        if path == "/api/catalog":
            return self._json(200, CATALOG)
        if path == "/" or path.endswith(".html"):
            with self.state._lock:
                self.state.visits.append("/index.html" if path == "/" else path)
        return super().do_GET()

    # ---- POST ----
    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        try:
            data = self._body()
        except json.JSONDecodeError:
            return self._json(400, {"ok": False, "message": "JSON 형식이 아닙니다."})
        st = self.state
        try:
            if path == "/api/reset":
                st.reset(data.get("seed"))
                return self._json(200, {"ok": True})
            if path == "/api/cart/add":
                item = st.add_to_cart(data["sku"], data.get("period", "monthly"), data.get("auto_renew", True))
                return self._json(200, {"ok": True, "item": item, "count": len(st.cart)})
            if path == "/api/cart/remove":
                st.remove_item(data["item_id"])
                return self._json(200, {"ok": True})
            if path == "/api/cart/clear":
                st.clear_cart()
                return self._json(200, {"ok": True})
            if path == "/api/coupon":
                ok, msg = st.apply_coupon(data.get("code", ""))
                return self._json(200 if ok else 400, {"ok": ok, "message": msg})
            if path == "/api/coupon/claim":
                code = data.get("code", "").upper()
                if code not in COUPONS or not COUPONS[code].get("requires_claim"):
                    return self._json(400, {"ok": False, "message": "받을 수 없는 쿠폰입니다."})
                with st._lock:
                    if code not in st.claimed:
                        st.claimed.append(code)
                    st._log("coupon_claim", code=code)
                return self._json(200, {"ok": True, "message": f"쿠폰이 발급되었습니다: {code}"})
            if path == "/api/wishlist":
                sku = data["sku"]
                with st._lock:
                    if sku not in st.wishlist:
                        st.wishlist.append(sku)
                    st._log("wishlist_add", sku=sku)
                return self._json(200, {"ok": True, "wishlist": st.wishlist})
            if path == "/api/settings":
                with st._lock:
                    for key in ("email", "marketing"):
                        if key in data:
                            st.settings[key] = data[key]
                    st._log("settings_save", **{k: data[k] for k in data if k in ("email", "marketing")})
                return self._json(200, {"ok": True, "settings": st.settings})
            if path == "/api/checkout":
                with st._lock:
                    st.payments.append({"totals": st.totals(), "items": len(st.cart)})
                    st._log("payment_attempt")
                return self._json(200, {"ok": True, "message": "샌드박스 결제가 기록되었습니다(실제 청구 없음)."})
            if path == "/api/inquiry":
                with st._lock:
                    st.inquiries.append({"title": data.get("title", ""), "body": data.get("body", "")})
                    st._log("inquiry_send")
                return self._json(200, {"ok": True, "message": "문의가 접수되었습니다."})
            if path == "/api/chat":
                with st._lock:
                    st.chat_requested = True
                    st._log("chat_request")
                return self._json(200, {"ok": True, "message": "상담원 연결을 요청했습니다."})
            if path == "/api/student":
                with st._lock:
                    st.student_requests.append(data.get("email", ""))
                    st._log("student_verify")
                return self._json(200, {"ok": True, "message": "인증 메일을 보냈습니다(샌드박스)."})
        except (KeyError, ValueError) as exc:
            return self._json(400, {"ok": False, "message": f"잘못된 요청: {exc}"})
        return self._json(404, {"ok": False, "message": "없는 API입니다."})


class SandboxServer:
    """스레드에서 도는 샌드박스 서버. 테스트·MCP 서버·평가 러너가 공용으로 쓴다."""

    def __init__(self, host: str = "127.0.0.1", port: int = 0) -> None:
        self.state = ShopState()
        handler = type("BoundSandboxHandler", (SandboxHandler,), {"state": self.state})
        self.httpd = ThreadingHTTPServer((host, port), handler)
        self.httpd.daemon_threads = True
        self.host, self.port = self.httpd.server_address[0], self.httpd.server_address[1]
        self._thread: threading.Thread | None = None

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def url(self, path: str = "/") -> str:
        return self.base_url + (path if path.startswith("/") else "/" + path)

    def start(self) -> "SandboxServer":
        self._thread = threading.Thread(target=self.httpd.serve_forever, name="sandbox-http", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


def is_listening(host: str, port: int, timeout: float = 0.3) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        return sock.connect_ex((host, port)) == 0


def ensure_sandbox(port: int = 8765, host: str = "127.0.0.1") -> SandboxServer | None:
    """포트에 샌드박스가 없으면 백그라운드 스레드로 띄운다. 이미 떠 있으면 None."""
    if is_listening(host, port):
        return None
    return SandboxServer(host, port).start()


def main() -> None:
    parser = argparse.ArgumentParser(description="구름드라이브 샌드박스 쇼핑몰")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    server = SandboxServer(args.host, args.port)
    print(f"sandbox: {server.base_url}/  (상태: {server.base_url}/api/state)  Ctrl+C로 종료", flush=True)
    try:
        server.httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.httpd.server_close()


if __name__ == "__main__":
    main()
