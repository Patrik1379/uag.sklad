
// Po uložení formulára (stránka sa obnoví) sa vrátiť na to isté miesto, kde ste boli.
(function () {
  var KEY = 'scrollBack';
  function here() { return location.pathname + location.search; }
  function remember(f) {
    if (!f || (f.getAttribute('method') || 'get').toLowerCase() !== 'post') return;
    try {
      var boxes = [];
      document.querySelectorAll('.table-wrap').forEach(function (b, i) { if (b.scrollTop || b.scrollLeft) boxes.push([i, b.scrollTop, b.scrollLeft]); });
      sessionStorage.setItem(KEY, JSON.stringify({ path: here(), y: window.scrollY, boxes: boxes, t: Date.now() }));
    } catch (_) {}
  }
  document.addEventListener('submit', function (e) { remember(e.target); }, true);
  // form.submit() (napr. po zmene množstva) neodpáli udalosť submit – zachytiť aj ten
  var nativeSubmit = HTMLFormElement.prototype.submit;
  HTMLFormElement.prototype.submit = function () { remember(this); return nativeSubmit.call(this); };
  var saved = null;
  try { saved = JSON.parse(sessionStorage.getItem(KEY) || 'null'); sessionStorage.removeItem(KEY); } catch (_) {}
  if (!saved || saved.path !== here() || Date.now() - saved.t > 120000) return;
  if ('scrollRestoration' in history) history.scrollRestoration = 'manual';
  function restore() {
    var wraps = document.querySelectorAll('.table-wrap');
    (saved.boxes || []).forEach(function (b) { var el = wraps[b[0]]; if (el) { el.scrollTop = b[1]; el.scrollLeft = b[2]; } });
    window.scrollTo(0, saved.y);
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', restore); else restore();
  window.addEventListener('load', restore);
})();
