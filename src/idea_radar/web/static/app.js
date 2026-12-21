// 작은 편의 기능만 (단축키, 펼치기, 검색 거르기, 자동 새로고침). 화면은 JS 없이도 동작한다.
(function () {
  "use strict";
  var $ = function (sel, root) { return (root || document).querySelector(sel); };
  var $$ = function (sel, root) { return Array.prototype.slice.call((root || document).querySelectorAll(sel)); };

  // ── 옛 주소 /#run-N → /?run=N ──
  var m = location.pathname === "/" && /^#run-(\d+)$/.exec(location.hash);
  if (m && !/[?&]run=/.test(location.search)) {
    location.replace("/?run=" + m[1]);
    return;
  }

  // ── 처리 결과 알림은 잠시 뒤 사라진다 ──
  var toast = $(".toast");
  if (toast) setTimeout(function () { toast.classList.add("gone"); }, 4000);

  // ── 펼침 폼·필터 메뉴는 한 번에 하나만 ──
  document.addEventListener("toggle", function (e) {
    var d = e.target;
    if (!(d instanceof HTMLDetailsElement) || !d.open) return;
    var cls = d.classList.contains("pop") ? "pop" : (d.classList.contains("dd") ? "dd" : null);
    if (!cls) return;
    $$("details." + cls + "[open]").forEach(function (o) { if (o !== d) o.open = false; });
  }, true);
  // 필터 메뉴는 바깥을 누르면 닫는다.
  document.addEventListener("click", function (e) {
    $$("details.dd[open]").forEach(function (d) { if (!d.contains(e.target)) d.open = false; });
  });
  // 펼침 폼의 [취소]
  document.addEventListener("click", function (e) {
    var b = e.target.closest && e.target.closest("[data-close]");
    if (!b) return;
    var d = b.closest("details");
    if (d) { d.open = false; var s = d.querySelector("summary"); if (s) s.focus(); }
  });
  // 거절 사유에서 ⌘/Ctrl + Enter로 확정
  document.addEventListener("keydown", function (e) {
    if (e.key !== "Enter" || !(e.metaKey || e.ctrlKey) || e.target.tagName !== "TEXTAREA") return;
    var f = e.target.closest("form[data-submit-key]");
    if (!f || !f.reportValidity()) return;
    e.preventDefault();
    if (f.requestSubmit) f.requestSubmit(); else f.submit();
  });

  // ── 주소의 #id가 접힌 칸이면 연다 (#new, #edit 등) ──
  function openHash() {
    if (!location.hash) return;
    var el = document.getElementById(decodeURIComponent(location.hash.slice(1)));
    if (!el) return;
    if (el instanceof HTMLDetailsElement) el.open = true;
    var p = el.closest && el.closest("details");
    while (p) { p.open = true; p = p.parentElement && p.parentElement.closest("details"); }
    if (el.hasAttribute("data-item")) select(el, false);
    el.scrollIntoView({ block: "start" });
    var f = el.querySelector && el.querySelector("input:not([type=hidden]), textarea");
    if (f && (el.id === "new" || el.id === "edit")) f.focus();
  }
  window.addEventListener("hashchange", openHash);

  // ── 결정 버튼은 두 번 눌리지 않게 ──
  // [지시서 복사]: LAN의 http에서는 navigator.clipboard가 없으므로 textarea 선택 + execCommand로 대신한다
  document.addEventListener("click", function (e) {
    var b = e.target.closest && e.target.closest("[data-copy]");
    if (!b) return;
    var t = document.getElementById(b.getAttribute("data-copy"));
    if (!t) return;
    var done = function () { var o = b.textContent; b.textContent = "복사했다"; setTimeout(function () { b.textContent = o; }, 1500); };
    if (navigator.clipboard && window.isSecureContext) {
      navigator.clipboard.writeText(t.value).then(done);
    } else {
      var d = t.closest("details"); var wasOpen = d && d.open; if (d) d.open = true;
      t.select(); try { document.execCommand("copy"); done(); } catch (err) { /* 선택된 채로 둔다 */ }
      if (d && !wasOpen) d.open = false;
    }
  });

  document.addEventListener("submit", function (e) {
    var f = e.target;
    if (!f.action || f.action.indexOf("/decide") < 0) return;
    f.querySelectorAll("button").forEach(function (b) { b.disabled = true; b.textContent = "보내는 중…"; });
  });

  // ── 목록: 고른 줄 · 검색 거르기 ──
  function items() { return $$("[data-item]").filter(function (el) { return !el.hidden && el.offsetParent !== null; }); }
  function current() { return $("[data-item][aria-current=true]") || $("[data-item].is-sel"); }
  // 고른 줄이 목록 칸 밖이면 목록 칸만 굴린다 (창 전체는 움직이지 않는다).
  function keepInList(el) {
    var box = el && el.closest(".list-col");
    if (!box) return;
    var b = box.getBoundingClientRect(), r = el.getBoundingClientRect();
    if (r.top < b.top) box.scrollTop -= (b.top - r.top) + 8;
    else if (r.bottom > b.bottom) box.scrollTop += (r.bottom - b.bottom) + 8;
  }
  function select(el, scroll) {
    $$("[data-item].is-sel").forEach(function (o) { o.classList.remove("is-sel"); });
    el.classList.add("is-sel");
    if (scroll !== false) keepInList(el);
  }
  // 승인 대기처럼 한 화면에 여러 건이 있는 곳은 첫 건을 고른 상태로 시작한다.
  if (!$("[data-item][aria-current=true]")) {
    var firstScope = $("[data-item][data-scope]");
    if (firstScope) firstScope.classList.add("is-sel");
  }
  var cur = $("[data-item][aria-current=true]");
  if (cur) keepInList(cur);

  // ── 목록/상세 두 칸: 왼쪽을 눌러도 페이지를 다시 읽지 않고 오른쪽 칸([data-pane])만 바꾼다 ──
  // 왼쪽 목록의 스크롤·펼침·불러온 줄은 그대로 둔다. 응답에 [data-pane]이 없으면 그냥 이동한다.
  function paneKey(u) { return u.pathname.indexOf("/ideas") === 0 ? "/ideas" : u.pathname; }
  function rowFor(url) {
    var abs = new URL(url, location.href).href;
    return $$("[data-item]").filter(function (el) {
      var a = el.matches("a") ? el : el.querySelector("a[href]");
      return a && a.href === abs;
    })[0] || null;
  }
  function swapTo(url, push, row) {
    var pane = $("[data-pane]");
    if (!pane) { location.href = url; return; }
    pane.setAttribute("aria-busy", "true");
    fetch(url, { headers: { "Accept": "text/html" } })
      .then(function (r) { if (!r.ok) throw new Error(r.status); return r.text(); })
      .then(function (html) {
        var doc = new DOMParser().parseFromString(html, "text/html");
        var next = doc.querySelector("[data-pane]");
        if (!next) { location.href = url; return; }
        pane.replaceWith(document.importNode(next, true));
        document.title = doc.title;
        if (push) history.pushState({ pane: true }, "", url);
        $$("[data-item][aria-current=true]").forEach(function (o) { o.removeAttribute("aria-current"); });
        $$("[data-item].is-sel").forEach(function (o) { o.classList.remove("is-sel"); });
        var target = row || rowFor(url);
        if (target) { target.setAttribute("aria-current", "true"); keepInList(target); }
        var head = $("[data-pane]").firstElementChild;
        if (head) { var top = head.getBoundingClientRect().top; if (top < 0) window.scrollBy(0, top - 16); }
      })
      .catch(function () { location.href = url; });
  }
  function swappable(a) {
    if (!a || a.target || !$("[data-pane]")) return null;
    var inList = a.closest("[data-item]") && !a.closest("[data-pane]");
    var inTabs = a.closest(".utabs") && a.closest("[data-pane]");
    if (!inList && !inTabs) return null;
    var u = new URL(a.href, location.href);
    if (u.origin !== location.origin || u.hash || paneKey(u) !== paneKey(location)) return null;
    return u.pathname + u.search;
  }
  document.addEventListener("click", function (e) {
    if (e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    var a = e.target.closest && e.target.closest("a[href]");
    var url = swappable(a);
    if (!url) return;
    e.preventDefault();
    swapTo(url, true, a.closest("[data-item]") && !a.closest("[data-pane]") ? a.closest("[data-item]") : null);
  });
  window.addEventListener("popstate", function () {
    if ($("[data-pane]")) swapTo(location.pathname + location.search, false);
  });

  function move(step) {
    var list = items();
    if (!list.length) return;
    var c = current();
    var i = c ? list.indexOf(c) : -1;
    var n = list[Math.max(0, Math.min(list.length - 1, i + step))];
    if (i < 0) n = list[0];
    if (!n || n === c) return;
    var link = n.matches("a[href]") ? n : n.querySelector("a[href]");
    var url = swappable(link);
    if (url) { swapTo(url, true, n); return; }
    if (n.tagName === "A" && n.href) { location.href = n.href; return; }
    select(n);
  }

  var q = $("#q");
  if (q) {
    q.addEventListener("input", function () {
      var words = q.value.trim().toLowerCase().split(/\s+/).filter(Boolean);
      var shown = 0;
      $$("[data-item]").forEach(function (el) {
        var text = ((el.getAttribute("data-text") || "") + " " + el.textContent).toLowerCase();
        var ok = words.every(function (w) { return text.indexOf(w) >= 0; });
        el.hidden = !ok;
        if (ok) shown++;
      });
      var none = $("#no-match");
      if (none) none.hidden = !(words.length && shown === 0);
    });
    q.addEventListener("keydown", function (e) {
      if (e.key === "Escape") { q.value = ""; q.dispatchEvent(new Event("input")); q.blur(); }
      if (e.key !== "Enter") return;
      e.preventDefault();
      // 길게 쌓이는 목록: 아직 안 붙은 줄이 있거나 서버 검색 중이면 서버에서 전체를 찾는다.
      if (q.hasAttribute("data-server-search")) {
        var u = new URL(location.href);
        var had = u.searchParams.get("q") || "";
        if ($("[data-more]") || had !== q.value.trim()) {
          ["q", "run", "n", "qn", "offset", "part", "msg", "err"].forEach(function (k) { u.searchParams.delete(k); });
          if (q.value.trim()) u.searchParams.set("q", q.value.trim());
          location.href = u.pathname + u.search;
          return;
        }
      }
      var f = items()[0]; if (f && f.tagName === "A") location.href = f.href;
    });
    if (q.value) q.dispatchEvent(new Event("input"));
  }

  // ── 무한 스크롤: [data-more]가 보이면 다음 쪽 조각을 받아 그 자리에 붙인다 (LIST_PAGE줄씩) ──
  if ("IntersectionObserver" in window) {
    var loading = new WeakSet();
    var io = new IntersectionObserver(function (entries) {
      entries.forEach(function (en) { if (en.isIntersecting) loadMore(en.target); });
    }, { rootMargin: "400px 0px" });
    function watchMore(root) { (root || document).querySelectorAll("[data-more]").forEach(function (el) { io.observe(el); }); }
    function loadMore(el) {
      if (loading.has(el)) return;
      loading.add(el);
      io.unobserve(el);
      var link = el.matches("a") ? el : el.querySelector("a");
      if (link) link.textContent = "불러오는 중…";
      fetch(el.getAttribute("data-more"), { headers: { "Accept": "text/html" } })
        .then(function (r) { if (!r.ok) throw new Error(r.status); return r.text(); })
        .then(function (html) {
          var parent = el.parentNode;
          el.insertAdjacentHTML("beforebegin", html);
          el.remove();
          watchMore(parent);
          if (q && q.value) q.dispatchEvent(new Event("input"));   // 새 줄에도 검색 거르기
        })
        .catch(function () {
          loading.delete(el);
          if (link) link.textContent = "다시 불러오기 (실패)";
          el.addEventListener("click", function (e) { e.preventDefault(); loadMore(el); }, { once: true });
        });
    }
    watchMore();
  }

  // ── 단축키 (docs/FRONTEND.md §6) ──
  function typing(el) {
    if (!el) return false;
    if (el.isContentEditable || el.tagName === "TEXTAREA" || el.tagName === "SELECT") return true;
    if (el.tagName !== "INPUT") return false;
    var t = (el.getAttribute("type") || "text").toLowerCase();
    return ["radio", "checkbox", "button", "submit", "hidden"].indexOf(t) < 0;
  }
  // 단축키가 움직일 범위: 고른 건(승인 대기) 또는 상세 칸(카드·아이디어).
  function scope() { return $("[data-item].is-sel[data-scope]") || $("[data-scope]"); }
  function openPop(kind) {
    var s = scope();
    var d = s && s.querySelector('details[data-decide="' + kind + '"]');
    if (!d) return false;
    d.open = true;
    var f = d.querySelector("textarea, input:not([type=hidden])");
    if (f) f.focus();
    return true;
  }
  function submitIn(sel, ask) {
    var s = scope();
    var f = s && s.querySelector(sel);
    if (!f) return false;
    if (ask && !window.confirm(ask)) return true;
    if (f.requestSubmit) f.requestSubmit(); else f.submit();
    return true;
  }

  var pendingG = 0;
  document.addEventListener("keydown", function (e) {
    if (e.metaKey || e.ctrlKey || e.altKey || typing(e.target)) return;
    var k = e.key;
    if (pendingG && Date.now() - pendingG < 1200) {
      pendingG = 0;
      var go = { c: "/", i: "/ideas", b: "/bookmarks", p: "/pending", r: "/runs", n: "/analysis", o: "/companies" }[k];
      if (go) { e.preventDefault(); location.href = go; }
      return;
    }
    pendingG = 0;
    var done = true;
    switch (k) {
      case "j": move(1); break;
      case "k": move(-1); break;
      case "/": if (q) q.focus(); else done = false; break;
      case "g": pendingG = Date.now(); break;
      case "a": done = submitIn('form[data-decide="approve"]', "이 제안을 승인할까? 승인하면 에이전트가 이어서 돈다."); break;
      case "e": done = openPop("edit"); break;
      case "r": done = openPop("reject"); break;
      case "b": done = submitIn('form[data-react="bookmark"]'); break;
      case "s": done = submitIn('form[data-react="skip"]'); break;
      case "Escape":
        $$("details.pop[open], details.dd[open]").forEach(function (o) { o.open = false; });
        break;
      default: done = false;
    }
    if (done) e.preventDefault();
  });
  // 펼침 폼 안에서 Esc를 누르면 닫는다.
  document.addEventListener("keydown", function (e) {
    if (e.key !== "Escape" || !typing(e.target)) return;
    var d = e.target.closest("details.pop");
    if (d) { d.open = false; var s = d.querySelector("summary"); if (s) s.focus(); }
  });

  openHash();

  // ── 에이전트가 결정을 처리하는 동안 화면을 새로 고친다. 폼을 펼치거나 입력 중이면 멈춘다. ──
  var secs = parseInt(document.body.getAttribute("data-refresh") || "0", 10);
  if (secs > 0) {
    var busy = false;
    document.addEventListener("input", function () { busy = true; }, true);
    document.addEventListener("toggle", function (e) { if (e.target.open) busy = true; }, true);
    setTimeout(function () { if (!busy) location.reload(); }, secs * 1000);
  }
})();
