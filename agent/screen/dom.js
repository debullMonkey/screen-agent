// 화면 요소 수집 스크립트. Playwright가 page/frame.evaluate로 실행한다.
// mode: "observe" (현재 문서의 보이는 상호작용 요소, 일반 DOM만)
//       "find"    (shadow DOM까지 포함해 설명과 맞는 후보 검색, 개수 제한 없음)
//       "hash"    (화면 상태 해시용 요약)
//       "facts"   (data-sa-id 요소 하나의 가드 판단용 정보)
(args) => {
  // prefix: 화면 번호의 세대 표시(예: "e3-"). 오래된 번호가 새 요소와 겹치지 않게 속성값 앞에 붙인다.
  const { mode, startId, query, saId, prefix } = args;
  const SELECTOR = [
    "a[href]", "button", "input:not([type=hidden])", "select", "textarea", "summary",
    "[role=button]", "[role=link]", "[role=checkbox]", "[role=radio]", "[role=tab]", "[role=menuitem]",
    "[role=switch]", "[role=combobox]", "[contenteditable=''], [contenteditable=true]",
  ].join(",");

  const norm = (s) => (s || "").replace(/\s+/g, " ").trim();

  function roleOf(el) {
    const explicit = el.getAttribute("role");
    if (explicit) return explicit;
    const tag = el.tagName.toLowerCase();
    if (tag === "a") return "link";
    if (tag === "button") return el.type === "submit" && el.form ? "submit" : "button";
    if (tag === "select") return "select";
    if (tag === "textarea") return "textbox";
    if (tag === "summary") return "button";
    if (tag === "input") {
      const t = (el.type || "text").toLowerCase();
      if (t === "checkbox" || t === "radio") return t;
      if (t === "submit" || t === "button" || t === "reset" || t === "image") return t === "submit" ? "submit" : "button";
      return "textbox";
    }
    if (el.isContentEditable) return "textbox";
    return tag;
  }

  function labelOf(el) {
    const aria = el.getAttribute("aria-label");
    if (aria) return norm(aria);
    const by = el.getAttribute("aria-labelledby");
    if (by) {
      const t = by.split(/\s+/).map((id) => document.getElementById(id)).filter(Boolean).map((n) => n.innerText).join(" ");
      if (norm(t)) return norm(t);
    }
    const tag = el.tagName.toLowerCase();
    if (tag === "input" && ["submit", "button", "reset"].includes((el.type || "").toLowerCase()) && el.value) return norm(el.value);
    if (el.labels && el.labels.length) {
      const t = norm(Array.from(el.labels).map((l) => l.innerText).join(" "));
      if (t) return t;
    }
    if (tag !== "input" && tag !== "select" && tag !== "textarea") {
      const t = norm(el.innerText || el.textContent);
      if (t) return t.slice(0, 80);
    }
    const title = el.getAttribute("title");
    if (title) return norm(title);
    const ph = el.getAttribute("placeholder");
    if (ph) return norm(ph);
    const img = el.querySelector && el.querySelector("img[alt]");
    if (img && img.alt) return norm(img.alt);
    const svgTitle = el.querySelector && el.querySelector("svg title");
    if (svgTitle && norm(svgTitle.textContent)) return norm(svgTitle.textContent);
    const use = el.querySelector && el.querySelector("svg use");
    if (use) {
      const href = use.getAttribute("href") || use.getAttribute("xlink:href") || "";
      if (href) return "아이콘:" + href.replace(/^.*#/, "");
    }
    const name = el.getAttribute("name") || el.id;
    if (name) return "name=" + name;
    return "";
  }

  // aria-label과 상관없이 사람 눈에 보이는 글자 (가드가 라벨과 함께 검사한다)
  function visibleText(el) {
    const tag = el.tagName.toLowerCase();
    if (tag === "input") return ["submit", "button", "reset"].includes((el.type || "").toLowerCase()) ? norm(el.value) : "";
    if (tag === "select" || tag === "textarea") return "";
    return norm(el.innerText || el.textContent);
  }

  function contextOf(el) {
    // 요소가 속한 카드·섹션의 제목 (같은 라벨의 버튼을 구분하기 위함)
    let node = el.parentElement;
    for (let depth = 0; node && depth < 8; depth++, node = node.parentElement) {
      if (node.matches && node.matches("article, section, li, form, fieldset, tr, nav, aside, dialog, [role=region], [role=dialog], .panel, .plan-card")) {
        const h = node.querySelector("h1, h2, h3, h4, legend, caption, th");
        let t = h ? norm(h.innerText) : "";
        if (!t && node.tagName.toLowerCase() === "tr") t = norm((node.cells && node.cells[0] && node.cells[0].innerText) || "");
        if (!t) t = norm(node.getAttribute("aria-label") || "");
        if (t) return t.slice(0, 30);
      }
    }
    return "";
  }

  function visible(el) {
    const style = getComputedStyle(el);
    if (style.visibility === "hidden" || style.display === "none" || parseFloat(style.opacity) === 0) return false;
    const r = el.getBoundingClientRect();
    return r.width >= 1 && r.height >= 1;
  }

  function describe(el, id) {
    const r = el.getBoundingClientRect();
    const tag = el.tagName.toLowerCase();
    const role = roleOf(el);
    const info = {
      id, role, tag, label: labelOf(el), context: contextOf(el),
      rect: { x: Math.round(r.left), y: Math.round(r.top), w: Math.round(r.width), h: Math.round(r.height) },
      inViewport: r.bottom > 0 && r.top < innerHeight && r.right > 0 && r.left < innerWidth,
      above: r.bottom <= 0, below: r.top >= innerHeight,
      disabled: !!el.disabled || el.getAttribute("aria-disabled") === "true",
    };
    if (role === "checkbox" || role === "radio" || role === "switch") info.checked = el.checked === true || el.getAttribute("aria-checked") === "true";
    if (role === "textbox" || role === "select") info.value = (el.value || "").slice(0, 60);
    if (role === "link") info.href = el.href || "";
    if (el.getAttribute("aria-expanded") !== null) info.expanded = el.getAttribute("aria-expanded") === "true";
    return info;
  }

  function facts(el) {
    const form = el.form || (el.closest && el.closest("form"));
    let submitLabel = null;
    let submitText = null;
    if (form) {
      const btn = form.querySelector("button[type=submit], input[type=submit], button:not([type])");
      if (btn) submitLabel = labelOf(btn);
      submitText = Array.from(form.querySelectorAll("button[type=submit], input[type=submit], button:not([type])"))
        .map((b) => visibleText(b) || labelOf(b)).join(" / ") || null;
    }
    return {
      role: roleOf(el), label: labelOf(el), href: el.href || null,
      input_type: el.type ? String(el.type).toLowerCase() : null,
      autocomplete: el.getAttribute("autocomplete"), name: el.getAttribute("name") || el.id || null,
      form_action: form ? form.getAttribute("action") : null, form_id: form ? form.id || null : null,
      form_submit_label: submitLabel, form_submit_text: submitText,
      visible_text: visibleText(el), page_url: location.href, context: contextOf(el), tag: el.tagName.toLowerCase(),
    };
  }

  // shadow root까지 내려가며 요소를 모은다.
  function deepQuery(root, out) {
    root.querySelectorAll(SELECTOR).forEach((el) => out.push(el));
    root.querySelectorAll("*").forEach((el) => { if (el.shadowRoot) deepQuery(el.shadowRoot, out); });
    return out;
  }

  function deepFind(root, id) {
    const hit = root.querySelector(`[data-sa-id="${CSS.escape(id)}"]`);
    if (hit) return hit;
    for (const el of root.querySelectorAll("*")) {
      if (el.shadowRoot) {
        const inner = deepFind(el.shadowRoot, id);
        if (inner) return inner;
      }
    }
    return null;
  }

  if (mode === "facts") {
    const el = deepFind(document, saId);
    return el ? facts(el) : null;
  }

  if (mode === "hash") {
    const parts = [location.href, String(Math.round(scrollY))];
    document.querySelectorAll(SELECTOR).forEach((el) => {
      if (!visible(el)) return;
      const d = describe(el, 0);
      parts.push([d.role, d.label, d.value || "", d.checked ? 1 : 0, d.expanded ? 1 : 0, d.disabled ? 1 : 0].join("|"));
    });
    parts.push(norm(document.body ? document.body.innerText : "").slice(0, 20000));
    return parts.join("\n");
  }

  if (mode === "observe") {
    document.querySelectorAll("[data-sa-id]").forEach((el) => el.removeAttribute("data-sa-id"));
    const items = [];
    let above = 0, below = 0, next = startId;
    document.querySelectorAll(SELECTOR).forEach((el) => {
      if (!visible(el)) return;
      const r = el.getBoundingClientRect();
      if (r.bottom <= 0) { above++; return; }
      if (r.top >= innerHeight) { below++; return; }
      const id = next++;
      el.setAttribute("data-sa-id", prefix + id);
      items.push(describe(el, id));
    });
    const headings = Array.from(document.querySelectorAll("h1, h2, h3")).filter(visible).filter((h) => {
      const r = h.getBoundingClientRect(); return r.bottom > 0 && r.top < innerHeight;
    }).map((h) => norm(h.innerText).slice(0, 40)).slice(0, 10);
    const docH = Math.max(document.documentElement.scrollHeight, document.body ? document.body.scrollHeight : 0);
    return {
      url: location.href, title: document.title, items, above, below, headings,
      scroll: { y: Math.round(scrollY), viewport: innerHeight, height: docH },
    };
  }

  if (mode === "find") {
    // 설명과 라벨·소속·텍스트의 겹침으로 점수를 매긴다(개수 제한 없이 모든 후보 검사).
    const q = norm(query).toLowerCase();
    const tokens = q.split(/[\s,·/]+/).filter((t) => t.length > 0);
    const candidates = deepQuery(document, []);
    const scored = [];
    let next = startId;
    for (const el of candidates) {
      if (!visible(el)) continue;
      const d = describe(el, 0);
      const hay = (d.label + " " + d.context + " " + (el.getAttribute("title") || "") + " " + (el.getAttribute("aria-label") || "")).toLowerCase();
      const compactHay = hay.replace(/\s+/g, "");
      let score = 0;
      if (q && compactHay.includes(q.replace(/\s+/g, ""))) score += 10;
      for (const t of tokens) if (hay.includes(t)) score += 2;
      if (score === 0) continue;
      const root = el.getRootNode();
      d.inShadow = root instanceof ShadowRoot;
      scored.push({ el, d, score });
    }
    scored.sort((a, b) => b.score - a.score);
    const top = scored.slice(0, 8).map(({ el, d, score }) => {
      const id = next++;
      el.setAttribute("data-sa-id", prefix + id);
      d.id = id;
      d.score = score;
      return d;
    });
    return { items: top, total: scored.length };
  }

  return null;
}
