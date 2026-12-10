// 작은 편의 기능만. 화면은 JS 없이도 동작한다.
(function () {
  // 펼침 폼은 한 번에 하나만 연다.
  document.addEventListener("toggle", function (e) {
    var d = e.target;
    if (!(d instanceof HTMLDetailsElement) || !d.classList.contains("pop") || !d.open) return;
    document.querySelectorAll("details.pop[open]").forEach(function (o) { if (o !== d) o.open = false; });
  }, true);

  // 결정 버튼은 두 번 눌리지 않게 막는다.
  document.addEventListener("submit", function (e) {
    var f = e.target;
    if (!f.action || f.action.indexOf("/decide") < 0) return;
    f.querySelectorAll("button").forEach(function (b) { b.disabled = true; b.textContent = "보내는 중…"; });
  });

  // 에이전트가 결정을 처리하는 동안 화면을 새로 고친다. 폼을 펼치거나 입력 중이면 멈춘다.
  var secs = parseInt(document.body.getAttribute("data-refresh") || "0", 10);
  if (secs > 0) {
    var busy = false;
    document.addEventListener("input", function () { busy = true; }, true);
    document.addEventListener("toggle", function (e) { if (e.target.open) busy = true; }, true);
    setTimeout(function () { if (!busy) location.reload(); }, secs * 1000);
  }
})();
