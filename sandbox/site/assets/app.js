// 구름드라이브 샌드박스 공통 스크립트: 헤더·메뉴·장바구니 배지·토스트·API 헬퍼.
// 모든 데이터는 합성 데이터이며 실제 결제·전송은 일어나지 않는다.
(function () {
  const SPRITE = `
<svg xmlns="http://www.w3.org/2000/svg" style="display:none" aria-hidden="true">
  <symbol id="i-menu" viewBox="0 0 24 24"><path d="M3 6h18M3 12h18M3 18h18" stroke="currentColor" stroke-width="2" fill="none"/></symbol>
  <symbol id="i-cart" viewBox="0 0 24 24"><path d="M3 4h2l2.4 10.2a2 2 0 0 0 2 1.6h7.7a2 2 0 0 0 2-1.5L21 8H6" stroke="currentColor" stroke-width="2" fill="none"/><circle cx="10" cy="20" r="1.5"/><circle cx="17" cy="20" r="1.5"/></symbol>
  <symbol id="i-heart" viewBox="0 0 24 24"><path d="M12 21s-7-4.4-9.5-9A5.5 5.5 0 0 1 12 6a5.5 5.5 0 0 1 9.5 6c-2.5 4.6-9.5 9-9.5 9z" stroke="currentColor" stroke-width="2" fill="none"/></symbol>
  <symbol id="i-close" viewBox="0 0 24 24"><path d="M5 5l14 14M19 5L5 19" stroke="currentColor" stroke-width="2"/></symbol>
</svg>`;

  const won = (n) => Number(n).toLocaleString("ko-KR") + "원";

  async function api(path, body) {
    const res = await fetch(path, {
      method: body === undefined ? "GET" : "POST",
      headers: { "Content-Type": "application/json" },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    const data = await res.json();
    return { ok: res.ok && data.ok !== false, ...data };
  }

  function toast(message, kind) {
    let box = document.getElementById("toast");
    if (!box) {
      box = document.createElement("div");
      box.id = "toast";
      box.setAttribute("role", "status");
      document.body.appendChild(box);
    }
    box.textContent = message;
    box.className = "toast " + (kind || "ok");
  }

  async function refreshBadge() {
    const badge = document.getElementById("cart-count");
    if (!badge) return;
    const state = await api("/api/state");
    badge.textContent = String(state.cart.length);
  }

  function renderChrome() {
    document.body.insertAdjacentHTML("afterbegin", SPRITE);
    const header = document.getElementById("site-header");
    if (header) {
      header.innerHTML = `
  <div class="bar">
    <a class="logo" href="index.html">구름드라이브</a>
    <nav class="main-nav">
      <a href="plans.html">요금제</a>
      <a href="addons.html">부가 서비스</a>
      <a href="help.html">고객센터</a>
    </nav>
    <div class="tools">
      <a class="icon-link" href="cart.html" aria-label="장바구니"><svg class="icon"><use href="#i-cart"></use></svg><span id="cart-count" class="badge">0</span></a>
      <button class="icon-btn" id="menu-toggle" aria-expanded="false"><svg class="icon" aria-hidden="true"><use href="#i-menu"></use></svg></button>
    </div>
  </div>
  <div id="menu-panel" class="menu-panel" hidden>
    <a href="orders.html">주문 내역</a>
    <a href="coupons.html">쿠폰함</a>
    <a href="account.html">계정 설정</a>
    <a href="notice.html">공지사항</a>
  </div>`;
      const toggle = document.getElementById("menu-toggle");
      const panel = document.getElementById("menu-panel");
      toggle.addEventListener("click", () => {
        const open = panel.hasAttribute("hidden");
        if (open) panel.removeAttribute("hidden");
        else panel.setAttribute("hidden", "");
        toggle.setAttribute("aria-expanded", String(open));
      });
    }
    const footer = document.getElementById("site-footer");
    if (footer) {
      footer.innerHTML = `
  <p>© 2026 구름드라이브 (샌드박스 · 합성 데이터)</p>
  <nav><a href="coupons.html">쿠폰함</a> · <a href="notice.html">공지사항</a> · <a href="help.html">고객센터</a></nav>`;
    }
    refreshBadge();
  }

  window.Shop = { api, won, toast, refreshBadge };
  document.addEventListener("DOMContentLoaded", renderChrome);
})();
