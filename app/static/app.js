(function () {
  // --- Mobilné menu: rozbalenie / zbalenie ----------------------------------
  const menuBtn = document.getElementById("menu-toggle");
  if (menuBtn) {
    const sidebar = menuBtn.closest(".sidebar");
    menuBtn.addEventListener("click", () => {
      const open = sidebar.classList.toggle("open");
      menuBtn.setAttribute("aria-expanded", open ? "true" : "false");
    });
  }

  // --- Veľkosť písma: A− / A+ po 1 px, klik na číslo vráti pôvodnú ------------
  const FS_DEFAULT = 13, FS_MIN = 10, FS_MAX = 24;
  function curSize() { return parseInt(getComputedStyle(document.documentElement).fontSize, 10) || FS_DEFAULT; }
  function setSize(px) {
    px = Math.max(FS_MIN, Math.min(FS_MAX, px));
    document.documentElement.style.fontSize = px === FS_DEFAULT ? "" : px + "px";
    try {
      if (px === FS_DEFAULT) localStorage.removeItem("fontpx"); else localStorage.setItem("fontpx", px);
      localStorage.removeItem("fontsize");
    } catch (e) {}
    showSize();
  }
  function showSize() {
    const px = curSize();
    document.querySelectorAll(".fontsize .fs-val").forEach((b) => { b.textContent = px; });
    document.querySelectorAll('.fontsize [data-step="-1"]').forEach((b) => { b.disabled = px <= FS_MIN; });
    document.querySelectorAll('.fontsize [data-step="1"]').forEach((b) => { b.disabled = px >= FS_MAX; });
  }
  document.querySelectorAll(".fontsize button[data-step]").forEach((b) => b.addEventListener("click", () => {
    const step = parseInt(b.dataset.step, 10);
    setSize(step === 0 ? FS_DEFAULT : curSize() + step);
  }));
  showSize();

  // --- Nahrávanie obrázkov ťahaním / klikom / zo schránky -----------------
  const csrf = (document.querySelector('meta[name="csrf"]') || {}).content || "";
  function toast(msg, kind) {
    const t = document.createElement("div");
    t.className = "toast " + (kind || "ok");
    t.textContent = msg;
    document.body.appendChild(t);
    setTimeout(() => t.remove(), 3500);
  }
  async function uploadTo(zone, file) {
    if (!file || !file.type.startsWith("image/")) { toast("Toto nie je obrázok.", "error"); return; }
    const fd = new FormData();
    fd.append("image", file, file.name || "obrazok.png");
    zone.classList.add("busy");
    try {
      const r = await fetch(zone.dataset.upload, { method: "POST", body: fd, headers: { "X-CSRF": csrf } });
      let data = {};
      try { data = await r.json(); } catch (e) {}
      if (!r.ok) throw new Error(data.error || "Nahratie zlyhalo (kód " + r.status + ").");
      const old = zone.querySelector(".thumb");
      const img = document.createElement("img");
      img.className = "thumb " + (zone.dataset.size || "");
      img.src = data.thumb; img.dataset.full = data.full; img.alt = "";
      old.replaceWith(img);
      zone.title = "Pretiahnite sem nový obrázok" + (zone.hasAttribute("data-paste") ? " (alebo Ctrl+V)" : "");
      toast("Obrázok bol uložený.");
    } catch (err) {
      toast(err.message, "error");
    } finally {
      zone.classList.remove("busy");
    }
  }
  document.querySelectorAll(".imgdrop[data-upload]").forEach((zone) => {
    const input = zone.querySelector("input[type=file]");
    zone.addEventListener("dragenter", (e) => { e.preventDefault(); zone.classList.add("over"); });
    zone.addEventListener("dragover", (e) => { e.preventDefault(); zone.classList.add("over"); });
    zone.addEventListener("dragleave", (e) => { if (!zone.contains(e.relatedTarget)) zone.classList.remove("over"); });
    zone.addEventListener("drop", (e) => {
      e.preventDefault(); e.stopPropagation(); zone.classList.remove("over");
      const f = e.dataTransfer.files && e.dataTransfer.files[0];
      if (f) uploadTo(zone, f);
    });
    zone.addEventListener("click", (e) => {
      if (e.target.closest(".imgdrop-btn") || e.target.closest(".thumb.ph")) { e.preventDefault(); e.stopPropagation(); input.click(); }
    }, true);
    input.addEventListener("change", () => { if (input.files[0]) uploadTo(zone, input.files[0]); input.value = ""; });
  });
  // --- Pole na obrázok vo formulári (uloží sa spolu s formulárom) ----------
  function formdropSet(zone, file) {
    if (!file || !file.type.startsWith("image/")) { toast("Toto nie je obrázok.", "error"); return; }
    const input = zone.querySelector("input[type=file]");
    const dt = new DataTransfer();
    dt.items.add(file);
    input.files = dt.files;
    formdropShow(zone, file);
  }
  function formdropShow(zone, file) {
    const prev = zone.querySelector(".formdrop-preview");
    const img = document.createElement("img");
    img.className = "thumb md";
    img.alt = "";
    img.src = URL.createObjectURL(file);
    prev.innerHTML = "";
    prev.appendChild(img);
    zone.querySelector(".formdrop-name").textContent = "✓ " + (file.name || "obrázok") + " – uloží sa po kliknutí na Uložiť";
    const rm = zone.parentElement.querySelector('input[type=checkbox][name$="remove_image"]');
    if (rm) rm.checked = false;
  }
  document.querySelectorAll(".formdrop").forEach((zone) => {
    const input = zone.querySelector("input[type=file]");
    zone.addEventListener("dragenter", (e) => { e.preventDefault(); zone.classList.add("over"); });
    zone.addEventListener("dragover", (e) => { e.preventDefault(); zone.classList.add("over"); });
    zone.addEventListener("dragleave", (e) => { if (!zone.contains(e.relatedTarget)) zone.classList.remove("over"); });
    zone.addEventListener("drop", (e) => {
      e.preventDefault(); e.stopPropagation(); zone.classList.remove("over");
      const f = e.dataTransfer.files && e.dataTransfer.files[0];
      if (f) formdropSet(zone, f);
    });
    zone.addEventListener("click", (e) => { e.preventDefault(); e.stopPropagation(); input.click(); }, true);
    input.addEventListener("change", () => { if (input.files[0]) formdropShow(zone, input.files[0]); });
  });

  // súbor pustený mimo miniatúry nesmie otvoriť obrázok namiesto aplikácie
  window.addEventListener("dragover", (e) => { if (!e.target.closest || !e.target.closest(".imgdrop, .formdrop, input[type=file]")) e.preventDefault(); });
  window.addEventListener("drop", (e) => { if (!e.target.closest || !e.target.closest(".imgdrop, .formdrop, input[type=file]")) e.preventDefault(); });
  // Ctrl+V: vloženie obrázka zo schránky (napr. screenshot) na stránke s jednou "paste" miniatúrou
  document.addEventListener("paste", (e) => {
    const item = Array.from((e.clipboardData && e.clipboardData.items) || []).find((i) => i.type.startsWith("image/"));
    if (!item) return;  // bežný text sa vkladá normálne
    const f = item.getAsFile();
    const file = new File([f], "schranka." + (f.type.split("/")[1] || "png"), { type: f.type });
    // obrázok ide do formulára, v ktorom práve píšete (napr. odpoveď na vylepšenie), inak do prvého
    const act = document.activeElement && document.activeElement.closest ? document.activeElement.closest("form") : null;
    const form = (act && act.querySelector(".formdrop")) || document.querySelector(".formdrop");
    const zone = document.querySelector(".imgdrop[data-paste]");
    if (form) { e.preventDefault(); formdropSet(form, file); }
    else if (zone) { e.preventDefault(); uploadTo(zone, file); }
  });

  // --- Lightbox pre obrázky dielov ------------------------------------------
  const lb = document.createElement("div");
  lb.className = "lightbox";
  lb.innerHTML = "<img alt=''>";
  document.body.appendChild(lb);
  lb.addEventListener("click", () => lb.classList.remove("open"));
  document.addEventListener("keydown", (e) => { if (e.key === "Escape") lb.classList.remove("open"); });
  document.addEventListener("click", (e) => {
    const t = e.target.closest("[data-full]");
    if (!t) return;
    e.preventDefault();
    lb.querySelector("img").src = t.dataset.full;
    lb.classList.add("open");
  });

  // --- Tooltip pre grafy -------------------------------------------------------
  const tip = document.createElement("div");
  tip.className = "tip";
  document.body.appendChild(tip);
  document.addEventListener("mousemove", (e) => {
    const t = e.target.closest("[data-tip]");
    if (!t) { tip.style.display = "none"; return; }
    tip.innerHTML = t.dataset.tip;
    tip.style.display = "block";
    const w = tip.offsetWidth, h = tip.offsetHeight;
    let x = e.clientX + 14, y = e.clientY + 14;
    if (x + w > window.innerWidth - 8) x = e.clientX - w - 14;
    if (y + h > window.innerHeight - 8) y = e.clientY - h - 14;
    tip.style.left = x + "px";
    tip.style.top = y + "px";
  });

  // --- Potvrdenie nebezpečných akcií ----------------------------------------
  document.addEventListener("submit", (e) => {
    const msg = e.target.dataset.confirm;
    if (msg && !window.confirm(msg)) e.preventDefault();
  });

  // --- Príjem: automatické rozdelenie kusov ---------------------------------
  const total = document.getElementById("qty-total");
  const allocs = Array.from(document.querySelectorAll(".alloc-input"));
  const sumOut = document.getElementById("alloc-sum");
  function updateSum() {
    if (!sumOut) return;
    const s = allocs.reduce((a, i) => a + (parseInt(i.value, 10) || 0), 0);
    sumOut.textContent = s;
  }
  function distribute() {
    let left = parseInt(total.value, 10) || 0;
    allocs.forEach((inp) => {
      if (inp.dataset.free !== undefined) return;
      const need = parseInt(inp.dataset.missing, 10) || 0;
      const take = Math.min(need, left);
      inp.value = take > 0 ? take : "";
      left -= take;
    });
    const free = allocs.find((i) => i.dataset.free !== undefined);
    if (free) free.value = left > 0 ? left : "";
    updateSum();
  }
  if (total) {
    total.addEventListener("input", distribute);
    distribute();
  }
  allocs.forEach((i) => i.addEventListener("input", updateSum));
  updateSum();
  // kusy do projektu bez objednávky – vyžiada potvrdenie
  const allocForm = allocs.length ? allocs[0].form : null;
  if (allocForm) allocForm.addEventListener("submit", (e) => {
    const bad = allocs.filter((i) => i.dataset.unordered && (parseInt(i.value, 10) || 0) > 0).map((i) => i.dataset.unordered);
    if (bad.length && !window.confirm("Pre projekt " + bad.join(", ") + " diel ešte nebol objednaný.\nNaozaj tam chcete zaradiť kusy?")) e.preventDefault();
  });

  // --- Našepkávač dielov (pridanie do projektu) -----------------------------
  const ac = document.getElementById("part-ac");
  if (ac) {
    const list = document.getElementById("part-ac-list");
    let timer;
    ac.addEventListener("input", () => {
      clearTimeout(timer);
      timer = setTimeout(async () => {
        const q = ac.value.trim();
        if (!q) return;
        const r = await fetch("/api/diely?q=" + encodeURIComponent(q));
        const rows = await r.json();
        list.innerHTML = "";
        rows.forEach((p) => {
          const o = document.createElement("option");
          o.value = p.code + " — " + (p.order_code || "") + " — " + p.name;
          list.appendChild(o);
        });
      }, 180);
    });
  }
})();

// --- Tmavý režim (pamätá si ho prehliadač) ------------------------------------
document.querySelectorAll("[data-theme-toggle]").forEach((b) => b.addEventListener("click", () => {
  const dark = document.documentElement.dataset.theme !== "dark";
  if (dark) document.documentElement.dataset.theme = "dark"; else delete document.documentElement.dataset.theme;
  try { localStorage.setItem("theme", dark ? "dark" : "light"); } catch (e) {}
}));

// --- Filter v stĺpcoch tabuľky (Skladové karty, Voľný sklad, Diely projektu) ---------
(function () {
  const norm = (t) => (t || "").toString().normalize("NFD").replace(/[\u0300-\u036f]/g, "").toLowerCase().replace(/\s+/g, " ").trim();
  document.querySelectorAll("table[data-colfilter]").forEach((table) => {
    const ths = Array.from(table.tHead.rows[0].cells);
    const inputs = [];
    ths.forEach((th, i) => {
      if (!th.hasAttribute("data-f")) return;
      const inp = document.createElement("input");
      inp.type = "search"; inp.className = "col-filter"; inp.placeholder = "filter…";
      inp.setAttribute("aria-label", "Filtrovať stĺpec " + th.textContent.trim());
      inp.dataset.col = i;
      th.appendChild(inp);
      inputs.push(inp);
    });
    if (!inputs.length) return;
    const info = document.createElement("div");
    info.className = "small muted cf-info"; info.hidden = true;
    table.parentNode.insertBefore(info, table);
    const cellText = (td) => {
      if (!td) return "";
      let t = td.textContent;
      td.querySelectorAll("input, textarea").forEach((f) => { if (f.type !== "checkbox" && f.type !== "hidden") t += " " + f.value; });
      return norm(t);
    };
    const apply = () => {
      const active = inputs.filter((i) => i.value.trim()).map((i) => [+i.dataset.col, norm(i.value)]);
      let shown = 0, total = 0;
      Array.from(table.tBodies[0].rows).forEach((tr) => {
        if (tr.cells.length < 2) return;          // riadok „žiadne údaje“
        total++;
        const ok = active.every(([c, q]) => cellText(tr.cells[c]).includes(q));
        tr.classList.toggle("cf-hidden", !ok);
        if (ok) shown++;
      });
      info.hidden = !active.length;
      info.innerHTML = active.length ? `Filter: zobrazených <b>${shown}</b> z ${total} · <a href="#" class="cf-clear">zrušiť filter</a>` : "";
      const clear = info.querySelector(".cf-clear");
      if (clear) clear.addEventListener("click", (e) => { e.preventDefault(); inputs.forEach((i) => { i.value = ""; }); apply(); });
    };
    let timer;
    inputs.forEach((inp) => {
      inp.addEventListener("input", () => { clearTimeout(timer); timer = setTimeout(apply, 120); });
      inp.addEventListener("click", (e) => e.stopPropagation());
      inp.addEventListener("keydown", (e) => { if (e.key === "Enter") e.preventDefault(); });
    });
  });
})();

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
