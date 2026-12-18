// Návrat na to isté miesto po obnovení stránky (napr. po zmene množstva).
// Samostatný súbor načítaný v <head>, aby ho nezastavila chyba v inom skripte.
(function () {
  var KEY = 'scrollBack';
  var lastRow = null;
  // riadok tabuľky, v ktorom sa naposledy niečo menilo (aby sme sa vrátili presne naň)
  ['focusin', 'change', 'click'].forEach(function (ev) {
    document.addEventListener(ev, function (e) {
      var tr = e.target && e.target.closest && e.target.closest('tr[id]');
      if (tr) lastRow = tr;
    }, true);
  });
  function save() {
    try {
      var anchor = null;
      if (lastRow && document.contains(lastRow) && lastRow.offsetParent) anchor = { id: lastRow.id, top: lastRow.getBoundingClientRect().top };
      var boxes = [];
      document.querySelectorAll('.table-wrap').forEach(function (b, i) { if (b.scrollTop || b.scrollLeft) boxes.push([i, b.scrollTop, b.scrollLeft]); });
      sessionStorage.setItem(KEY, JSON.stringify({ path: location.pathname, y: window.pageYOffset || document.documentElement.scrollTop || 0, boxes: boxes, anchor: anchor, t: Date.now() }));
    } catch (_) {}
  }
  // pri odchode zo stránky si zapamätať pozíciu (odoslanie formulára, obnovenie…)
  window.addEventListener('pagehide', save);
  window.addEventListener('beforeunload', save);
  document.addEventListener('submit', save, true);
  try {
    var nativeSubmit = HTMLFormElement.prototype.submit;
    HTMLFormElement.prototype.submit = function () { save(); return nativeSubmit.call(this); };
  } catch (_) {}
  var saved = null;
  try { saved = JSON.parse(sessionStorage.getItem(KEY) || 'null'); } catch (_) {}
  // vrátiť sa len ak je to tá istá stránka (napr. presmerovanie späť po uložení) a nedávno
  if (!saved || saved.path !== location.pathname || Date.now() - saved.t > 300000 || !saved.y && !(saved.boxes || []).length) return;
  try { if ('scrollRestoration' in history) history.scrollRestoration = 'manual'; } catch (_) {}
  var flashed = false;
  function restore() {
    var wraps = document.querySelectorAll('.table-wrap');
    (saved.boxes || []).forEach(function (b) { var el = wraps[b[0]]; if (el) { el.scrollTop = b[1]; el.scrollLeft = b[2]; } });
    window.scrollTo(0, saved.y);
    var row = saved.anchor && document.getElementById(saved.anchor.id);
    if (row) {
      // zmenený riadok nechať viditeľný, aj keď už nespĺňa zvolený filter
      row.classList.remove('cf-hidden'); if (row.style.display === 'none') row.style.display = '';
      var diff = row.getBoundingClientRect().top - saved.anchor.top;
      if (Math.abs(diff) > 2) {
        var box = row.closest('.table-wrap');
        if (box && box.scrollHeight > box.clientHeight + 2) box.scrollTop += diff; else window.scrollBy(0, diff);
      }
      if (!flashed) { flashed = true; row.classList.add('just-edited'); }
    }
  }
  document.addEventListener('DOMContentLoaded', function () { restore(); setTimeout(restore, 60); });
  window.addEventListener('load', function () { restore(); setTimeout(restore, 150); });
  // keď používateľ sám začne rolovať, už mu stránku neposúvať
  ['wheel', 'touchstart', 'keydown'].forEach(function (ev) { window.addEventListener(ev, function () { restore = function () {}; }, { once: true, passive: true }); });
})();
