import io
import os
from datetime import datetime

from flask import (Blueprint, abort, current_app, flash, jsonify, redirect,
                   render_template, request, send_file, send_from_directory,
                   url_for)

from .auth import admin_required, current_user, login_required
from .db import get_db
from .services import (location_label, location_parts, locations_map, racks_map, delete_image, demand_for_part, enrich, free_stock,
                       free_stock_map, next_part_code, project_lines,
                       projects_with_stats, read_bom, scan_variants, normalize_ean, looks_like_ean, ean_valid, decode_barcodes, import_bom_items, parse_eplan_xml, eplan_items, save_image, search_parts, summarize,
                       LINES_SQL, consume_ordered, to_order_list, skipped_order_list, PART_KINDS, part_kind, find_part_duplicates, duplicate_groups, merge_parts)

bp = Blueprint("main", __name__)

PART_FIELDS = ["code", "order_code", "ean", "name", "manufacturer", "supplier", "category",
               "unit", "location", "shelf", "params", "note", "min_stock"]
PROJECT_FIELDS = ["name", "order_no", "customer", "start_date", "deadline", "note", "status"]


def to_int(value, default=0):
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


# =============================================================================
# Dashboard
# =============================================================================

@bp.route("/")
@login_required
def dashboard():
    db = get_db()
    projects = projects_with_stats("aktivny")
    total = {
        "required": sum(p["stats"]["required"] for p in projects),
        "covered": sum(p["stats"]["covered"] for p in projects),
        "n_items": sum(p["stats"]["n_items"] for p in projects),
        "items_ok": sum(p["stats"]["items_ok"] for p in projects),
        "items_integrated": sum(p["stats"]["items_integrated"] for p in projects),
        "items_partial": sum(p["stats"]["items_partial"] for p in projects),
        "items_missing": sum(p["stats"]["items_missing"] for p in projects),
    }
    total["missing"] = total["required"] - total["covered"]
    total["pct"] = round(100 * total["covered"] / total["required"]) if total["required"] else 0

    # Najviac chýbajúce diely naprieč aktívnymi projektmi
    lines = [enrich(l) for l in db.query(
        LINES_SQL + " JOIN projects pr ON pr.id = pp.project_id WHERE pr.status = 'aktivny'")]
    agg = {}
    for l in lines:
        if l["missing"] <= 0:
            continue
        a = agg.setdefault(l["part_id"], {"part_id": l["part_id"], "code": l["code"], "name": l["name"],
                                          "order_code": l["order_code"], "image": l["image"],
                                          "missing": 0, "projects": 0})
        a["missing"] += l["missing"]
        a["projects"] += 1
    top_missing = sorted(agg.values(), key=lambda a: -a["missing"])[:8]

    recent = db.query("""
        SELECT r.*, pa.code, pa.name AS part_name, pa.image, pr.name AS project_name, u.username
        FROM receipts r JOIN parts pa ON pa.id = r.part_id
        LEFT JOIN projects pr ON pr.id = r.project_id
        LEFT JOIN users u ON u.id = r.user_id
        WHERE r.qty > 0
        ORDER BY r.created_at DESC, r.id DESC LIMIT 8""")
    free_total = sum(free_stock_map().values())
    return render_template("dashboard.html", projects=projects, total=total,
                           top_missing=top_missing, recent=recent, free_total=free_total,
                           timeline=build_timeline(projects))


MONTHS_SK = ["jan", "feb", "mar", "apr", "máj", "jún", "júl", "aug", "sep", "okt", "nov", "dec"]
WARN_DAYS = 14


def _as_date(value):
    from datetime import date as _date, datetime as _dt

    if not value:
        return None
    if isinstance(value, _dt):
        return value.date()
    if isinstance(value, _date):
        return value
    try:
        return _dt.fromisoformat(str(value)[:10]).date()
    except ValueError:
        return None


def build_timeline(projects):
    """Údaje pre časovú os projektov na dashboarde (pozície v % šírky)."""
    from datetime import date as _date, timedelta

    today = _date.today()
    rows = []
    for p in projects:
        start = _as_date(p.get("start_date")) or _as_date(p.get("created_at")) or today
        end = _as_date(p.get("deadline"))
        if end and end < start:
            start = end
        rows.append({"p": p, "start": start, "end": end})
    if not rows:
        return None
    lo = min([r["start"] for r in rows] + [today])
    hi = max([r["end"] for r in rows if r["end"]] + [today + timedelta(days=14)])
    lo = lo.replace(day=1)
    hi = hi + timedelta(days=7)
    span = max((hi - lo).days, 1)

    def pos(d):
        return round(100 * (d - lo).days / span, 2)

    for r in rows:
        p, s = r["p"], r["p"]["stats"]
        complete = s["n_items"] > 0 and s["missing"] == 0
        if r["end"]:
            days = (r["end"] - today).days
            r["days_left"] = days
            if complete:
                r["state"], r["label"] = "ok", "kompletné"
            elif days < 0:
                r["state"], r["label"] = "late", f"po termíne {-days} d · chýba {s['missing']} ks"
            elif days <= WARN_DAYS:
                r["state"], r["label"] = "warn", f"o {days} d · chýba {s['missing']} ks"
            else:
                r["state"], r["label"] = "plan", f"o {days} d"
            r["left"] = pos(r["start"])
            r["width"] = max(pos(r["end"]) - r["left"], 1.2)
        else:
            r["state"], r["label"] = ("ok", "kompletné") if complete else ("none", "bez termínu")
            r["left"] = pos(r["start"])
            r["width"] = None
    rows.sort(key=lambda r: (r["end"] is None, r["end"] or today, r["p"]["name"]))

    # značky mesiacov
    ticks, d = [], lo
    months = (hi.year - lo.year) * 12 + hi.month - lo.month + 1
    step = 1 if months <= 8 else 2 if months <= 16 else 3
    i = 0
    while d <= hi:
        if i % step == 0:
            label = MONTHS_SK[d.month - 1] + (f" {d.year}" if d.month == 1 or not ticks else "")
            ticks.append({"left": pos(d), "label": label})
        d = (d.replace(day=28) + timedelta(days=4)).replace(day=1)
        i += 1
    return {"rows": rows, "ticks": ticks, "today": pos(today), "today_label": today.strftime("%d.%m."),
            "warn_days": WARN_DAYS}


# =============================================================================
# Príjem tovaru
# =============================================================================

@bp.route("/prijem")
@login_required
def receive():
    db = get_db()
    q = request.args.get("q", "").strip()
    part_id = to_int(request.args.get("diel"), None)
    part, candidates, demand = None, [], []
    if part_id:
        part = db.query("SELECT * FROM parts WHERE id = ?", (part_id,), one=True)
    elif q:
        # naskenovaný kód môže obsahovať viac údajov alebo predpony (1P…, ]C1…) – skúšame varianty
        variants = scan_variants(q)
        exact = []
        # 1. objednávacie číslo alebo EAN, 2. interné označenie karty, 3. hľadanie vo všetkých údajoch
        for sql, args in (
                ("LOWER(order_code) = LOWER(?) OR ean = ?", lambda v: (v, normalize_ean(v) or v)),
                ("LOWER(code) = LOWER(?)", lambda v: (v,))):
            for v in variants:
                exact = db.query(f"SELECT * FROM parts WHERE {sql} ORDER BY code", args(v))
                if exact:
                    break
            if exact:
                break
        if len(exact) == 1:
            part = exact[0]
        elif exact:
            candidates = exact
        else:
            for v in variants:
                candidates = search_parts(v, limit=30)
                if candidates:
                    break
            # jediný nájdený diel otvoríme rovno, iba ak sa zhoduje celé objednávacie číslo/označenie (napr. bez pomlčiek)
            if len(candidates) == 1 and candidates[0]["_score"] >= 1000:
                part, candidates = candidates[0], []
    if part:
        demand = demand_for_part(part["id"])
        part["free"] = free_stock(part["id"])
    return render_template("receive.html", q=q, part=part, candidates=candidates, demand=demand)


@bp.route("/api/sken", methods=["POST"])
@login_required
def scan_photo():
    """Prečíta kód z fotografie štítka (pre zariadenia, ktoré nevedia skenovať priamo kamerou)."""
    f = request.files.get("image")
    if not f:
        return jsonify(error="Chýba fotografia."), 400
    try:
        codes = decode_barcodes(f.stream)
    except RuntimeError as exc:
        return jsonify(error=str(exc)), 500
    except Exception:
        return jsonify(error="Fotografiu sa nepodarilo spracovať."), 400
    return jsonify(codes=codes)


@bp.route("/prijem/<int:part_id>", methods=["POST"])
@login_required
def receive_save(part_id):
    db = get_db()
    part = db.query("SELECT * FROM parts WHERE id = ?", (part_id,), one=True) or abort(404)
    uid = current_user()["id"]
    dl = request.form.get("delivery_note", "").strip()[:150] or None
    note = request.form.get("note", "").strip() or None
    allocations = []
    for key, value in request.form.items():
        if key.startswith("alloc_"):
            qty = to_int(value)
            if qty < 0:
                flash("Počet kusov nemôže byť záporný.", "error")
                return redirect(url_for("main.receive", diel=part_id))
            if qty > 0:
                target = key[6:]
                pid = None if target == "free" else to_int(target, None)
                if pid is not None and not db.scalar("SELECT COUNT(*) FROM projects WHERE id = ?", (pid,)):
                    abort(400)
                allocations.append((pid, qty))
    if not allocations:
        flash("Zadajte počet kusov aspoň pre jeden projekt alebo voľný sklad.", "error")
        return redirect(url_for("main.receive", diel=part_id))
    for pid, qty in allocations:
        db.execute(
            "INSERT INTO receipts (part_id, project_id, qty, user_id, delivery_note, note) VALUES (?, ?, ?, ?, ?, ?)",
            (part_id, pid, qty, uid, dl, note))
        if pid:
            consume_ordered(db, pid, part_id, qty)
        else:
            db.execute("""UPDATE parts SET qty_ordered_free = CASE WHEN qty_ordered_free > ? THEN qty_ordered_free - ? ELSE 0 END
                          WHERE id = ?""", (qty, qty, part_id))
    db.commit()
    total = sum(q for _, q in allocations)
    flash(f"Naskladnené: {part['code']} – {total} {part['unit']}.", "ok")
    return redirect(url_for("main.receive"))


@bp.route("/projekty/<int:pid>/z-volneho/<int:part_id>", methods=["POST"])
@login_required
def assign_from_free(pid, part_id):
    db = get_db()
    line = next((l for l in project_lines(pid) if l["part_id"] == part_id), None) or abort(404)
    qty = min(free_stock(part_id), line["missing"], max(to_int(request.form.get("qty"), line["missing"]), 0))
    if qty <= 0:
        flash("Vo voľnom sklade nie je čo priradiť.", "error")
    else:
        uid = current_user()["id"]
        db.execute("INSERT INTO receipts (part_id, project_id, qty, user_id, note) VALUES (?, NULL, ?, ?, ?)",
                   (part_id, -qty, uid, "Presun do projektu"))
        db.execute("INSERT INTO receipts (part_id, project_id, qty, user_id, note) VALUES (?, ?, ?, ?, ?)",
                   (part_id, pid, qty, uid, "Presun z voľného skladu"))
        db.commit()
        flash(f"Z voľného skladu priradených {qty} ks.", "ok")
    back = request.form.get("back", "")
    if back.startswith("/") and not back.startswith("//"):
        return redirect(back)
    return redirect(url_for("main.project_detail", pid=pid))


@bp.route("/prijmy/<int:rid>/storno", methods=["POST"])
@admin_required
def receipt_delete(rid):
    db = get_db()
    r = db.query("SELECT * FROM receipts WHERE id = ?", (rid,), one=True) or abort(404)
    db.execute("DELETE FROM receipts WHERE id = ?", (rid,))
    db.commit()
    flash("Záznam o príjme bol stornovaný.", "ok")
    return redirect(request.form.get("back") or url_for("main.part_detail", part_id=r["part_id"]))


# =============================================================================
# Projekty
# =============================================================================

@bp.route("/projekty")
@login_required
def projects():
    from .services import _compact, _fold

    f = {
        "stav": request.args.get("stav", "aktivny"),
        "q": request.args.get("q", "").strip(),
        "zakaznik": request.args.get("zakaznik", "").strip(),
        "kompletnost": request.args.get("kompletnost", ""),
        "zoradit": request.args.get("zoradit", "termin"),
    }
    if f["stav"] not in ("aktivny", "ukonceny", "vsetky"):
        f["stav"] = "aktivny"
    all_rows = projects_with_stats(None if f["stav"] == "vsetky" else f["stav"])
    customers = sorted({p["customer"] for p in all_rows if p["customer"]}, key=_fold)
    rows = all_rows
    if f["q"]:
        tokens = _fold(f["q"]).split()
        qc = _compact(f["q"])
        def hit(p):
            fields = [p["name"], p["order_no"], p["customer"], p["note"]]
            hay = " ".join(_fold(x) for x in fields)
            comp = "".join(_compact(x) for x in fields)
            return (qc and qc in comp) or all(t in hay for t in tokens)
        rows = [p for p in rows if hit(p)]
    if f["zakaznik"]:
        rows = [p for p in rows if _fold(p["customer"]) == _fold(f["zakaznik"])]
    if f["kompletnost"] == "chyba":
        rows = [p for p in rows if p["stats"]["missing"] > 0]
    elif f["kompletnost"] == "hotove":
        rows = [p for p in rows if p["stats"]["n_items"] and p["stats"]["missing"] == 0]
    sorters = {
        "termin": lambda p: (p["deadline"] is None, str(p["deadline"] or "")),
        "zakazka": lambda p: _fold(p["order_no"]),
        "nazov": lambda p: _fold(p["name"]),
        "zakaznik": lambda p: (not p["customer"], _fold(p["customer"])),
        "kompletnost": lambda p: (p["stats"]["pct"], -p["stats"]["missing"]),
        "chyba": lambda p: -p["stats"]["missing"],
    }
    rows = sorted(rows, key=sorters.get(f["zoradit"], sorters["termin"]))
    return render_template("projects.html", projects=rows, f=f, status=f["stav"],
                           customers=customers, total_count=len(all_rows))


def _project_form_data():
    data = {f: request.form.get(f, "").strip() or None for f in PROJECT_FIELDS}
    data["status"] = data["status"] if data["status"] in ("aktivny", "ukonceny") else "aktivny"
    return data


def _project_form_image(db, pid, current):
    image = current
    if request.form.get("remove_image") and image:
        delete_image(image)
        image = None
    f = request.files.get("image")
    if f and f.filename:
        try:
            new = save_image(f)
            delete_image(image)
            image = new
        except Exception as exc:
            flash(f"Obrázok sa nepodarilo uložiť: {exc}", "error")
    if image != current:
        db.execute("UPDATE projects SET image = ? WHERE id = ?", (image, pid))


@bp.route("/projekty/novy", methods=["GET", "POST"])
@admin_required
def project_new():
    if request.method == "POST":
        data = _project_form_data()
        if not data["name"] or not data["order_no"]:
            flash("Názov projektu a číslo zakázky sú povinné.", "error")
            return render_template("project_form.html", project=data)
        db = get_db()
        pid = db.execute(
            f"INSERT INTO projects ({', '.join(PROJECT_FIELDS)}) VALUES ({', '.join('?' * len(PROJECT_FIELDS))}) RETURNING id",
            [data[f] for f in PROJECT_FIELDS])
        _project_form_image(db, pid, None)
        db.commit()
        _notify_project(pid)
        flash("Projekt bol vytvorený. Teraz doň pridajte diely.", "ok")
        return redirect(url_for("main.project_detail", pid=pid))
    return render_template("project_form.html", project={"status": "aktivny"})


@bp.route("/projekty/<int:pid>/upravit", methods=["GET", "POST"])
@admin_required
def project_edit(pid):
    db = get_db()
    project = db.query("SELECT * FROM projects WHERE id = ?", (pid,), one=True) or abort(404)
    if request.method == "POST":
        data = _project_form_data()
        if not data["name"] or not data["order_no"]:
            flash("Názov projektu a číslo zakázky sú povinné.", "error")
            return render_template("project_form.html", project={**project, **data})
        db.execute(f"UPDATE projects SET {', '.join(f + ' = ?' for f in PROJECT_FIELDS)} WHERE id = ?",
                   [data[f] for f in PROJECT_FIELDS] + [pid])
        _project_form_image(db, pid, project.get("image"))
        db.commit()
        flash("Projekt bol uložený.", "ok")
        return redirect(url_for("main.project_detail", pid=pid))
    return render_template("project_form.html", project=project)


@bp.route("/projekty/<int:pid>/zmazat", methods=["POST"])
@admin_required
def project_delete(pid):
    db = get_db()
    # príjmy projektu presunieme do voľného skladu, aby kusy "nezmizli"
    db.execute("UPDATE receipts SET project_id = NULL WHERE project_id = ?", (pid,))
    db.execute("DELETE FROM project_parts WHERE project_id = ?", (pid,))
    db.execute("UPDATE racks SET project_id = NULL WHERE project_id = ?", (pid,))
    img = db.scalar("SELECT image FROM projects WHERE id = ?", (pid,))
    db.execute("DELETE FROM projects WHERE id = ?", (pid,))
    db.commit()
    delete_image(img)
    flash("Projekt bol zmazaný, naskladnené kusy sa presunuli do voľného skladu.", "ok")
    return redirect(url_for("main.projects"))


@bp.route("/projekty/<int:pid>")
@login_required
def project_detail(pid):
    db = get_db()
    project = db.query("SELECT * FROM projects WHERE id = ?", (pid,), one=True) or abort(404)
    lines = project_lines(pid)
    free = free_stock_map()
    for l in lines:
        l["free"] = free.get(l["part_id"], 0)
    order = {"missing": 0, "partial": 1, "ok": 2, "integrated": 3}
    lines.sort(key=lambda l: (order[l["state"]], l["code"]))
    kind_counts = {k: sum(1 for l in lines if l["kind"] == k) for k, _ in PART_KINDS}
    kind_counts["eplan"] = sum(1 for l in lines if l.get("source") == "eplan")
    return render_template("project_detail.html", project=project, lines=lines, stats=summarize(lines), undo=last_undo(),
                           part_kinds=PART_KINDS, kind_counts=kind_counts,
                           filt=request.args.get("filter", "vsetky"))


@bp.route("/projekty/<int:pid>/diely", methods=["POST"])
@admin_required
def project_add_part(pid):
    db = get_db()
    db.query("SELECT id FROM projects WHERE id = ?", (pid,), one=True) or abort(404)
    key = request.form.get("part", "").strip()
    qty = max(to_int(request.form.get("qty"), 1), 1)
    part = None
    if key:
        part = db.query("SELECT * FROM parts WHERE LOWER(code) = LOWER(?)", (key.split(" — ")[0],), one=True) \
            or db.query("SELECT * FROM parts WHERE LOWER(order_code) = LOWER(?)", (key,), one=True) \
            or db.query("SELECT * FROM parts WHERE ean = ?", (normalize_ean(key) or key,), one=True)
    if not part:
        flash("Diel sa nenašiel. Vyberte existujúcu skladovú kartu alebo vytvorte novú.", "error")
        return redirect(url_for("main.project_detail", pid=pid))
    existing = db.query("SELECT * FROM project_parts WHERE project_id = ? AND part_id = ?", (pid, part["id"]), one=True)
    if existing:
        db.execute("UPDATE project_parts SET qty_required = qty_required + ? WHERE id = ?", (qty, existing["id"]))
        flash(f"{part['code']}: množstvo navýšené o {qty}.", "ok")
    else:
        db.execute("INSERT INTO project_parts (project_id, part_id, qty_required) VALUES (?, ?, ?)",
                   (pid, part["id"], qty))
        flash(f"{part['code']} pridaný do projektu.", "ok")
    db.commit()
    return redirect(url_for("main.project_detail", pid=pid))


@bp.route("/projekty/<int:pid>/diely/<int:pp_id>/naskladnene", methods=["POST"])
@login_required
def project_line_stock(pid, pp_id):
    """Úprava počtu naskladnených kusov v projekte (napr. oprava chybného príjmu alebo vrátenie dielu)."""
    db = get_db()
    pp = db.query("SELECT * FROM project_parts WHERE id = ? AND project_id = ?", (pp_id, pid), one=True) or abort(404)
    line = next((l for l in project_lines(pid) if l["pp_id"] == pp_id), None) or abort(404)
    new = to_int(request.form.get("received"), -1)
    if new < 0:
        flash("Počet naskladnených kusov nemôže byť záporný.", "error")
        return redirect(url_for("main.project_detail", pid=pid))
    diff = new - line["received"]
    if diff == 0:
        return redirect(url_for("main.project_detail", pid=pid))
    uid = current_user()["id"]
    project = db.query("SELECT name FROM projects WHERE id = ?", (pid,), one=True)
    if diff > 0:
        db.execute("INSERT INTO receipts (part_id, project_id, qty, user_id, note) VALUES (?, ?, ?, ?, ?)",
                   (pp["part_id"], pid, diff, uid, "Úprava stavu v projekte"))
        consume_ordered(db, pid, pp["part_id"], diff)
        flash(f"{line['code']}: naskladnené navýšené na {new} ks.", "ok")
    elif request.form.get("mode") == "volny":
        db.execute("INSERT INTO receipts (part_id, project_id, qty, user_id, note) VALUES (?, ?, ?, ?, ?)",
                   (pp["part_id"], pid, diff, uid, "Presun do voľného skladu"))
        db.execute("INSERT INTO receipts (part_id, project_id, qty, user_id, note) VALUES (?, NULL, ?, ?, ?)",
                   (pp["part_id"], -diff, uid, f"Presun z projektu {project['name']}"))
        flash(f"{line['code']}: {-diff} ks presunutých do voľného skladu, v projekte zostáva {new} ks.", "ok")
    else:
        db.execute("INSERT INTO receipts (part_id, project_id, qty, user_id, note) VALUES (?, ?, ?, ?, ?)",
                   (pp["part_id"], pid, diff, uid, "Oprava stavu (odpísané)"))
        flash(f"{line['code']}: naskladnené opravené na {new} ks"
              + (" – diel je znova medzi chýbajúcimi." if new < line["qty_required"] else "."), "ok")
    db.commit()
    return redirect(url_for("main.project_detail", pid=pid))


@bp.route("/projekty/<int:pid>/diely/<int:pp_id>/objednane", methods=["POST"])
@login_required
def project_line_ordered(pid, pp_id):
    """Ručné zadanie počtu objednaných (ešte nedodaných) kusov."""
    db = get_db()
    line = next((l for l in project_lines(pid) if l["pp_id"] == pp_id), None) or abort(404)
    new = to_int(request.form.get("ordered"), -1)
    if new < 0:
        flash("Počet objednaných kusov nemôže byť záporný.", "error")
    elif new != line["qty_ordered"]:
        db.execute("UPDATE project_parts SET qty_ordered = ?, ordered_at = ? WHERE id = ?",
                   (new, datetime.now().strftime("%Y-%m-%d") if new else None, pp_id))
        db.commit()
        flash(f"{line['code']}: objednané {new} ks." if new else f"{line['code']}: objednávka zrušená.", "ok")
    return _back(url_for("main.project_detail", pid=pid))


def _back(default):
    back = request.form.get("back", "")
    return redirect(back if back.startswith("/") and not back.startswith("//") else default)


def _mark_ordered(lines, undo=None):
    """Chýbajúce neobjednané kusy označí ako objednané. Vracia počet kusov.

    undo = zoznam, do ktorého sa zapíše pôvodný stav (pre „Vrátiť späť“)."""
    db = get_db()
    today = datetime.now().strftime("%Y-%m-%d")
    total = 0
    for l in lines:
        if l["to_order"] > 0:
            new = l["qty_ordered"] + l["to_order"]
            db.execute("UPDATE project_parts SET qty_ordered = ?, ordered_at = ? WHERE id = ?", (new, today, l["pp_id"]))
            if undo is not None:
                undo.append({"t": "pp", "id": l["pp_id"], "old": l["qty_ordered"], "old_at": l.get("ordered_at"), "new": new})
            total += l["to_order"]
    db.commit()
    return total


def _save_undo(changes, total):
    """Uloží posledné hromadné označenie (pre tlačidlo „Vrátiť späť“). Pamätá sa len posledné na používateľa."""
    import json

    if not changes:
        return
    db = get_db()
    uid = current_user()["id"]
    db.execute("DELETE FROM order_undo WHERE user_id = ?", (uid,))
    db.execute("INSERT INTO order_undo (user_id, total, data) VALUES (?, ?, ?)", (uid, total, json.dumps(changes)))
    db.commit()


def last_undo():
    """Posledné označenie aktuálneho používateľa (max. 24 h staré) alebo None."""
    u = current_user()
    if not u:
        return None
    row = get_db().query("SELECT * FROM order_undo WHERE user_id = ? ORDER BY id DESC", (u["id"],), one=True)
    if not row:
        return None
    created = row["created_at"]
    if isinstance(created, str):
        try:
            created = datetime.fromisoformat(created[:19])
        except ValueError:
            created = None
    if created and (datetime.now() - created).total_seconds() > 86400:
        return None
    row["created"] = created
    return row


@bp.route("/objednavky/spat", methods=["POST"])
@login_required
def order_undo():
    """Vráti posledné hromadné „Označiť ako objednané“ do pôvodného stavu."""
    import json

    row = last_undo()
    if not row:
        flash("Nie je čo vrátiť späť.", "warn")
        return _back(url_for("main.to_order_view"))
    db = get_db()
    done = skipped = 0
    for c in json.loads(row["data"]):
        if c["t"] == "inq":
            cur = db.query("SELECT inquiry_at FROM parts WHERE id = ?", (c["id"],), one=True)
            if cur and not cur["inquiry_at"]:
                db.execute("UPDATE parts SET inquiry_at = ?, inquiry_qty = ? WHERE id = ?", (c["old_at"], c["old"], c["id"]))
            continue
        if c["t"] == "pp":
            cur = db.query("SELECT qty_ordered FROM project_parts WHERE id = ?", (c["id"],), one=True)
            table, col, col_at = "project_parts", "qty_ordered", "ordered_at"
        else:
            cur = db.query("SELECT qty_ordered_free AS qty_ordered FROM parts WHERE id = ?", (c["id"],), one=True)
            table, col, col_at = "parts", "qty_ordered_free", "ordered_free_at"
        if not cur:
            continue
        if int(cur["qty_ordered"] or 0) != c["new"]:
            skipped += 1          # medzitým sa zmenilo (príjem, ručná úprava) – necháme tak
            continue
        db.execute(f"UPDATE {table} SET {col} = ?, {col_at} = ? WHERE id = ?", (c["old"], c.get("old_at"), c["id"]))
        done += 1
    db.execute("DELETE FROM order_undo WHERE id = ?", (row["id"],))
    db.commit()
    msg = f"Vrátené späť – objednávka {row['total']} ks bola zrušená."
    if skipped:
        msg += f" {skipped} položiek sa medzitým zmenilo (príjem alebo úprava), tie zostali – opravte ich ručne."
    flash(msg, "ok" if not skipped else "warn")
    return _back(url_for("main.to_order_view"))


@bp.route("/projekty/<int:pid>/diely/neobjednavat", methods=["POST"])
@login_required
def project_lines_skip(pid):
    """Hromadne: označené diely sa (ne)budú objednávať – vyradenie z „Na objednanie“."""
    db = get_db()
    ids = [to_int(x, None) for x in request.form.getlist("pp_id")]
    ids = [i for i in ids if i]
    if not ids:
        flash("Označte aspoň jeden diel.", "error")
        return redirect(url_for("main.project_detail", pid=pid))
    skip = 0 if request.form.get("action") == "unskip" else 1
    for pp in ids:
        db.execute("UPDATE project_parts SET skip_order = ? WHERE id = ? AND project_id = ?", (skip, pp, pid))
    db.commit()
    flash(("Vyradené z objednávania" if skip else "Vrátené do objednávania") + f": {len(ids)}.", "ok")
    return redirect(url_for("main.project_detail", pid=pid))


@bp.route("/projekty/<int:pid>/diely/objednat", methods=["POST"])
@login_required
def project_lines_order(pid):
    """Hromadne: označené riadky projektu – všetko chýbajúce je objednané."""
    ids = {to_int(x, None) for x in request.form.getlist("pp_id")}
    lines = [l for l in project_lines(pid) if l["pp_id"] in ids]
    if not lines:
        flash("Označte aspoň jeden diel.", "error")
    else:
        undo = []
        n = _mark_ordered(lines, undo)
        _save_undo(undo, n)
        flash(f"Označené ako objednané: {n} ks." if n else "Označené diely nemajú čo objednať.", "ok" if n else "warn")
    return redirect(url_for("main.project_detail", pid=pid))


@bp.route("/na-objednanie")
@login_required
def to_order_view():
    """Na objednanie – zoskupenie (?podla=dodavatel|vyrobca|projekt) + kombinovateľné filtre
    ?dodavatel= ?vyrobca= ?projekt= (hodnota "-" = bez dodávateľa / výrobcu)."""
    all_items = to_order_list()
    mode = request.args.get("podla") or "dodavatel"
    by_maker, by_project = mode == "vyrobca", mode == "projekt"
    norm = lambda v: (v or "").strip()
    def arg(name):
        v = request.args.get(name)
        return None if v in (None, "") else ("" if v == "-" else v)
    sup, mk, proj = arg("dodavatel"), arg("vyrobca"), request.args.get("projekt") or None
    typ = request.args.get("typ") or None
    if typ not in dict(PART_KINDS) and typ != "eplan":
        typ = None
    order = lambda vals: sorted(vals, key=lambda s: (not s, s.lower()))
    suppliers = order({norm(p["supplier"]) for p in all_items})
    makers = order({norm(p["manufacturer"]) for p in all_items})
    projects_list = [(k, g["title"]) for k, g in _project_groups(all_items).items()]
    items = all_items
    if sup is not None:
        items = [p for p in items if norm(p["supplier"]) == sup]
    if mk is not None:
        items = [p for p in items if norm(p["manufacturer"]) == mk]
    if typ == "eplan":
        items = [p for p in items if p["eplan"]]
    elif typ:
        items = [p for p in items if p["kind"] == typ]
    if proj:
        items = _items_for_project(items, proj)
    filt = {k: v for k, v in (("dodavatel", request.args.get("dodavatel")), ("vyrobca", request.args.get("vyrobca")),
                              ("projekt", proj), ("typ", typ)) if v}
    if request.args.get("export") == "1":
        label = "_".join([x or "bez" for x in (sup, mk) if x is not None] + ([dict(PART_KINDS, eplan="Eplan")[typ]] if typ else []))
        return _to_order_export(items, label, proj)
    sk_lines, sk_stock = skipped_order_list()
    if proj:
        sk_lines = [l for l in sk_lines if str(l["project_id"]) == proj] if proj != "zasoba" else []
        sk_stock = sk_stock if proj == "zasoba" else []
    if sup is not None:
        sk_lines = [l for l in sk_lines if norm(l["supplier"]) == sup]; sk_stock = [r for r in sk_stock if norm(r["supplier"]) == sup]
    if mk is not None:
        sk_lines = [l for l in sk_lines if norm(l["manufacturer"]) == mk]; sk_stock = [r for r in sk_stock if norm(r["manufacturer"]) == mk]
    if typ == "eplan":
        sk_lines = [l for l in sk_lines if l.get("source") == "eplan"]; sk_stock = []
    elif typ:
        sk_lines = [l for l in sk_lines if l["kind"] == typ]; sk_stock = [x for x in sk_stock if x["kind"] == typ]
    kind_counts = {k: sum(1 for p in all_items if p["kind"] == k and p["to_order"]) for k, _ in PART_KINDS}
    kind_counts["eplan"] = sum(1 for p in all_items if p["eplan"] and p["to_order"])
    ctx = dict(undo=last_undo(), suppliers=suppliers, sk_lines=sk_lines, part_kinds=PART_KINDS, typ=typ, kind_counts=kind_counts, sk_stock=sk_stock, makers=makers, projects_list=projects_list,
               sup=sup, mk=mk, proj=proj, filt=filt, mode=mode, by_maker=by_maker, by_project=by_project,
               n_items=sum(1 for p in items if p["to_order"]),
               to_order=sum(p["to_order"] for p in items),
               ordered=sum(p["ordered"] + p["ordered_free"] for p in items),
               n_restock=sum(1 for p in items if p["restock"]),
               with_free=sum(1 for p in items if p["to_order_projects"] and p["free"]))
    if by_project:
        pgroups = _project_groups(items)
        if proj:
            pgroups = {k: g for k, g in pgroups.items() if str(k) == proj}
        return render_template("to_order.html", pgroups=pgroups, groups={}, **ctx)
    field = "manufacturer" if by_maker else "supplier"
    groups = {}
    for p in items:
        groups.setdefault(norm(p[field]), []).append(p)
    # skupiny s niečím na objednanie hore, čisto „čaká na dodanie“ dole
    groups = dict(sorted(groups.items(), key=lambda g: (not any(p["to_order"] for p in g[1]), not g[0], g[0].lower())))
    return render_template("to_order.html", groups=groups, pgroups={}, **ctx)


def _project_groups(items):
    """Zoznam „Na objednanie“ podľa projektov: {project_id | "zasoba": {"title", "project", "rows"}}."""
    groups = {}
    for p in items:
        for l in p["lines"]:
            g = groups.setdefault(l["project_id"], {"title": f"{l['project']['order_no']} {l['project']['name']}",
                                                    "project": l["project"], "rows": []})
            g["rows"].append(dict(p, line=l, row_to_order=l["to_order"], row_ordered=l["qty_ordered"]))
        if p["min_stock"] or p["ordered_free"]:
            g = groups.setdefault("zasoba", {"title": "📦 Zásoba (voľný sklad)", "project": None, "rows": []})
            g["rows"].append(dict(p, line=None, row_to_order=p["restock"], row_ordered=p["ordered_free"]))
    for g in groups.values():
        g["rows"].sort(key=lambda r: (not r["row_to_order"], (r["supplier"] or "").lower(), r["code"]))
    # projekty podľa termínu, zásoba na koniec; čo už netreba objednávať, nižšie
    return dict(sorted(groups.items(), key=lambda kv: (
        kv[0] == "zasoba", not any(r["row_to_order"] for r in kv[1]["rows"]),
        kv[1]["project"]["deadline"] is None if kv[1]["project"] else True,
        str(kv[1]["project"]["deadline"] or "") if kv[1]["project"] else "")))


def _items_for_project(items, proj):
    """Položky len pre jeden projekt (alebo „zasoba“) – množstvá prepočítané len pre neho."""
    out = []
    for p in items:
        if proj == "zasoba":
            if p["restock"] or p["ordered_free"]:
                out.append(dict(p, lines=[], to_order=p["restock"], ordered=0))
            continue
        lines = [l for l in p["lines"] if str(l["project_id"]) == str(proj)]
        if lines:
            out.append(dict(p, lines=lines, to_order=sum(l["to_order"] for l in lines),
                            ordered=sum(l["ordered"] for l in lines), restock=0, ordered_free=0))
    return out


@bp.route("/na-objednanie", methods=["POST"])
@login_required
def to_order_mark():
    """Označené diely: chýbajúce kusy projektov + doplnenie zásoby + zadané „navyše“ sú objednané."""
    ids = {to_int(x, None) for x in request.form.getlist("part_id")}
    items = [p for p in to_order_list() if p["part_id"] in ids]
    proj = request.form.get("projekt")
    if proj:          # označuje sa len v rámci jedného projektu (alebo len zásoba)
        items = _items_for_project(items, proj)
    if not items:
        flash("Označte aspoň jeden diel.", "error")
        return _back(url_for("main.to_order_view"))
    undo = []
    total = _mark_ordered([l for p in items for l in p["lines"]], undo)
    db = get_db()
    today = datetime.now().strftime("%Y-%m-%d")
    for p in items:
        extra = max(to_int(request.form.get(f"extra_{p['part_id']}"), 0), 0)
        stock = p["restock"] + extra
        if stock:
            old = db.query("SELECT qty_ordered_free, ordered_free_at FROM parts WHERE id = ?", (p["part_id"],), one=True)
            new = int(old["qty_ordered_free"] or 0) + stock
            db.execute("UPDATE parts SET qty_ordered_free = ?, ordered_free_at = ? WHERE id = ?", (new, today, p["part_id"]))
            undo.append({"t": "part", "id": p["part_id"], "old": int(old["qty_ordered_free"] or 0),
                         "old_at": old["ordered_free_at"], "new": new})
            total += stock
    for p in items:   # dopyt sa zmenil na objednávku
        if p.get("inquiry_at"):
            db.execute("UPDATE parts SET inquiry_at = NULL, inquiry_qty = NULL WHERE id = ?", (p["part_id"],))
            undo.append({"t": "inq", "id": p["part_id"], "old": p["inquiry_qty"], "old_at": p["inquiry_at"], "new": None})
    db.commit()
    _save_undo(undo, total)
    flash(f"Označené ako objednané: {total} ks." if total else "Označené diely nemajú čo objednať – zadajte počet „navyše“.",
          "ok" if total else "warn")
    return _back(url_for("main.to_order_view"))


@bp.route("/na-objednanie/dopyt", methods=["POST"])
@login_required
def to_order_inquiry():
    """Označené diely: dopyt bol odoslaný dodávateľovi (na množstvo „treba objednať“ + navyše)."""
    ids = {to_int(x, None) for x in request.form.getlist("part_id")}
    items = [p for p in to_order_list() if p["part_id"] in ids]
    if not items:
        flash("Označte aspoň jeden diel.", "error")
        return _back(url_for("main.to_order_view"))
    db = get_db()
    today = datetime.now().strftime("%Y-%m-%d")
    for p in items:
        qty = p["to_order"] + max(to_int(request.form.get(f"extra_{p['part_id']}"), 0), 0)
        db.execute("UPDATE parts SET inquiry_at = ?, inquiry_qty = ? WHERE id = ?", (today, qty or None, p["part_id"]))
    db.commit()
    flash(f"Označené ako vydopytované: {len(items)} {'diel' if len(items) == 1 else 'diely' if len(items) < 5 else 'dielov'}.", "ok")
    return _back(url_for("main.to_order_view"))


@bp.route("/na-objednanie/vyradit", methods=["POST"])
@login_required
def to_order_skip():
    """Označené diely sa vyradia z „Na objednanie“ (neobjednávajú sa), v projekte zostávajú.

    S poľom „projekt“ len pre daný projekt (alebo „zasoba“ = nedopĺňať min. zásobu)."""
    ids = {to_int(x, None) for x in request.form.getlist("part_id")} - {None}
    proj = request.form.get("projekt") or None
    if not ids:
        flash("Označte aspoň jeden diel.", "error")
        return _back(url_for("main.to_order_view"))
    items = [p for p in to_order_list() if p["part_id"] in ids]
    if proj:
        items = _items_for_project(items, proj)
    db = get_db()
    n_lines = n_stock = 0
    for p in items:
        for l in p["lines"]:
            if l["to_order"]:
                db.execute("UPDATE project_parts SET skip_order = 1 WHERE id = ?", (l["pp_id"],))
                n_lines += 1
        if p["restock"] and (proj is None or proj == "zasoba"):
            db.execute("UPDATE parts SET skip_restock = 1 WHERE id = ?", (p["part_id"],))
            n_stock += 1
    db.commit()
    if n_lines or n_stock:
        flash(f"Vyradené z objednávania: {len({p['part_id'] for p in items})} "
              "– nájdete ich dole v časti „Vyradené z objednávania“, odkiaľ ich viete vrátiť.", "ok")
    else:
        flash("Pri označených dieloch nebolo čo vyradiť (už sú objednané).", "error")
    return _back(url_for("main.to_order_view"))


@bp.route("/na-objednanie/vratit", methods=["POST"])
@login_required
def to_order_unskip():
    """Vrátiť vyradené riadky projektov (pp_id) / doplnenie zásoby (stock_id) späť do objednávania."""
    db = get_db()
    pps = {to_int(x, None) for x in request.form.getlist("pp_id")} - {None}
    stock = {to_int(x, None) for x in request.form.getlist("stock_id")} - {None}
    for pp in pps:
        db.execute("UPDATE project_parts SET skip_order = 0 WHERE id = ?", (pp,))
    for pid in stock:
        db.execute("UPDATE parts SET skip_restock = 0 WHERE id = ?", (pid,))
    db.commit()
    if pps or stock:
        flash("Vrátené do objednávania.", "ok")
    return _back(url_for("main.to_order_view"))


@bp.route("/diely/<int:part_id>/dopyt", methods=["POST"])
@login_required
def part_inquiry(part_id):
    """Zrušenie / úprava dopytu pri jednom diele (qty=0 → zrušiť)."""
    db = get_db()
    part = db.query("SELECT * FROM parts WHERE id = ?", (part_id,), one=True) or abort(404)
    qty = max(to_int(request.form.get("qty"), 0), 0)
    if qty:
        db.execute("UPDATE parts SET inquiry_at = ?, inquiry_qty = ? WHERE id = ?",
                   (part.get("inquiry_at") or datetime.now().strftime("%Y-%m-%d"), qty, part_id))
    else:
        db.execute("UPDATE parts SET inquiry_at = NULL, inquiry_qty = NULL WHERE id = ?", (part_id,))
    db.commit()
    return _back(url_for("main.to_order_view"))


@bp.route("/diely/<int:part_id>/objednane-do-zasoby", methods=["POST"])
@login_required
def part_ordered_free(part_id):
    """Ručne: koľko kusov je objednaných do voľného skladu (zásoby)."""
    db = get_db()
    part = db.query("SELECT * FROM parts WHERE id = ?", (part_id,), one=True) or abort(404)
    if request.form.get("add"):
        new = (part.get("qty_ordered_free") or 0) + max(to_int(request.form.get("add"), 0), 0)
    else:
        new = max(to_int(request.form.get("ordered"), 0), 0)
    db.execute("UPDATE parts SET qty_ordered_free = ?, ordered_free_at = ? WHERE id = ?",
               (new, datetime.now().strftime("%Y-%m-%d") if new else None, part_id))
    db.commit()
    flash(f"{part['code']}: objednané do zásoby {new} {part['unit']}." if new else f"{part['code']}: objednávka do zásoby zrušená.", "ok")
    return _back(url_for("main.part_detail", part_id=part_id))


def _to_order_export(items, sup, proj=None):
    from openpyxl import Workbook
    from openpyxl.styles import Font

    wb = Workbook()
    ws = wb.active
    ws.title = "Na objednanie"
    ws.append(["Dodávateľ", "Objednávacie číslo", "EAN", "Názov", "Výrobca", "Označenie", "Objednať", "Jednotka",
               "Už objednané", "Voľný sklad", "Projekty / zásoba", "Vydopytované"])
    for c in ws[1]:
        c.font = Font(bold=True)
    for p in items:
        if not p["to_order"]:
            continue
        ws.append([p["supplier"] or "", p["order_code"] or "", p["ean"] or "", p["name"], p["manufacturer"] or "",
                   p["code"], p["to_order"], p["unit"], (p["ordered"] + p["ordered_free"]) or None, p["free"] or None,
                   ", ".join([f"{l['project']['order_no']} ({l['to_order']})" for l in p["lines"] if l["to_order"]]
                             + ([f"zásoba ({p['restock']}, min. {p['min_stock']})"] if p["restock"] else [])),
                   (f"{p['inquiry_qty'] or ''} ks · {p['inquiry_at']}" if p.get("inquiry_at") else "")])
    for col, w in zip("ABCDEFGHIJKL", (20, 26, 16, 40, 18, 12, 10, 9, 12, 11, 40, 18)):
        ws.column_dimensions[col].width = w
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    pname = ""
    if proj == "zasoba":
        pname = "_zasoba"
    elif proj:
        row = get_db().query("SELECT order_no FROM projects WHERE id = ?", (to_int(proj, 0),), one=True)
        pname = f"_{row['order_no']}" if row else ""
    name = "na_objednanie" + (f"_{sup}" if sup else "") + pname + f"_{datetime.now():%Y%m%d}.xlsx"
    return send_file(buf, as_attachment=True, download_name=name.replace("/", "-").replace(" ", "_"),
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@bp.route("/projekty/<int:pid>/diely/na-stroji", methods=["POST"])
@login_required
def project_lines_integrated(pid):
    """Označí vybrané položky kusovníka, že sú už zaintegrované na stroji (alebo označenie zruší)."""
    db = get_db()
    db.query("SELECT id FROM projects WHERE id = ?", (pid,), one=True) or abort(404)
    ids = [to_int(x, None) for x in request.form.getlist("pp_id")]
    ids = [i for i in ids if i]
    on = 1 if request.form.get("action", "on") == "on" else 0
    if not ids:
        flash("Označte aspoň jeden diel.", "error")
        return redirect(url_for("main.project_detail", pid=pid))
    marks = ",".join("?" * len(ids))
    db.execute(f"UPDATE project_parts SET integrated = ?, integrated_qty = {'qty_required' if on else '0'} "
               f"WHERE project_id = ? AND id IN ({marks})", (on, pid, *ids))
    db.commit()
    n = len(ids)
    if on:
        what = ("položka bola označená" if n == 1 else "položky boli označené" if n < 5 else "položiek bolo označených")
        flash(f"{n} {what} ako zaintegrované na stroji – pri príjme sa už neponúkajú.", "ok")
    else:
        what = ("položka znova čaká" if n == 1 else "položky znova čakajú" if n < 5 else "položiek znova čaká")
        flash(f"{n} {what} na naskladnenie.", "ok")
    return redirect(url_for("main.project_detail", pid=pid))


@bp.route("/projekty/<int:pid>/diely/<int:pp_id>/poznamka", methods=["POST"])
@login_required
def project_line_note(pid, pp_id):
    """Poznámka k dielu v rámci projektu (iná ako poznámka na skladovej karte)."""
    db = get_db()
    db.query("SELECT id FROM project_parts WHERE id = ? AND project_id = ?", (pp_id, pid), one=True) or abort(404)
    note = request.form.get("note", "").replace("\r\n", "\n").strip()[:1000] or None
    db.execute("UPDATE project_parts SET note = ? WHERE id = ?", (note, pp_id))
    db.commit()
    if request.headers.get("X-Requested-With"):
        return ("", 204)
    return redirect(url_for("main.project_detail", pid=pid))


@bp.route("/projekty/<int:pid>/diely/<int:pp_id>/na-stroji", methods=["POST"])
@login_required
def project_line_integrated_qty(pid, pp_id):
    """Počet kusov dielu, ktoré sú už zaintegrované na stroji (0 = žiadne, všetky = celý diel na stroji)."""
    db = get_db()
    pp = db.query("SELECT * FROM project_parts WHERE id = ? AND project_id = ?", (pp_id, pid), one=True) or abort(404)
    req = int(pp["qty_required"] or 0)
    qty = min(max(to_int(request.form.get("qty"), 0), 0), req)
    db.execute("UPDATE project_parts SET integrated_qty = ?, integrated = ? WHERE id = ?",
               (qty, 1 if req and qty >= req else 0, pp_id))
    db.commit()
    code = db.scalar("SELECT code FROM parts WHERE id = ?", (pp["part_id"],))
    if qty >= req and req:
        flash(f"{code}: celý diel ({req} ks) je na stroji – pri príjme sa už neponúka.", "ok")
    elif qty:
        flash(f"{code}: {qty} z {req} ks je na stroji – naskladniť treba ešte {req - qty} ks.", "ok")
    else:
        flash(f"{code}: žiadne kusy nie sú na stroji.", "ok")
    return redirect(url_for("main.project_detail", pid=pid))


@bp.route("/projekty/<int:pid>/diely/<int:pp_id>", methods=["POST"])
@admin_required
def project_line_update(pid, pp_id):
    db = get_db()
    if request.form.get("action") == "remove":
        moved = _remove_project_lines(pid, [pp_id])
        flash("Položka bola odobratá z projektu."
              + (f" Naskladnené kusy ({moved} ks) sa presunuli do voľného skladu." if moved else ""), "ok")
    else:
        qty = to_int(request.form.get("qty"), -1)
        if qty < 1:
            flash("Množstvo musí byť aspoň 1.", "error")
        else:
            db.execute("UPDATE project_parts SET qty_required = ? WHERE id = ? AND project_id = ?", (qty, pp_id, pid))
            flash("Množstvo bolo upravené.", "ok")
    db.commit()
    return redirect(url_for("main.project_detail", pid=pid))


def _remove_project_lines(pid, pp_ids):
    """Odoberie riadky kusovníka; kusy, ktoré už boli pre projekt naskladnené, presunie do voľného skladu.
    Vracia počet presunutých kusov."""
    db = get_db()
    project = db.query("SELECT name FROM projects WHERE id = ?", (pid,), one=True) or abort(404)
    uid = current_user()["id"]
    moved = 0
    for l in project_lines(pid):
        if l["pp_id"] not in pp_ids:
            continue
        if l["received"] > 0:
            db.execute("INSERT INTO receipts (part_id, project_id, qty, user_id, note) VALUES (?, ?, ?, ?, ?)",
                       (l["part_id"], pid, -l["received"], uid, "Diel odobratý z projektu – presun do voľného skladu"))
            db.execute("INSERT INTO receipts (part_id, project_id, qty, user_id, note) VALUES (?, NULL, ?, ?, ?)",
                       (l["part_id"], l["received"], uid, f"Diel odobratý z projektu {project['name']}"))
            moved += l["received"]
        db.execute("DELETE FROM project_parts WHERE id = ? AND project_id = ?", (l["pp_id"], pid))
    db.commit()
    return moved


@bp.route("/projekty/<int:pid>/diely/odobrat", methods=["POST"])
@admin_required
def project_lines_remove(pid):
    """Hromadne odoberie označené diely z projektu."""
    ids = {to_int(x, None) for x in request.form.getlist("pp_id")} - {None}
    if not ids:
        flash("Označte aspoň jeden diel.", "error")
        return redirect(url_for("main.project_detail", pid=pid))
    moved = _remove_project_lines(pid, ids)
    n = len(ids)
    what = "položka bola odobratá" if n == 1 else "položky boli odobraté" if n < 5 else "položiek bolo odobratých"
    flash(f"{n} {what} z projektu."
          + (f" Naskladnené kusy ({moved} ks) sa presunuli do voľného skladu." if moved else ""), "ok")
    return redirect(url_for("main.project_detail", pid=pid))


@bp.route("/projekty/<int:pid>/import", methods=["POST"])
@admin_required
def project_import(pid):
    db = get_db()
    db.query("SELECT id FROM projects WHERE id = ?", (pid,), one=True) or abort(404)
    f = request.files.get("file")
    if not f or not f.filename:
        flash("Vyberte súbor (XLSX, CSV alebo EPLAN XML).", "error")
        return redirect(url_for("main.project_detail", pid=pid))
    if f.filename.lower().endswith(".xml"):
        return _eplan_upload(f, str(pid), fallback=url_for("main.project_detail", pid=pid))
    try:
        bom = read_bom(f)
    except Exception as exc:
        flash(f"Súbor sa nepodarilo načítať: {exc}", "error")
        return redirect(url_for("main.project_detail", pid=pid))
    st = import_bom_items(pid, bom["items"])
    db.commit()
    flash(f"Import hotový: {st['linked']} položiek v projekte, {st['created']} nových skladových kariet"
          + (f", {st['matched']} priradených k existujúcim kartám" if st["matched"] else "")
          + (f", {st['images']} obrázkov" if st["images"] else "") + ".", "ok")
    return redirect(url_for("main.project_detail", pid=pid))


@bp.route("/projekty/import", methods=["POST"])
@admin_required
def project_import_new():
    """Nový projekt priamo z kusovníka – názov a číslo zakázky sa načítajú z hlavičky súboru."""
    db = get_db()
    f = request.files.get("file")
    if not f or not f.filename:
        flash("Vyberte súbor s kusovníkom (XLSX, CSV alebo EPLAN XML).", "error")
        return redirect(url_for("main.projects"))
    if f.filename.lower().endswith(".xml"):
        return _eplan_upload(f, "novy", fallback=url_for("main.projects"),
                             name=request.form.get("name", ""), order_no=request.form.get("order_no", ""))
    try:
        bom = read_bom(f)
    except Exception as exc:
        flash(f"Súbor sa nepodarilo načítať: {exc}", "error")
        return redirect(url_for("main.projects"))
    meta = bom["meta"]
    base = os.path.splitext(os.path.basename(f.filename))[0]
    name = (request.form.get("name") or "").strip() or meta.get("device") or meta.get("assembly") or base
    order_no = (request.form.get("order_no") or "").strip() or meta.get("serial") or meta.get("assembly") or base
    existing = db.query("SELECT id, name FROM projects WHERE LOWER(order_no) = LOWER(?) AND status = 'aktivny'",
                        (order_no,), one=True)
    if existing:
        pid, name = existing["id"], existing["name"]
        note_new = False
    else:
        note = "\n".join(x for x in [
            f"Importované z kusovníka: {f.filename}",
            f"Zostava: {meta['assembly']}" if meta.get("assembly") else "",
            f"Typ: {meta['type']}" if meta.get("type") else "",
            f"Rok výroby: {meta['year']}" if meta.get("year") else "",
            f"Autor kusovníka: {meta['author']}" if meta.get("author") else ""] if x)
        pid = db.execute("INSERT INTO projects (name, order_no, note, status) VALUES (?, ?, ?, 'aktivny') RETURNING id",
                         (name[:200], order_no[:100], note))
        note_new = True
    st = import_bom_items(pid, bom["items"])
    db.commit()
    if note_new:
        _notify_project(pid)
    flash(("Vytvorený projekt" if note_new else "Kusovník pridaný do existujúceho projektu")
          + f" „{name}“ (zákazka {order_no}): {st['linked']} položiek, {st['created']} nových skladových kariet"
          + (f", {st['matched']} priradených k existujúcim kartám" if st["matched"] else "")
          + (f", {st['images']} obrázkov" if st["images"] else "") + ".", "ok")
    return redirect(url_for("main.project_detail", pid=pid))


# --- EPLAN XML: náhľad pred importom ------------------------------------------------

def _eplan_path(token):
    import re

    if not re.fullmatch(r"[0-9a-f]{32}", token or ""):
        abort(404)
    return os.path.join(current_app.config["UPLOAD_FOLDER"], f"eplan_{token}.json")


def _eplan_upload(f, target, fallback, name="", order_no=""):
    import json
    import uuid

    try:
        parsed = parse_eplan_xml(f.stream)
    except Exception as exc:
        flash(f"EPLAN súbor sa nepodarilo načítať: {exc}", "error")
        return redirect(fallback)
    if not parsed["articles"]:
        flash("V súbore sa nenašli žiadne artikle (diely s číslom artikla).", "error")
        return redirect(fallback)
    base = os.path.splitext(os.path.basename(f.filename))[0]
    parsed.update({"filename": f.filename, "target": target,
                   "name": name.strip() or base, "order_no": order_no.strip() or base})
    token = uuid.uuid4().hex
    with open(_eplan_path(token), "w", encoding="utf-8") as fh:
        json.dump(parsed, fh, ensure_ascii=False)
    return redirect(url_for("main.eplan_preview", token=token))


@bp.route("/import/eplan/<token>", methods=["GET", "POST"])
@admin_required
def eplan_preview(token):
    import json

    path = _eplan_path(token)
    if not os.path.exists(path):
        flash("Náhľad importu vypršal – nahrajte súbor znova.", "error")
        return redirect(url_for("main.projects"))
    with open(path, encoding="utf-8") as fh:
        parsed = json.load(fh)
    db = get_db()
    target = parsed["target"]
    project = None
    if target != "novy":
        project = db.query("SELECT * FROM projects WHERE id = ?", (to_int(target),), one=True)
        if not project:
            os.remove(path)
            abort(404)
    if request.method == "POST":
        selected = [s for s in parsed["structures"] if request.form.get("s_" + s)]
        if not selected:
            flash("Vyberte aspoň jednu časť projektu (štruktúru), z ktorej sa majú diely započítať.", "error")
            return redirect(url_for("main.eplan_preview", token=token))
        excluded = {a["partno"] for i, a in enumerate(parsed["articles"]) if not request.form.get(f"a_{i}")}
        meters = {a["partno"] for i, a in enumerate(parsed["articles"]) if a.get("cable") and request.form.get(f"m_{i}")}
        items = eplan_items(parsed, selected, excluded, meters)
        if project is None:
            name = request.form.get("name", "").strip() or parsed["name"]
            order_no = request.form.get("order_no", "").strip() or parsed["order_no"]
            existing = db.query("SELECT id FROM projects WHERE LOWER(order_no) = LOWER(?) AND status = 'aktivny'",
                                (order_no,), one=True)
            created_new = not existing
            if existing:
                pid = existing["id"]
            else:
                pid = db.execute(
                    "INSERT INTO projects (name, order_no, note, status) VALUES (?, ?, ?, 'aktivny') RETURNING id",
                    (name[:200], order_no[:100],
                     f"Importované z EPLAN: {parsed['filename']}\nZapočítané časti: {', '.join(selected)}"))
        else:
            pid = project["id"]
        st = import_bom_items(pid, items, source="eplan")
        db.commit()
        os.remove(path)
        if project is None and created_new:
            _notify_project(pid)
        flash(f"EPLAN import hotový: {st['linked']} položiek v projekte, {st['created']} nových skladových kariet"
              + (f", {st['matched']} priradených k existujúcim kartám" if st["matched"] else "") + ".", "ok")
        return redirect(url_for("main.project_detail", pid=pid))
    # predvolene započítame všetky časti; '&…' (dokumentačné stránky) označíme upozornením
    return render_template("eplan_preview.html", p=parsed, token=token, project=project)


@bp.route("/projekty/<int:pid>/export.xlsx")
@login_required
def project_export(pid):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill

    db = get_db()
    project = db.query("SELECT * FROM projects WHERE id = ?", (pid,), one=True) or abort(404)
    lines = project_lines(pid)
    wb = Workbook()
    ws = wb.active
    ws.title = "Diely"
    ws.append([f"{project['name']} – zákazka {project['order_no']}"])
    ws["A1"].font = Font(bold=True, size=14)
    ws.append([])
    head = ["Označenie", "Objednávacie číslo", "EAN", "Názov", "Poznámka", "Výrobca", "Umiestnenie", "Potrebné", "Na stroji", "Naskladnené", "Chýba", "Objednané", "Objednať", "Stav"]
    ws.append(head)
    for c in ws[3]:
        c.font = Font(bold=True)
    fills = {"ok": "D6F2D6", "partial": "FFF0C2", "missing": "F8D7D7", "integrated": "DCE8FA"}
    labels = {"ok": "Naskladnené", "partial": "Čiastočne", "missing": "Chýba", "integrated": "Na stroji"}
    for l in lines:
        ws.append([l["code"], l["order_code"], l.get("ean"), l["name"], l.get("pp_note") or "", l["manufacturer"], location_label(l), l["qty_required"],
                   l["integrated_qty"] or None, l["received"], l["missing"], l["ordered"] or None, l["to_order"] or None, labels[l["state"]]])
        for c in ws[ws.max_row]:
            c.fill = PatternFill("solid", fgColor=fills[l["state"]])
    for col, w in zip("ABCDEFGHIJKLMN", (14, 22, 16, 40, 30, 18, 30, 10, 10, 12, 10, 11, 10, 14)):
        ws.column_dimensions[col].width = w
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    fname = f"zakazka_{project['order_no']}_{datetime.now():%Y%m%d}.xlsx".replace("/", "-")
    return send_file(buf, as_attachment=True, download_name=fname,
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@bp.route("/sablona-kusovnika.xlsx")
@login_required
def bom_template():
    from openpyxl import Workbook
    from openpyxl.styles import Font

    wb = Workbook()
    ws = wb.active
    ws.append(["Označenie", "Objednávacie číslo", "EAN", "Názov", "Výrobca", "Dodávateľ", "Množstvo"])
    for c in ws[1]:
        c.font = Font(bold=True)
    ws.append(["", "6ES7214-1AG40-0XB0", "", "PLC S7-1200 CPU 1214C", "Siemens", "", 2])
    for col, w in zip("ABCDEFG", (14, 24, 16, 40, 18, 18, 10)):
        ws.column_dimensions[col].width = w
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return send_file(buf, as_attachment=True, download_name="sablona_kusovnika.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


# =============================================================================
# Skladové karty (diely)
# =============================================================================

def _kind_filter(rows):
    """Filter podľa typu dielu (?typ=plech|tlac|cnc|spojovak|ostatne|eplan) pre zoznamy skladových kariet.

    Vracia (vyfiltrované riadky, zvolený typ, počty podľa typu z nevyfiltrovaných riadkov)."""
    eplan_ids = {r["part_id"] for r in get_db().query("SELECT DISTINCT part_id FROM project_parts WHERE source = 'eplan'")}
    for r in rows:
        r["kind"] = part_kind(r.get("order_code"), r.get("code"))
        r["eplan"] = r["id"] in eplan_ids
    counts = {k: sum(1 for r in rows if r["kind"] == k) for k, _ in PART_KINDS}
    counts["eplan"] = sum(1 for r in rows if r["eplan"])
    typ = request.args.get("typ") or None
    if typ == "eplan":
        rows = [r for r in rows if r["eplan"]]
    elif typ in dict(PART_KINDS):
        rows = [r for r in rows if r["kind"] == typ]
    else:
        typ = None
    return rows, typ, counts


@bp.route("/diely")
@login_required
def parts():
    db = get_db()
    q = request.args.get("q", "").strip()
    sql = """SELECT pa.*,
               (SELECT COALESCE(SUM(qty), 0) FROM receipts r WHERE r.part_id = pa.id) AS stock,
               (SELECT COALESCE(SUM(qty), 0) FROM receipts r WHERE r.part_id = pa.id AND r.project_id IS NULL) AS free,
               (SELECT COALESCE(SUM(pp.qty_required), 0) FROM project_parts pp
                  JOIN projects pr ON pr.id = pp.project_id
                  WHERE pp.part_id = pa.id AND pr.status = 'aktivny') AS planned
             FROM parts pa"""
    only_free = request.args.get("volne") == "1"
    rack_filter = to_int(request.args.get("regal"), None)
    loc_filter = to_int(request.args.get("lokacia"), None)
    rows = db.query(sql + " ORDER BY pa.code")
    if rack_filter:
        rows = [r for r in rows if r["rack_id"] == rack_filter]
    if loc_filter:
        rows = [r for r in rows if (location_parts(r)[0] or {}).get("id") == loc_filter]
    if q:
        found = search_parts(q, limit=500)
        order = {p["id"]: i for i, p in enumerate(found)}
        matched = {p["id"]: p["matched"] for p in found}
        rows = [r for r in rows if r["id"] in order]
        for r in rows:
            r["matched"] = matched[r["id"]]
        rows.sort(key=lambda r: order[r["id"]])
    if only_free:
        rows = [r for r in rows if int(r["free"] or 0) > 0]
    rows, typ, kind_counts = _kind_filter(rows)
    return render_template("parts.html", parts=rows[:500], q=q, only_free=only_free,
                           part_kinds=PART_KINDS, typ=typ, kind_counts=kind_counts,
                           rack=racks_map().get(rack_filter), loc=locations_map().get(loc_filter))


# =============================================================================
# Regály
# =============================================================================

@bp.route("/regaly", methods=["GET", "POST"])
@login_required
def racks():
    db = get_db()
    if request.method == "POST":
        if request.form.get("kind") == "location":
            name = request.form.get("name", "").strip()[:100]
            if not name:
                flash("Zadajte názov lokácie (napr. Hlavný sklad).", "error")
            elif db.scalar("SELECT COUNT(*) FROM locations WHERE LOWER(name) = LOWER(?)", (name,)):
                flash(f"Lokácia {name} už existuje.", "error")
            else:
                db.execute("INSERT INTO locations (name, note) VALUES (?, ?)",
                           (name, request.form.get("note", "").strip() or None))
                db.commit()
                flash(f"Lokácia {name} bola pridaná.", "ok")
            return redirect(url_for("main.racks"))
        code = request.form.get("code", "").strip().upper()[:30]
        loc_id = _valid_location(request.form.get("location_id"))
        if not code:
            flash("Zadajte označenie regálu (napr. R1).", "error")
        elif _rack_exists(code, loc_id):
            flash(f"Regál {code} v tejto lokácii už existuje.", "error")
        else:
            db.execute(
                "INSERT INTO racks (code, name, location_id, shelf_count, project_id, note) VALUES (?, ?, ?, ?, ?, ?)",
                (code, request.form.get("name", "").strip() or None, loc_id, _shelf_count(),
                 to_int(request.form.get("project_id"), None), request.form.get("note", "").strip() or None))
            db.commit()
            flash(f"Regál {code} bol pridaný.", "ok")
        return redirect(url_for("main.racks"))
    counts = {r["rack_id"]: r["n"] for r in db.query(
        "SELECT rack_id, COUNT(*) AS n FROM parts WHERE rack_id IS NOT NULL GROUP BY rack_id")}
    rows = list(racks_map().values())
    for r in rows:
        r["parts"] = counts.get(r["id"], 0)
    locations = list(locations_map().values())
    for l in locations:
        l["racks"] = sum(1 for r in rows if r["location_id"] == l["id"])
        l["parts"] = sum(r["parts"] for r in rows if r["location_id"] == l["id"]) + int(db.scalar(
            "SELECT COUNT(*) FROM parts WHERE rack_id IS NULL AND location_id = ?", (l["id"],)) or 0)
    projects = db.query("SELECT id, name, order_no FROM projects ORDER BY status, name")
    return render_template("racks.html", racks=rows, locations=locations, projects=projects)


def _valid_location(value):
    lid = to_int(value, None)
    return lid if lid in locations_map() else None


def _shelf_count():
    n = to_int(request.form.get("shelf_count"), 0)
    return max(0, min(n, 50)) or None


def _rack_exists(code, location_id, exclude_id=None):
    db = get_db()
    sql = "SELECT COUNT(*) FROM racks WHERE UPPER(code) = ? AND " + (
        "location_id = ?" if location_id else "location_id IS NULL")
    params = [code] + ([location_id] if location_id else [])
    if exclude_id:
        sql += " AND id <> ?"
        params.append(exclude_id)
    return bool(db.scalar(sql, params))


@bp.route("/regaly/<int:rack_id>", methods=["POST"])
@login_required
def rack_update(rack_id):
    db = get_db()
    rack = db.query("SELECT * FROM racks WHERE id = ?", (rack_id,), one=True) or abort(404)
    if request.form.get("action") == "delete":
        if current_user()["role"] != "admin":
            abort(403)
        db.execute("UPDATE parts SET location_id = ? WHERE rack_id = ? AND location_id IS NULL",
                   (rack["location_id"], rack_id))
        db.execute("UPDATE parts SET rack_id = NULL WHERE rack_id = ?", (rack_id,))
        db.execute("DELETE FROM racks WHERE id = ?", (rack_id,))
        db.commit()
        flash(f"Regál {rack['code']} bol zmazaný. Diely v ňom zostali bez regálu.", "ok")
        return redirect(url_for("main.racks"))
    code = request.form.get("code", "").strip().upper()[:30] or rack["code"]
    loc_id = _valid_location(request.form.get("location_id"))
    if _rack_exists(code, loc_id, exclude_id=rack_id):
        flash(f"Regál {code} v tejto lokácii už existuje.", "error")
        return redirect(url_for("main.racks"))
    db.execute("UPDATE racks SET code = ?, name = ?, location_id = ?, shelf_count = ?, project_id = ?, note = ? WHERE id = ?",
               (code, request.form.get("name", "").strip() or None, loc_id, _shelf_count(),
                to_int(request.form.get("project_id"), None),
                request.form.get("note", "").strip() or None, rack_id))
    db.commit()
    flash(f"Regál {code} bol uložený.", "ok")
    return redirect(url_for("main.racks"))


@bp.route("/lokacie/<int:loc_id>", methods=["POST"])
@login_required
def location_update(loc_id):
    db = get_db()
    loc = db.query("SELECT * FROM locations WHERE id = ?", (loc_id,), one=True) or abort(404)
    if request.form.get("action") == "delete":
        if current_user()["role"] != "admin":
            abort(403)
        db.execute("UPDATE racks SET location_id = NULL WHERE location_id = ?", (loc_id,))
        db.execute("UPDATE parts SET location_id = NULL WHERE location_id = ?", (loc_id,))
        db.execute("DELETE FROM locations WHERE id = ?", (loc_id,))
        db.commit()
        flash(f"Lokácia {loc['name']} bola zmazaná. Jej regály zostali bez lokácie.", "ok")
        return redirect(url_for("main.racks"))
    name = request.form.get("name", "").strip()[:100] or loc["name"]
    if db.scalar("SELECT COUNT(*) FROM locations WHERE LOWER(name) = LOWER(?) AND id <> ?", (name, loc_id)):
        flash(f"Lokácia {name} už existuje.", "error")
        return redirect(url_for("main.racks"))
    db.execute("UPDATE locations SET name = ?, note = ? WHERE id = ?",
               (name, request.form.get("note", "").strip() or None, loc_id))
    db.commit()
    flash(f"Lokácia {name} bola uložená.", "ok")
    return redirect(url_for("main.racks"))


@bp.route("/volny-sklad")
@login_required
def free_stock_view():
    """Diely na voľnom sklade + projekty, v ktorých tieto diely ešte chýbajú."""
    db = get_db()
    free = free_stock_map()
    parts = []
    if free:
        all_parts = {p["id"]: p for p in db.query("SELECT * FROM parts")}
        projects = {p["id"]: p for p in db.query("SELECT * FROM projects WHERE status = 'aktivny'")}
        lines = [enrich(l) for l in db.query(LINES_SQL)]
        need = {}
        for l in lines:
            if l["missing"] > 0 and l["project_id"] in projects and l["part_id"] in free:
                l["project"] = projects[l["project_id"]]
                need.setdefault(l["part_id"], []).append(l)
        for pid, qty in free.items():
            p = all_parts.get(pid)
            if not p:
                continue
            p["free"] = qty
            p["needed_in"] = sorted(need.get(pid, []),
                                    key=lambda l: (l["project"]["deadline"] is None, str(l["project"]["deadline"] or "")))
            parts.append(p)
        parts.sort(key=lambda p: (not p["needed_in"], p["code"]))
    parts, typ, kind_counts = _kind_filter(parts)
    return render_template("free_stock.html", parts=parts, part_kinds=PART_KINDS, typ=typ, kind_counts=kind_counts,
                           total=sum(p["free"] for p in parts),
                           usable=sum(1 for p in parts if p["needed_in"]))


@bp.route("/api/diely")
@login_required
def parts_api():
    q = request.args.get("q", "").strip()
    rows = [{k: p[k] for k in ("id", "code", "order_code", "name")} for p in search_parts(q, limit=20)]
    return jsonify(rows)


def _part_form_data():
    data = {f: (request.form.get(f, "").strip() or None) for f in PART_FIELDS}
    data["unit"] = data["unit"] or "ks"
    data["min_stock"] = max(to_int(data["min_stock"], 0), 0) or None
    data["ean"] = normalize_ean(data["ean"]) or data["ean"]
    from .norms import order_code_with_norms
    # spojovací materiál: objednávacie číslo s úplným označením „DIN 912 M6x20 / ISO 4762 M6x20“
    data["order_code"] = order_code_with_norms(data["order_code"], data.get("name")) or None
    if data["ean"] and not ean_valid(data["ean"]):
        flash(f"EAN {data['ean']} nemá platnú kontrolnú číslicu – skontrolujte ho (karta sa uložila).", "warn")
    # lokácia
    if request.form.get("location_id") == "new":
        data["location_id"] = _create_location_from_form()
    else:
        data["location_id"] = _valid_location(request.form.get("location_id"))
    # regál
    if request.form.get("rack_id") == "new":
        data["rack_id"] = _create_rack_from_form(data["location_id"])
    else:
        rid = to_int(request.form.get("rack_id"), None)
        data["rack_id"] = rid if rid in racks_map() else None
    rack = racks_map().get(data["rack_id"])
    if rack and rack["location_id"]:
        data["location_id"] = rack["location_id"]
    # polica: výber zo zoznamu alebo ručne zadaná
    data["shelf"] = (request.form.get("shelf") or request.form.get("shelf_text") or "").strip()[:50] or None
    return data


def _create_location_from_form():
    db = get_db()
    name = request.form.get("new_location_name", "").strip()[:100]
    if not name:
        return None
    existing = db.query("SELECT id FROM locations WHERE LOWER(name) = LOWER(?)", (name,), one=True)
    if existing:
        return existing["id"]
    return db.execute("INSERT INTO locations (name) VALUES (?) RETURNING id", (name,))


def _create_rack_from_form(location_id):
    """Nový regál zadaný priamo na skladovej karte (ak už v lokácii existuje, použije sa)."""
    db = get_db()
    code = request.form.get("new_rack_code", "").strip().upper()[:30]
    name = request.form.get("new_rack_name", "").strip() or None
    shelves = max(0, min(to_int(request.form.get("new_rack_shelves"), 0), 50)) or None
    if not code:
        n = 1
        while _rack_exists(f"R{n}", location_id):
            n += 1
        code = f"R{n}"
    loc_sql = "location_id = ?" if location_id else "location_id IS NULL"
    existing = db.query(f"SELECT id FROM racks WHERE UPPER(code) = ? AND {loc_sql}",
                        [code] + ([location_id] if location_id else []), one=True)
    if existing:
        return existing["id"]
    rid = db.execute("INSERT INTO racks (code, name, location_id, shelf_count) VALUES (?, ?, ?, ?) RETURNING id",
                     (code, name, location_id, shelves))
    from flask import g
    g.pop("racks", None)  # nový regál musí byť viditeľný v racks_map()
    return rid


@bp.route("/diely/novy", methods=["GET", "POST"])
@login_required
def part_new():
    db = get_db()
    projects = db.query("SELECT id, name, order_no FROM projects WHERE status = 'aktivny' ORDER BY name")
    if request.method == "POST":
        data = _part_form_data()
        data["code"] = data["code"] or next_part_code()
        if not data["name"]:
            flash("Názov dielu je povinný.", "error")
            return render_template("part_form.html", part=data, projects=projects)
        if db.scalar("SELECT COUNT(*) FROM parts WHERE LOWER(code) = LOWER(?)", (data["code"],)):
            flash(f"Označenie {data['code']} už existuje – musí byť unikátne.", "error")
            return render_template("part_form.html", part=data, projects=projects)
        if not request.form.get("force"):
            dups = find_part_duplicates(data["order_code"], data["ean"], data["name"])
            if dups:     # karta s rovnakým objednávacím číslom / EAN už existuje → spýtame sa
                return render_template("part_form.html", part=data, projects=projects, dups=dups,
                                       preset_project=to_int(request.form.get("project_id"), None),
                                       project_qty=max(to_int(request.form.get("project_qty"), 1), 1),
                                       back=request.form.get("back", ""))
        img = request.files.get("image")
        if img and img.filename:
            try:
                data["image"] = save_image(img)
            except Exception as exc:
                flash(f"Obrázok sa nepodarilo uložiť: {exc}", "error")
        cols = PART_FIELDS + ["location_id", "rack_id"] + (["image"] if data.get("image") else [])
        part_id = db.execute(
            f"INSERT INTO parts ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))}) RETURNING id",
            [data[c] for c in cols])
        pid = to_int(request.form.get("project_id"), None)
        if pid and current_user()["role"] == "admin":
            db.execute("INSERT INTO project_parts (project_id, part_id, qty_required) VALUES (?, ?, ?)",
                       (pid, part_id, max(to_int(request.form.get("project_qty"), 1), 1)))
        db.commit()
        flash(f"Skladová karta {data['code']} bola vytvorená.", "ok")
        if pid:
            return redirect(url_for("main.project_detail", pid=pid))
        if request.form.get("back") == "prijem":
            return redirect(url_for("main.receive", diel=part_id))
        return redirect(url_for("main.part_detail", part_id=part_id))
    code = request.args.get("order_code", "")
    part = {"unit": "ks", "order_code": code}
    if looks_like_ean(code):          # naskenovaný EAN patrí do poľa EAN, nie do objednávacieho čísla
        part.update(order_code="", ean=normalize_ean(code))
    return render_template("part_form.html", part=part, projects=projects,
                           preset_project=to_int(request.args.get("projekt"), None),
                           back=request.args.get("back", ""))


@bp.route("/diely/<int:part_id>")
@login_required
def part_detail(part_id):
    db = get_db()
    part = db.query("SELECT * FROM parts WHERE id = ?", (part_id,), one=True) or abort(404)
    lines = [enrich(l) for l in db.query(
        LINES_SQL + " WHERE pp.part_id = ?", (part_id,))]
    projects = {p["id"]: p for p in db.query("SELECT * FROM projects")}
    for l in lines:
        l["project"] = projects.get(l["project_id"])
    history = db.query("""
        SELECT r.*, pr.name AS project_name, pr.order_no, u.username
        FROM receipts r LEFT JOIN projects pr ON pr.id = r.project_id
        LEFT JOIN users u ON u.id = r.user_id
        WHERE r.part_id = ? ORDER BY r.created_at DESC, r.id DESC""", (part_id,))
    part["free"] = free_stock(part_id)
    part["stock"] = sum(int(h["qty"]) for h in history)
    return render_template("part_detail.html", part=part, lines=lines, history=history)


@bp.route("/diely/duplicity", methods=["GET", "POST"])
@admin_required
def part_duplicates():
    """Karty s rovnakým objednávacím číslom / EAN – zlúčenie do jednej."""
    if request.method == "POST":
        keep = to_int(request.form.get("keep"), None)
        ids = [to_int(x, None) for x in request.form.getlist("ids")]
        ids = [i for i in ids if i and i != keep]
        if not keep or not ids:
            flash("Vyberte, ktorá karta má zostať.", "error")
        else:
            code = get_db().scalar("SELECT code FROM parts WHERE id = ?", (keep,))
            n = merge_parts(keep, ids)
            flash(f"Zlúčené: {n} {'karta' if n == 1 else 'karty' if n < 5 else 'kariet'} → {code}. "
                  "Príjmy aj projekty prešli na túto kartu.", "ok")
        return redirect(url_for("main.part_duplicates"))
    return render_template("part_duplicates.html", groups=duplicate_groups())


@bp.route("/diely/<int:part_id>/upravit", methods=["GET", "POST"])
@login_required
def part_edit(part_id):
    db = get_db()
    part = db.query("SELECT * FROM parts WHERE id = ?", (part_id,), one=True) or abort(404)
    if request.method == "POST":
        data = _part_form_data()
        data["code"] = data["code"] or part["code"]
        if not data["name"]:
            flash("Názov dielu je povinný.", "error")
            return render_template("part_form.html", part={**part, **data}, projects=[])
        if db.scalar("SELECT COUNT(*) FROM parts WHERE LOWER(code) = LOWER(?) AND id <> ?", (data["code"], part_id)):
            flash(f"Označenie {data['code']} už používa iný diel.", "error")
            return render_template("part_form.html", part={**part, **data}, projects=[])
        image = part["image"]
        img = request.files.get("image")
        if request.form.get("remove_image"):
            delete_image(image)
            image = None
        if img and img.filename:
            try:
                new = save_image(img)
                delete_image(image)
                image = new
            except Exception as exc:
                flash(f"Obrázok sa nepodarilo uložiť: {exc}", "error")
        data["image"] = image
        cols = PART_FIELDS + ["location_id", "rack_id", "image"]
        db.execute(f"UPDATE parts SET {', '.join(c + ' = ?' for c in cols)} WHERE id = ?",
                   [data[c] for c in cols] + [part_id])
        db.commit()
        flash("Skladová karta bola uložená.", "ok")
        dups = find_part_duplicates(data["order_code"], data["ean"], data["name"], exclude_id=part_id)
        if dups:
            flash("Pozor – rovnaké objednávacie číslo alebo EAN má aj karta "
                  + ", ".join(f"{d['code']} ({d['name']})" for d in dups[:5]) + ". Ak ide o ten istý diel, karty zlúčte.", "warn")
        return redirect(url_for("main.part_detail", part_id=part_id))
    return render_template("part_form.html", part=part, projects=[])


@bp.route("/diely/<int:part_id>/zmazat", methods=["POST"])
@admin_required
def part_delete(part_id):
    db = get_db()
    part = db.query("SELECT * FROM parts WHERE id = ?", (part_id,), one=True) or abort(404)
    if db.scalar("SELECT COUNT(*) FROM receipts WHERE part_id = ?", (part_id,)):
        flash("Diel má záznamy o príjme – nedá sa zmazať. Najprv stornujte príjmy.", "error")
        return redirect(url_for("main.part_detail", part_id=part_id))
    db.execute("DELETE FROM project_parts WHERE part_id = ?", (part_id,))
    db.execute("DELETE FROM parts WHERE id = ?", (part_id,))
    db.commit()
    delete_image(part["image"])
    flash(f"Skladová karta {part['code']} bola zmazaná.", "ok")
    return redirect(url_for("main.parts"))


def _store_image(table, row_id):
    """Uloží obrázok nahratý ťahaním (drag & drop) alebo vložením zo schránky. Vracia JSON."""
    db = get_db()
    row = db.query(f"SELECT id, image FROM {table} WHERE id = ?", (row_id,), one=True)
    if not row:
        return jsonify(error="Záznam neexistuje."), 404
    f = request.files.get("image")
    if not f or not f.filename:
        return jsonify(error="Chýba súbor s obrázkom."), 400
    try:
        name = save_image(f)
    except Exception as exc:
        return jsonify(error=f"Obrázok sa nepodarilo uložiť: {exc}"), 400
    db.execute(f"UPDATE {table} SET image = ? WHERE id = ?", (name, row_id))
    db.commit()
    delete_image(row["image"])
    return jsonify(thumb=url_for("main.media", name="t_" + name), full=url_for("main.media", name=name))


@bp.route("/projekty/<int:pid>/obrazok", methods=["POST"])
@admin_required
def project_image(pid):
    return _store_image("projects", pid)


@bp.route("/diely/<int:part_id>/obrazok", methods=["POST"])
@login_required
def part_image(part_id):
    return _store_image("parts", part_id)


# =============================================================================
# Vylepšenia (návrhy na vylepšenie, chyby, otázky)
# =============================================================================

FEEDBACK_KINDS = {"navrh": "Návrh na vylepšenie", "chyba": "Chyba", "otazka": "Otázka"}
FEEDBACK_STATUS = {"nova": "Nová", "riesi_sa": "Rieši sa", "hotovo": "Hotovo", "zamietnute": "Zamietnuté"}


@bp.route("/pripomienky", methods=["GET", "POST"])
@login_required
def feedback():
    db = get_db()
    if request.method == "POST":
        text = request.form.get("text", "").strip()
        kind = request.form.get("kind") if request.form.get("kind") in FEEDBACK_KINDS else "navrh"
        if not text:
            flash("Napíšte, čo by ste chceli zlepšiť alebo čo nefunguje.", "error")
            return redirect(url_for("main.feedback"))
        image = None
        img = request.files.get("image")
        if img and img.filename:
            try:
                image = save_image(img)
            except Exception as exc:
                flash(f"Obrázok sa nepodarilo uložiť: {exc}", "error")
        page = request.form.get("page", "").strip()[:255] or None
        db.execute("INSERT INTO feedback (user_id, kind, text, page, image) VALUES (?, ?, ?, ?, ?)",
                   (current_user()["id"], kind, text, page, image))
        db.commit()
        flash("Ďakujeme, návrh bol odoslaný.", "ok")
        return redirect(url_for("main.feedback"))
    status = request.args.get("stav", "otvorene")
    rows = db.query("""SELECT f.*, u.username, u.full_name FROM feedback f
                       LEFT JOIN users u ON u.id = f.user_id ORDER BY f.created_at DESC, f.id DESC""")
    counts = {k: sum(1 for r in rows if r["status"] == k) for k in FEEDBACK_STATUS}
    if status == "otvorene":
        rows = [r for r in rows if r["status"] in ("nova", "riesi_sa")]
    elif status in FEEDBACK_STATUS:
        rows = [r for r in rows if r["status"] == status]
    ref = request.args.get("z", "")
    return render_template("feedback.html", items=rows, kinds=FEEDBACK_KINDS, statuses=FEEDBACK_STATUS,
                           status=status, counts=counts, page=ref if ref.startswith("/") else "")


def _feedback_reply_image(item, file, remove=False):
    """Obrázok k odpovedi: nový nahradí starý, „remove“ ho zmaže. Vracia názov súboru (alebo None)."""
    current = item.get("reply_image")
    if file and file.filename:
        try:
            name = save_image(file)
        except Exception as exc:
            flash(f"Obrázok sa nepodarilo uložiť: {exc}", "error")
            return current
        delete_image(current)
        return name
    if remove:
        delete_image(current)
        return None
    return current


@bp.route("/pripomienky/<int:fid>", methods=["POST"])
@login_required
def feedback_update(fid):
    db = get_db()
    item = db.query("SELECT * FROM feedback WHERE id = ?", (fid,), one=True) or abort(404)
    me = current_user()
    if request.form.get("action") == "delete":
        if me["role"] != "admin" and item["user_id"] != me["id"]:
            abort(403)
        db.execute("DELETE FROM feedback WHERE id = ?", (fid,))
        db.commit()
        delete_image(item["image"])
        delete_image(item.get("reply_image"))
        flash("Návrh bol zmazaný.", "ok")
        return redirect(url_for("main.feedback"))
    if me["role"] != "admin":
        abort(403)
    status = request.form.get("status")
    status = status if status in FEEDBACK_STATUS else item["status"]
    reply_image = _feedback_reply_image(item, request.files.get("reply_image"), request.form.get("remove_reply_image"))
    db.execute("UPDATE feedback SET status = ?, reply = ?, reply_image = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
               (status, request.form.get("reply", "").strip() or None, reply_image, fid))
    db.commit()
    flash("Uložené.", "ok")
    return redirect(request.form.get("back") or url_for("main.feedback"))


# =============================================================================
# Nastavenia (SMTP, oznámenia)
# =============================================================================

def _notify_project(pid):
    from .mailer import notify_new_project

    try:
        me = current_user()
        notify_new_project(pid, author=(me.get("full_name") or me.get("username")) if me else None,
                           base_url=request.url_root)
    except Exception as exc:  # oznámenie nesmie zablokovať vytvorenie projektu
        current_app.logger.warning("Oznámenie o projekte sa nepodarilo odoslať: %s", exc)


@bp.route("/nastavenia", methods=["GET", "POST"])
@admin_required
def settings():
    from .mailer import DEFAULTS, get_settings, project_recipients, save_settings

    if request.method == "POST":
        cfg = get_settings()
        values = {}
        for key in ("smtp_host", "smtp_port", "smtp_security", "smtp_user", "smtp_from", "smtp_from_name",
                    "app_url", "notify_project_extra"):
            values[key] = request.form.get(key, "").strip()
        if values["smtp_security"] not in ("none", "starttls", "ssl"):
            values["smtp_security"] = "starttls"
        if values["smtp_port"] and not values["smtp_port"].isdigit():
            flash("Port musí byť číslo (napr. 587).", "error")
            return redirect(url_for("main.settings"))
        pw = request.form.get("smtp_password", "")
        if request.form.get("smtp_password_clear"):
            values["smtp_password"] = ""
        elif pw:
            values["smtp_password"] = pw            # prázdne pole = heslo sa nemení
        values["notify_project_enabled"] = "1" if request.form.get("notify_project_enabled") else "0"
        values["notify_project_all_users"] = "1" if request.form.get("notify_project_all_users") else "0"
        save_settings(values)
        flash("Nastavenia boli uložené.", "ok")
        return redirect(url_for("main.settings"))
    cfg = get_settings()
    users = get_db().query("SELECT username, full_name, email FROM users WHERE active = 1 ORDER BY username")
    linked = get_db().scalar("SELECT COUNT(*) FROM projects WHERE external_ref IS NOT NULL") or 0
    return render_template("settings.html", cfg=cfg, recipients=project_recipients(cfg), users=users,
                           default_url=request.url_root.rstrip("/"), linked=linked, server=_server_info(),
                           norm_todo=_norm_candidates())


@bp.route("/nastavenia/novinky", methods=["POST"])
@admin_required
def settings_news():
    """Oznam „Čo je nové“ – každý používateľ ho uvidí raz (pri najbližšom otvorení aplikácie)."""
    from .mailer import get_settings, save_settings

    cfg = get_settings()
    text = request.form.get("news_text", "").replace("\r\n", "\n").strip()
    values = {"news_text": text}
    image_changed = False
    img = request.files.get("news_image")
    if img and img.filename:
        try:
            values["news_image"] = save_image(img)
            delete_image(cfg.get("news_image"))
            image_changed = True
        except Exception as exc:
            flash(f"Obrázok sa nepodarilo uložiť: {exc}", "error")
    elif request.form.get("remove_news_image") or not text:
        if cfg.get("news_image"):
            delete_image(cfg.get("news_image"))
        values["news_image"] = ""
    if text and (text != cfg.get("news_text", "").strip() or image_changed or request.form.get("again")):
        values["news_version"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    save_settings(values)
    if not text:
        flash("Oznam bol vypnutý.", "ok")
    elif "news_version" in values:
        flash("Oznam uložený – každý ho uvidí pri najbližšom otvorení aplikácie.", "ok")
    else:
        flash("Oznam sa nezmenil – kto ho už videl, neuvidí ho znova (zaškrtnite „zobraziť znova všetkým“).", "warn")
    return redirect(url_for("main.settings") + "#novinky")


@bp.route("/novinky/videne", methods=["POST"])
@login_required
def news_seen():
    from .mailer import get_settings

    db = get_db()
    db.execute("UPDATE users SET news_seen = ? WHERE id = ?", (get_settings().get("news_version", ""), current_user()["id"]))
    db.commit()
    return ("", 204) if request.headers.get("X-Requested-With") else _back(url_for("main.dashboard"))


def _server_info():
    """Úložisko servera pre Nastavenia: disk + koľko zaberajú dáta skladu."""
    from .db import DATABASE_URL, is_pg
    from .disk import folder_size, usage

    disk = usage(current_app.config["UPLOAD_FOLDER"], max_age=0)
    db_size = None
    try:
        if is_pg():
            db_size = get_db().scalar("SELECT pg_database_size(current_database())")
        else:
            db_size = os.path.getsize(DATABASE_URL.split("///", 1)[1])
    except Exception:
        pass
    return {"disk": disk, "uploads": folder_size(current_app.config["UPLOAD_FOLDER"]), "db": db_size}


def _norm_candidates():
    """Karty, ktorým sa dá doplniť / zjednotiť objednávacie číslo na „DIN … / ISO …“."""
    from .norms import order_code_with_norms
    out = []
    for p in get_db().query("SELECT id, name, order_code FROM parts"):
        new = order_code_with_norms(p["order_code"], p["name"])
        if new and new != (p["order_code"] or ""):
            out.append((p["id"], p["order_code"] or p["name"], new))
    return out


@bp.route("/nastavenia/normy", methods=["POST"])
@admin_required
def settings_norms():
    """Doplní úplné označenie DIN / ISO do objednávacích čísel existujúcich skladových kariet."""
    db = get_db()
    items = _norm_candidates()
    for pid, _old, new in items:
        db.execute("UPDATE parts SET order_code = ? WHERE id = ?", (new, pid))
    db.commit()
    flash(f"Objednávacie čísla doplnené o označenie DIN / ISO (upravených kariet: {len(items)})." if items
          else "Všetky karty so spojovacím materiálom už majú v objednávacom čísle DIN aj ISO.", "ok")
    return redirect(url_for("main.settings") + "#normy")


@bp.route("/nastavenia/api-kluc", methods=["POST"])
@admin_required
def settings_api_key():
    import secrets

    from .mailer import save_settings

    if request.form.get("action") == "off":
        save_settings({"api_key": ""})
        flash("Prepojenie bolo vypnuté – API kľúč je zmazaný.", "ok")
    else:
        save_settings({"api_key": "sk_" + secrets.token_urlsafe(24)})
        flash("Nový API kľúč bol vygenerovaný. Skopírujte ho do Nastavení v Projekt manažéri.", "ok")
    return redirect(url_for("main.settings") + "#prepojenie")


@bp.route("/nastavenia/test", methods=["POST"])
@admin_required
def settings_test():
    from .mailer import get_settings, send_mail, _store_status

    cfg = get_settings()
    to = request.form.get("to", "").strip() or (current_user().get("email") or "")
    if "@" not in to:
        flash("Zadajte e-mailovú adresu, na ktorú sa má poslať testovací e-mail.", "error")
        return redirect(url_for("main.settings"))
    try:
        send_mail(cfg, [to], "Test – Sklad dielov",
                  "Toto je testovací e-mail z aplikácie Sklad dielov. Ak ste ho dostali, SMTP je nastavené správne.",
                  "<p>Toto je testovací e-mail z aplikácie <b>Sklad dielov</b>.</p>"
                  "<p>Ak ste ho dostali, SMTP je nastavené správne. ✔</p>")
        _store_status(f"OK: testovací e-mail → {to}")
        flash(f"Testovací e-mail bol odoslaný na {to}. Skontrolujte schránku (aj priečinok Spam).", "ok")
    except Exception as exc:
        _store_status(f"CHYBA testu: {exc}")
        flash(f"E-mail sa nepodarilo odoslať: {exc}", "error")
    return redirect(url_for("main.settings"))


@bp.route("/media/<path:name>")
@login_required
def media(name):
    return send_from_directory(current_app.config["UPLOAD_FOLDER"], name, max_age=86400)


@bp.app_errorhandler(403)
def forbidden(_e):
    return render_template("error.html", code=403, msg="Na túto akciu nemáte oprávnenie."), 403


@bp.app_errorhandler(404)
def not_found(_e):
    return render_template("error.html", code=404, msg="Stránka neexistuje."), 404


@bp.app_errorhandler(400)
def bad_request(e):
    return render_template("error.html", code=400, msg=getattr(e, "description", "Chybná požiadavka.")), 400
