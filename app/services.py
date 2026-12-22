"""Výpočty stavu naskladnenia, práca s obrázkami a import kusovníka."""
import csv
import io
import os
import re
import uuid

from flask import current_app

from .db import get_db

LINES_SQL = """
SELECT pp.id AS pp_id, pp.project_id, pp.qty_required, pp.note AS pp_note, pp.integrated, pp.integrated_qty,
       pp.qty_ordered, pp.ordered_at, pp.skip_order, pp.source,
       pa.id AS part_id, pa.code, pa.order_code, pa.ean, pa.name, pa.image, pa.unit, pa.note AS part_note,
       pa.manufacturer, pa.supplier, pa.location, pa.location_id, pa.rack_id, pa.shelf,
       COALESCE(r.qty, 0) AS received
FROM project_parts pp
JOIN parts pa ON pa.id = pp.part_id
LEFT JOIN (
    SELECT project_id, part_id, SUM(qty) AS qty
    FROM receipts WHERE project_id IS NOT NULL
    GROUP BY project_id, part_id
) r ON r.project_id = pp.project_id AND r.part_id = pp.part_id
"""


# typ dielu podľa objednávacieho čísla (filtre v Dieloch projektu a Na objednanie)
PART_KINDS = [("plech", "Plech"), ("tlac", "Tlač"), ("cnc", "CNC"), ("spojovak", "Spojovák"), ("ostatne", "Ostatné")]
_FASTENER = re.compile(r"(?<![A-Z])(DIN|ISO)(?![A-Z])")


def part_kind(order_code, code=None):
    s = f"{order_code or ''} {code or ''}".upper()
    if "UAG_P" in s:
        return "plech"
    if "UAG_T" in s:
        return "tlac"
    if "UAG_C" in s:
        return "cnc"
    if _FASTENER.search(s):
        return "spojovak"
    return "ostatne"


def enrich(line):
    req = int(line["qty_required"] or 0)
    rec = int(line["received"] or 0)
    line["received"] = rec
    line["kind"] = part_kind(line.get("order_code"), line.get("code"))
    # kusy už zaintegrované na stroji sa nenaskladňujú – zmenšujú potrebu zo skladu
    integ = int(line.get("integrated_qty") or 0) or (req if line.get("integrated") else 0)
    integ = min(max(integ, 0), req)
    line["integrated_qty"] = integ
    need = req - integ
    line["covered"] = integ + min(rec, need)
    line["missing"] = max(need - rec, 0)
    line["surplus"] = max(rec - need, 0)
    if req and integ >= req:
        # celý diel je už na stroji – berie sa ako kompletný a pri príjme sa neponúka
        line["state"] = "integrated"
    elif req and line["missing"] == 0:
        line["state"] = "ok"
    elif rec > 0 or integ > 0:
        line["state"] = "partial"
    else:
        line["state"] = "missing"
    # objednávky: qty_ordered = objednané a ešte nedodané kusy (príjem do projektu ich odpočíta)
    ordered = int(line.get("qty_ordered") or 0)
    line["qty_ordered"] = ordered
    line["ordered"] = min(ordered, line["missing"])
    line["to_order"] = max(line["missing"] - ordered, 0)
    # vyradené z objednávania (napr. dodá zákazník) – diel chýba, ale neobjednáva sa
    line["skip_order"] = int(line.get("skip_order") or 0)
    line["skipped_qty"] = line["to_order"] if line["skip_order"] else 0
    if line["skip_order"]:
        line["to_order"] = 0
    return line


def consume_ordered(db, project_id, part_id, qty):
    """Dodané kusy znížia počet objednaných (nedodaných) kusov v projekte."""
    if project_id and qty > 0:
        db.execute("""UPDATE project_parts SET qty_ordered = CASE WHEN qty_ordered > ? THEN qty_ordered - ? ELSE 0 END
                      WHERE project_id = ? AND part_id = ? AND qty_ordered > 0""", (qty, qty, project_id, part_id))


def project_lines(project_id):
    rows = get_db().query(LINES_SQL + " WHERE pp.project_id = ? ORDER BY pa.code", (project_id,))
    return [enrich(r) for r in rows]


def summarize(lines):
    req = sum(l["qty_required"] for l in lines)
    cov = sum(l["covered"] for l in lines)
    return {
        "n_items": len(lines),
        "items_ok": sum(1 for l in lines if l["state"] == "ok"),
        "items_integrated": sum(1 for l in lines if l["state"] == "integrated"),
        "items_partial": sum(1 for l in lines if l["state"] == "partial"),
        "items_missing": sum(1 for l in lines if l["state"] == "missing"),
        "required": req,
        "covered": cov,
        "missing": req - cov,
        "pct": round(100 * cov / req) if req else 0,
        "ordered": sum(l.get("ordered", 0) for l in lines),
        "to_order": sum(l.get("to_order", 0) for l in lines),
        "items_to_order": sum(1 for l in lines if l.get("to_order")),
    }


def to_order_list():
    """Diely, ktoré treba objednať v aktívnych projektoch – zlúčené podľa dielu."""
    db = get_db()
    projects = {p["id"]: p for p in db.query("SELECT * FROM projects WHERE status = 'aktivny'")}
    free = free_stock_map()
    parts = {}
    for l in (enrich(r) for r in db.query(LINES_SQL)):
        if l["project_id"] not in projects or not (l["to_order"] or l["ordered"]):
            continue
        p = parts.setdefault(l["part_id"], {k: l[k] for k in (
            "part_id", "code", "order_code", "ean", "name", "image", "unit", "manufacturer", "supplier")})
        p.setdefault("lines", []).append(dict(l, project=projects[l["project_id"]]))
    # minimálna zásoba: voľný sklad + už objednané do zásoby pod minimom → doplniť
    stock_rows = {r["id"]: r for r in db.query(
        "SELECT * FROM parts WHERE (COALESCE(min_stock, 0) > 0 AND COALESCE(skip_restock, 0) = 0)"
        " OR COALESCE(qty_ordered_free, 0) > 0")}
    for r in stock_rows.values():
        if r["id"] not in parts:
            parts[r["id"]] = {"part_id": r["id"], "code": r["code"], "order_code": r["order_code"], "ean": r["ean"],
                              "name": r["name"], "image": r["image"], "unit": r["unit"],
                              "manufacturer": r["manufacturer"], "supplier": r["supplier"], "lines": []}
    inquiries = {r["id"]: r for r in db.query(
        "SELECT id, inquiry_at, inquiry_qty FROM parts WHERE inquiry_at IS NOT NULL")}
    out = []
    for p in parts.values():
        st = stock_rows.get(p["part_id"]) or {}
        p.setdefault("lines", [])
        p["free"] = free.get(p["part_id"], 0)
        p["min_stock"] = 0 if st.get("skip_restock") else int(st.get("min_stock") or 0)
        p["kind"] = part_kind(p.get("order_code"), p.get("code"))
        p["eplan"] = any(l.get("source") == "eplan" for l in p["lines"])
        p["ordered_free"] = int(st.get("qty_ordered_free") or 0)
        inq = inquiries.get(p["part_id"])
        p["inquiry_at"], p["inquiry_qty"] = (inq["inquiry_at"], inq["inquiry_qty"]) if inq else (None, None)
        p["restock"] = max(p["min_stock"] - p["free"] - p["ordered_free"], 0) if p["min_stock"] else 0
        p["to_order_projects"] = sum(l["to_order"] for l in p["lines"])
        p["to_order"] = p["to_order_projects"] + p["restock"]
        p["ordered"] = sum(l["ordered"] for l in p["lines"])
        if not (p["to_order"] or p["ordered"] or p["ordered_free"]):
            continue
        p["lines"].sort(key=lambda l: (l["project"]["deadline"] is None, str(l["project"]["deadline"] or "")))
        out.append(p)
    out.sort(key=lambda p: ((p["supplier"] or "").strip().lower() or "\uffff", p["code"]))
    return out


def skipped_order_list():
    """Čo je vyradené z „Na objednanie“: riadky aktívnych projektov a vypnuté doplnenie zásoby."""
    db = get_db()
    projects = {p["id"]: p for p in db.query("SELECT * FROM projects WHERE status = 'aktivny'")}
    lines = []
    for l in (enrich(r) for r in db.query(LINES_SQL + " WHERE pp.skip_order = 1")):
        if l["project_id"] in projects and l["skipped_qty"]:
            lines.append(dict(l, project=projects[l["project_id"]]))
    lines.sort(key=lambda l: (l["project"]["order_no"] or "", l["code"]))
    free = free_stock_map()
    stock = [dict(r, free=free.get(r["id"], 0), kind=part_kind(r["order_code"], r["code"])) for r in db.query(
        "SELECT * FROM parts WHERE COALESCE(skip_restock, 0) = 1 AND COALESCE(min_stock, 0) > 0 ORDER BY code")]
    return lines, stock


def projects_with_stats(status=None):
    db = get_db()
    if status:
        projects = db.query("SELECT * FROM projects WHERE status = ? ORDER BY deadline IS NULL, deadline, id", (status,))
    else:
        projects = db.query("SELECT * FROM projects ORDER BY status, deadline IS NULL, deadline, id")
    all_lines = [enrich(r) for r in db.query(LINES_SQL)]
    by_project = {}
    for l in all_lines:
        by_project.setdefault(l["project_id"], []).append(l)
    for p in projects:
        p["stats"] = summarize(by_project.get(p["id"], []))
    return projects


def free_stock(part_id):
    return int(get_db().scalar(
        "SELECT COALESCE(SUM(qty), 0) FROM receipts WHERE part_id = ? AND project_id IS NULL", (part_id,)) or 0)


def free_stock_map():
    rows = get_db().query(
        "SELECT part_id, SUM(qty) AS qty FROM receipts WHERE project_id IS NULL GROUP BY part_id")
    return {r["part_id"]: int(r["qty"]) for r in rows if int(r["qty"] or 0) > 0}


def demand_for_part(part_id):
    """Riadky projektov, do ktorých je diel naplánovaný, zoradené podľa termínu."""
    db = get_db()
    rows = db.query(
        LINES_SQL + """ JOIN projects pr ON pr.id = pp.project_id
        WHERE pp.part_id = ? AND pr.status = 'aktivny'""", (part_id,))
    projects = {p["id"]: p for p in db.query("SELECT * FROM projects")}
    out = []
    for r in rows:
        r = enrich(r)
        if r["state"] == "integrated":
            continue
        r["project"] = projects[r["project_id"]]
        out.append(r)
    out.sort(key=lambda r: (r["project"]["deadline"] is None, str(r["project"]["deadline"] or ""), r["project_id"]))
    return out


# --- Obrázky -------------------------------------------------------------------

ALLOWED_IMG = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"}


def save_image(file_storage):
    """Uloží obrázok zmenšený (max 900 px) + miniatúru 128 px. Vracia názov súboru."""
    from PIL import Image, ImageOps

    ext = os.path.splitext(file_storage.filename or "")[1].lower()
    if ext not in ALLOWED_IMG:
        raise ValueError("Nepodporovaný formát obrázka.")
    img = Image.open(file_storage.stream)
    img = ImageOps.exif_transpose(img)
    if img.mode in ("RGBA", "LA", "P"):
        img = img.convert("RGBA")
        bg = Image.new("RGB", img.size, (255, 255, 255))
        bg.paste(img, mask=img.split()[-1])
        img = bg
    else:
        img = img.convert("RGB")
    name = uuid.uuid4().hex + ".jpg"
    folder = current_app.config["UPLOAD_FOLDER"]
    big = img.copy()
    big.thumbnail((900, 900))
    big.save(os.path.join(folder, name), "JPEG", quality=85)
    thumb = img.copy()
    thumb.thumbnail((128, 128))
    thumb.save(os.path.join(folder, "t_" + name), "JPEG", quality=80)
    return name


def delete_image(name):
    if not name:
        return
    folder = current_app.config["UPLOAD_FOLDER"]
    for n in (name, "t_" + name):
        try:
            os.remove(os.path.join(folder, n))
        except OSError:
            pass


# --- Kódy dielov ---------------------------------------------------------------

def next_part_code():
    db = get_db()
    n = int(db.scalar("SELECT COALESCE(MAX(id), 0) FROM parts") or 0) + 1
    while True:
        code = f"D-{n:05d}"
        if not db.scalar("SELECT COUNT(*) FROM parts WHERE code = ?", (code,)):
            return code
        n += 1


# --- Import kusovníka (CSV / XLSX) ---------------------------------------------

HEADER_MAP = {
    "code": ["oznacenie", "označenie", "kod", "kód", "code", "id", "interne cislo", "interné číslo"],
    "order_code": ["objednavacie cislo", "objednávacie číslo", "obj. cislo", "obj. číslo", "obj cislo",
                   "order code", "order number", "part number", "partnumber", "pn", "objednavacie_cislo",
                   "číslo dielu", "cislo dielu", "artikel", "article"],
    "ean": ["ean", "ean kod", "ean kód", "ean code", "ean13", "ean 13", "gtin", "barcode", "ciarovy kod",
            "čiarový kód"],
    "name": ["nazov", "názov", "name", "nazov dielu", "názov dielu"],
    "description": ["popis", "description", "beschreibung"],
    "manufacturer": ["vyrobca", "výrobca", "manufacturer", "vendor", "hersteller"],
    "supplier": ["dodavatel", "dodávateľ", "supplier", "lieferant"],
    "qty": ["mnozstvo", "množstvo", "pocet", "počet", "ks", "qty", "quantity", "pocet ks", "počet ks", "menge",
            "item qty", "total qty"],
    "material": ["material", "materiál"],
    "mass": ["mass", "hmotnost", "hmotnosť", "weight", "gewicht"],
    "filename": ["filename", "file name", "subor", "súbor"],
    "thumbnail": ["thumbnail", "nahlad", "náhľad", "obrazok", "obrázok", "image"],
}


def _norm(h):
    return " ".join(str(h or "").strip().lower().replace("_", " ").split())


def _cell(v):
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    return str(v).strip()


def _find_header(rows):
    """Nájde riadok s hlavičkou (nemusí byť prvý – napr. export z Inventora má nad ňou údaje o zostave)."""
    best, best_idx = None, {}
    for ri, r in enumerate(rows[:40]):
        header = [_norm(h) for h in r]
        idx = {}
        for key, names in HEADER_MAP.items():
            for i, h in enumerate(header):
                if h in names:
                    idx[key] = i
                    break
        if ("order_code" in idx or "code" in idx) and len(idx) > len(best_idx):
            best, best_idx = ri, idx
    return best, best_idx


def _bom_meta(rows, header_row):
    """Údaje o zostave nad hlavičkou (Inventor: 'Part list of Assemblie …', Device name, Serial number…)."""
    meta = {}
    above = rows[:header_row]
    for ri, r in enumerate(above):
        cells = [_cell(c) for c in r]
        for c in cells:
            low = c.lower()
            for prefix in ("part list of assemblie", "part list of assembly", "kusovník zostavy", "kusovnik zostavy"):
                if low.startswith(prefix):
                    meta["assembly"] = c[len(prefix):].strip(" :")
        # štítok v jednom riadku, hodnota pod ním (rovnaký stĺpec)
        if ri + 1 < len(above):
            below = [_cell(c) for c in above[ri + 1]]
            for ci, c in enumerate(cells):
                key = {"device name": "device", "názov zariadenia": "device", "nazov zariadenia": "device",
                       "type": "type", "typ": "type", "serial number": "serial", "výrobné číslo": "serial",
                       "zakazka": "serial", "zákazka": "serial", "manufacturing year": "year",
                       "rok výroby": "year"}.get(c.lower())
                if key and ci < len(below) and below[ci]:
                    meta.setdefault(key, below[ci])
            # štítok a hodnota v jednom riadku vedľa seba
            for ci, c in enumerate(cells[:-1]):
                if c.lower() in ("author", "autor", "date", "dátum") and cells[ci + 1:]:
                    nxt = next((x for x in cells[ci + 1:] if x), "")
                    if nxt and c.lower() in ("author", "autor"):
                        meta.setdefault("author", nxt)
    return meta


def read_bom(file_storage):
    """Načíta kusovník (XLSX/CSV). Vracia {"items": [...], "meta": {...}}.

    Zvláda aj export z Autodesk Inventora: hlavička nemusí byť v prvom riadku,
    údaje o zostave nad ňou sa načítajú do meta a náhľady dielov (stĺpec Thumbnail) sa priradia k riadkom.
    """
    filename = (file_storage.filename or "").lower()
    images = {}
    if filename.endswith((".xlsx", ".xlsm")):
        from openpyxl import load_workbook

        wb = load_workbook(file_storage.stream, data_only=True)
        ws = wb.active
        rows = [list(r) for r in ws.iter_rows(values_only=True)]
        for im in getattr(ws, "_images", []):
            try:
                fr = im.anchor._from
                images[(fr.row, fr.col)] = im._data()
            except Exception:
                pass
    else:
        raw = file_storage.stream.read()
        for enc in ("utf-8-sig", "cp1250", "latin-1"):
            try:
                text = raw.decode(enc)
                break
            except UnicodeDecodeError:
                continue
        dialect = csv.Sniffer().sniff(text[:2048], delimiters=";,\t") if text.strip() else csv.excel
        rows = list(csv.reader(io.StringIO(text), dialect))
    if not any(any(c not in (None, "") for c in r) for r in rows):
        return {"items": [], "meta": {}}
    hrow, idx = _find_header(rows)
    if hrow is None:
        raise ValueError("Nenašiel sa stĺpec 'Objednávacie číslo' / 'Part Number' ani 'Označenie'.")
    meta = _bom_meta(rows, hrow)

    items, by_key = [], {}
    for ri in range(hrow + 1, len(rows)):
        r = rows[ri]
        if not any(c not in (None, "") for c in r):
            continue

        def val(k):
            i = idx.get(k)
            return _cell(r[i]) if i is not None and i < len(r) else ""

        code, order_code = val("code"), val("order_code")
        if not code and not order_code:
            continue
        q = val("qty")
        try:
            qty = int(round(float(q.replace(",", ".")))) if q else 1
        except ValueError:
            qty = 1
        desc, name = val("description"), val("name")
        pn = order_code or code
        if not name:
            name = desc or pn          # názov = Description z kusovníka (Part Number je v objednávacom čísle)
        params = []
        material = val("material")
        if material and material.lower() != "generic":
            params.append("Materiál: " + material)
        if val("mass"):
            params.append("Hmotnosť: " + val("mass"))
        if val("filename"):
            params.append("CAD súbor: " + val("filename"))
        up = pn.upper()
        category = ""
        if up.startswith(("DIN ", "DIN-", "ISO ", "ISO-", "EN ", "ČSN ", "CSN ")):
            category = "Spojovací materiál"
        elif "_P_" in up:
            category = "Výrobný diel"
        image = None
        if "thumbnail" in idx:
            image = images.get((ri, idx["thumbnail"]))
        key = (code or "").lower(), (order_code or "").lower()
        if key in by_key:                      # rovnaký diel viackrát v kusovníku → sčítame
            by_key[key]["qty"] += max(qty, 0)
            continue
        item = {"code": code, "order_code": order_code, "ean": normalize_ean(val("ean")), "name": name[:255],
                "manufacturer": val("manufacturer"), "supplier": val("supplier"),
                "params": "\n".join(params), "category": category, "image": image, "qty": max(qty, 0)}
        by_key[key] = item
        items.append(item)
    return {"items": items, "meta": meta}


class _BytesUpload:
    """Obal, aby sa obrázok z kusovníka dal uložiť funkciou save_image."""
    def __init__(self, data):
        self.filename = "nahlad.png"
        self.stream = io.BytesIO(data)


# --- Hľadanie existujúcej karty (aby sa karty neduplikovali) -----------------------

def oc_key(value):
    """Porovnávací tvar objednávacieho čísla: bez medzier, pomlčiek, bodiek… a veľkými písmenami
    („6ES7 214-1AG40-0XB0“ = „6es72141ag400xb0“)."""
    import re
    return re.sub(r"[\s\-_.,/]+", "", (value or "")).upper()


def _oc_keys(value):
    """Kľúče pre jedno objednávacie číslo: celé + jednotlivé časti oddelené „ / “ (napr. DIN aj ISO tvar)."""
    import re
    value = value or ""
    keys = {oc_key(value)} if oc_key(value) else set()
    if " / " in value:
        for seg in value.split(" / "):
            k = oc_key(seg)
            if len(k) >= 4 and re.search(r"\d", k):    # „SCHNORR“ a pod. samostatne nehľadáme
                keys.add(k)
    return keys


def _oc_index():
    from flask import g
    if getattr(g, "_oc_index", None) is None:
        idx = {}
        for p in get_db().query("SELECT id, code, order_code, ean, name, manufacturer, supplier FROM parts "
                                "WHERE order_code IS NOT NULL AND order_code <> ''"):
            for k in _oc_keys(p["order_code"]):
                idx.setdefault(k, []).append(p)
        g._oc_index = idx
    return g._oc_index


def _oc_index_reset():
    from flask import g
    g._oc_index = None


def find_part_duplicates(order_code=None, ean=None, name="", exclude_id=None):
    """Existujúce karty s rovnakým objednávacím číslom (aj inak zapísaným) alebo EAN."""
    from .norms import order_code_with_norms
    found = {}
    if order_code:
        idx = _oc_index()
        for oc in {order_code, order_code_with_norms(order_code, name) or order_code}:
            for k in _oc_keys(oc):
                for p in idx.get(k, []):
                    found[p["id"]] = p
    if ean:
        for p in get_db().query("SELECT id, code, order_code, ean, name, manufacturer, supplier FROM parts WHERE ean = ?",
                                (ean,)):
            found[p["id"]] = p
    found.pop(exclude_id, None)
    return sorted(found.values(), key=lambda p: p["id"])


def duplicate_groups():
    """Skupiny kariet, ktoré majú rovnaké objednávacie číslo (porovnané bez medzier/pomlčiek) alebo EAN."""
    db = get_db()
    parts = db.query("SELECT id, code, order_code, ean, name, manufacturer, supplier, image FROM parts ORDER BY id")
    parent = {p["id"]: p["id"] for p in parts}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    by_key = {}
    for p in parts:
        keys = {("oc", k) for k in _oc_keys(p["order_code"])}
        if p["ean"]:
            keys.add(("ean", p["ean"]))
        for k in keys:
            by_key.setdefault(k, []).append(p["id"])
    for ids in by_key.values():
        for i in ids[1:]:
            parent[find(i)] = find(ids[0])
    groups = {}
    for p in parts:
        groups.setdefault(find(p["id"]), []).append(p)
    out = [g for g in groups.values() if len(g) > 1]
    stock = {r["part_id"]: int(r["qty"] or 0) for r in db.query("SELECT part_id, SUM(qty) AS qty FROM receipts GROUP BY part_id")}
    used = {r["part_id"]: int(r["n"]) for r in db.query("SELECT part_id, COUNT(*) AS n FROM project_parts GROUP BY part_id")}
    for g in out:
        for p in g:
            p["stock"], p["projects"] = stock.get(p["id"], 0), used.get(p["id"], 0)
    return out


def merge_parts(keep_id, other_ids):
    """Zlúči karty do jednej: príjmy a projekty prejdú na ponechanú kartu, prázdne údaje sa doplnia."""
    db = get_db()
    keep = db.query("SELECT * FROM parts WHERE id = ?", (keep_id,), one=True)
    if not keep:
        return 0
    n = 0
    for oid in other_ids:
        if oid == keep_id:
            continue
        other = db.query("SELECT * FROM parts WHERE id = ?", (oid,), one=True)
        if not other:
            continue
        # prázdne polia ponechanej karty doplníme z rušenej
        fill = {c: other[c] for c in ("order_code", "ean", "manufacturer", "supplier", "category", "location", "shelf",
                                       "params", "image", "location_id", "rack_id", "min_stock")
                if not keep.get(c) and other.get(c)}
        if keep.get("note") and other.get("note") and other["note"] not in keep["note"]:
            fill["note"] = keep["note"] + "\n" + other["note"]
        elif not keep.get("note") and other.get("note"):
            fill["note"] = other["note"]
        fill["qty_ordered_free"] = int(keep.get("qty_ordered_free") or 0) + int(other.get("qty_ordered_free") or 0)
        if fill:
            db.execute(f"UPDATE parts SET {', '.join(c + ' = ?' for c in fill)} WHERE id = ?", list(fill.values()) + [keep_id])
            keep.update(fill)
        db.execute("UPDATE receipts SET part_id = ? WHERE part_id = ?", (keep_id, oid))
        for pp in db.query("SELECT * FROM project_parts WHERE part_id = ?", (oid,)):
            ex = db.query("SELECT * FROM project_parts WHERE project_id = ? AND part_id = ?", (pp["project_id"], keep_id), one=True)
            if ex:      # oba diely v tom istom projekte → jeden riadok so sčítanými množstvami
                note = "; ".join(x for x in (ex["note"], pp["note"]) if x) or None
                db.execute("""UPDATE project_parts SET qty_required = ?, qty_ordered = ?, integrated_qty = ?,
                              integrated = ?, note = ? WHERE id = ?""",
                           (ex["qty_required"] + pp["qty_required"], (ex["qty_ordered"] or 0) + (pp["qty_ordered"] or 0),
                            (ex["integrated_qty"] or 0) + (pp["integrated_qty"] or 0),
                            1 if ex["integrated"] and pp["integrated"] else 0, note, ex["id"]))
                db.execute("DELETE FROM project_parts WHERE id = ?", (pp["id"],))
            else:
                db.execute("UPDATE project_parts SET part_id = ? WHERE id = ?", (keep_id, pp["id"]))
        db.execute("DELETE FROM parts WHERE id = ?", (oid,))
        if other.get("image") and other["image"] != keep.get("image"):
            delete_image(other["image"])
        n += 1
    db.commit()
    _oc_index_reset()
    return n


def import_bom_items(project_id, items, source="bom"):
    """Vloží položky kusovníka do projektu. Chýbajúce skladové karty vytvorí, náhľady doplní.

    source = odkiaľ diely prišli („eplan“ / „bom“) – podľa toho filter Eplan v Dieloch projektu."""
    db = get_db()
    stats = {"linked": 0, "created": 0, "images": 0, "matched": 0}
    seen = {}            # part_id → project_parts.id pridané v tomto importe (rovnaký diel viackrát → sčítať)
    _oc_index_reset()
    for it in items:
        part = None
        if it["code"]:
            part = db.query("SELECT * FROM parts WHERE LOWER(code) = LOWER(?)", (it["code"],), one=True)
        if not part and (it["order_code"] or it.get("ean")):
            # existujúca karta podľa objednávacieho čísla (aj inak zapísaného – medzery, pomlčky, DIN/ISO tvar) alebo EAN
            dups = find_part_duplicates(it["order_code"], it.get("ean"), it["name"])
            if dups:
                part = db.query("SELECT * FROM parts WHERE id = ?", (dups[0]["id"],), one=True)
                stats["matched"] += 1
        image = None
        if it.get("image") and (not part or not part.get("image")):
            try:
                image = save_image(_BytesUpload(it["image"]))
                stats["images"] += 1
            except Exception:
                image = None
        if not part:
            from .norms import order_code_with_norms
            code = it["code"] or next_part_code()
            it["order_code"] = order_code_with_norms(it["order_code"], it["name"])
            part_id = db.execute(
                """INSERT INTO parts (code, order_code, ean, name, manufacturer, supplier, category, params, image, unit)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id""",
                (code, it["order_code"] or None, it.get("ean") or None, it["name"] or it["order_code"] or code,
                 it["manufacturer"] or None, it["supplier"] or None, it.get("category") or None,
                 it.get("params") or None, image, it.get("unit") or "ks"))
            stats["created"] += 1
            _oc_index_reset()
        else:
            part_id = part["id"]
            if image:
                db.execute("UPDATE parts SET image = ? WHERE id = ?", (image, part_id))
            if it.get("ean") and not part.get("ean"):
                db.execute("UPDATE parts SET ean = ? WHERE id = ?", (it["ean"], part_id))
            # kábel na metre: karta s jednotkou „ks“, na ktorú ešte nič neprišlo → prepneme na „m“
            if it.get("unit") and (part.get("unit") or "ks") != it["unit"] and \
                    not db.scalar("SELECT COUNT(*) FROM receipts WHERE part_id = ?", (part_id,)):
                db.execute("UPDATE parts SET unit = ? WHERE id = ?", (it["unit"], part_id))
        if it["qty"] <= 0:
            continue
        note = it.get("pp_note") or None
        if part_id in seen:      # ten istý diel (inak zapísaný) v kusovníku znova → pripočítať množstvo
            cur = db.query("SELECT note FROM project_parts WHERE id = ?", (seen[part_id],), one=True)
            merged = "; ".join(x for x in (cur["note"] if cur else None, note) if x) or None
            db.execute("UPDATE project_parts SET qty_required = qty_required + ?, note = ? WHERE id = ?",
                       (it["qty"], merged, seen[part_id]))
            continue
        ex = db.query("SELECT id FROM project_parts WHERE project_id = ? AND part_id = ?",
                      (project_id, part_id), one=True)
        if ex:
            db.execute("UPDATE project_parts SET qty_required = ?, note = COALESCE(?, note), source = ? WHERE id = ?",
                       (it["qty"], note, source, ex["id"]))
            seen[part_id] = ex["id"]
        else:
            seen[part_id] = db.execute(
                "INSERT INTO project_parts (project_id, part_id, qty_required, note, source) VALUES (?, ?, ?, ?, ?) RETURNING id",
                (project_id, part_id, it["qty"], note, source))
        stats["linked"] += 1
    return stats


# --- Fulltextové hľadanie dielov -----------------------------------------------

SEARCH_FIELDS = [
    ("order_code", "Objednávacie číslo"), ("code", "Označenie"), ("ean", "EAN"), ("name", "Názov"),
    ("manufacturer", "Výrobca"), ("supplier", "Dodávateľ"), ("category", "Kategória"),
    ("location_full", "Umiestnenie"), ("params", "Parametre"), ("note", "Poznámka"),
    ("norms", "Norma DIN/ISO"),
]


def _fold(text):
    """Malé písmená bez diakritiky: 'Stýkač' -> 'stykac'."""
    import unicodedata
    text = unicodedata.normalize("NFKD", str(text or "").lower())
    return "".join(c for c in text if not unicodedata.combining(c))


def _compact(text):
    """Bez medzier, pomlčiek, bodiek a lomiek: '6ES7 214-1AG40' -> '6es72141ag40'."""
    return "".join(c for c in _fold(text) if c.isalnum())


def search_parts(q, limit=50):
    """Hľadá vo všetkých textových poliach skladovej karty.

    - nerozlišuje veľké/malé písmená ani diakritiku,
    - ignoruje medzery, pomlčky a bodky v číslach (6ES7214-1AG40 = 6es7 214 1ag40),
    - viac slov = každé slovo sa musí niekde vyskytnúť (napr. "festo ventil").
    Vracia zoznam dielov zoradený podľa relevancie, s kľúčom 'matched' (kde sa našlo).
    """
    q = (q or "").strip()
    if not q:
        return []
    tokens = [t for t in _fold(q).split() if t]
    q_compact = _compact(q)
    q_ean = normalize_ean(q)
    rows = get_db().query("SELECT * FROM parts")
    results = []
    from .norms import search_text as norm_search_text

    for p in rows:
        p["location_full"] = location_label(p)
        p["norms"] = norm_search_text(p)
        folded = {f: _fold(p.get(f)) for f, _ in SEARCH_FIELDS}
        compact = {f: _compact(p.get(f)) for f, _ in SEARCH_FIELDS}
        haystack = " ".join(folded.values())
        hay_compact = "".join(compact.values())
        whole = bool(q_compact) and any(q_compact in compact[f] for f, _ in SEARCH_FIELDS)
        if not whole and not all(t in haystack or (_compact(t) and _compact(t) in hay_compact) for t in tokens):
            continue
        matched = []
        for f, label in SEARCH_FIELDS:
            if (q_compact and q_compact in compact[f]) or any(t in folded[f] for t in tokens):
                matched.append(label)
        score = 0
        segs = [_compact(x) for x in str(p.get("order_code") or "").split(" / ")]
        if q_compact and (q_compact in (compact["order_code"], compact["code"]) or q_compact in segs
                          or (q_ean and q_ean == p.get("ean"))):
            score += 1000
        elif q_compact and (q_compact in compact["order_code"] or q_compact in compact["code"]):
            score += 500
        if q_compact and (q_compact == compact["order_code"] or q_compact in segs or (q_ean and q_ean == p.get("ean"))):
            score += 300                       # objednávacie číslo / EAN má prednosť pred označením
        if q_compact and q_compact in compact["name"]:
            score += 200
        score += 10 * sum(1 for t in tokens if t in folded["name"])
        score -= len(matched) == 0
        p["matched"] = matched
        p["_score"] = score
        results.append(p)
    results.sort(key=lambda p: (-p["_score"], p["code"]))
    return results[:limit]


# --- Lokácie, regály a umiestnenie dielov -----------------------------------------

def locations_map():
    """Všetky lokácie {id: lokácia} (napr. Hlavný sklad, Dielňa) – načítané raz za požiadavku."""
    from flask import g

    if "locations" not in g:
        rows = get_db().query("SELECT * FROM locations ORDER BY name")
        g.locations = {r["id"]: r for r in rows}
    return g.locations


def racks_map():
    """Všetky regály {id: regál} – v rámci jednej požiadavky sa načítajú iba raz."""
    from flask import g

    if "racks" not in g:
        rows = get_db().query("""
            SELECT r.*, p.name AS project_name, p.order_no AS project_order_no
            FROM racks r LEFT JOIN projects p ON p.id = r.project_id ORDER BY r.code""")
        locs = locations_map()
        for r in rows:
            r["title"] = r["name"] or r["project_name"] or ""
            r["label"] = r["code"] + (" – " + r["title"] if r["title"] else "")
            loc = locs.get(r["location_id"])
            r["location_name"] = loc["name"] if loc else ""
            r["full_label"] = (r["location_name"] + " › " if loc else "") + r["label"]
            r["shelves"] = [str(i) for i in range(1, int(r["shelf_count"] or 0) + 1)]
        rows.sort(key=lambda r: (r["location_name"] == "", r["location_name"].lower(), r["code"]))
        g.racks = {r["id"]: r for r in rows}
    return g.racks


def location_parts(part):
    """(lokácia, regál, polica, vlastné pomenovanie) pre zobrazenie umiestnenia dielu."""
    rack = racks_map().get(part.get("rack_id")) if part.get("rack_id") else None
    loc_id = (rack or {}).get("location_id") or part.get("location_id")
    loc = locations_map().get(loc_id) if loc_id else None
    return loc, rack, (part.get("shelf") or "").strip(), (part.get("location") or "").strip()


def shelf_text(shelf):
    return ("polica " + shelf) if shelf[:1].isdigit() else shelf


def location_label(part):
    """Umiestnenie dielu ako text, napr. 'Hlavný sklad › R1 – Elektro › polica 3'."""
    loc, rack, shelf, other = location_parts(part)
    out = []
    if loc:
        out.append(loc["name"])
    if rack:
        out.append(rack["label"])
    if shelf:
        out.append(shelf_text(shelf))
    if other:
        out.append(other)
    return " › ".join(out)


# --- Import zoznamu dielov z EPLAN (XML export "partsList") ----------------------

EPLAN_MANUFACTURERS = {
    "PXC": "Phoenix Contact", "SE": "Schneider Electric", "SIE": "Siemens", "FES": "Festo", "KEY": "Keyence",
    "HELU": "Helukabel", "SCHR": "Schrack", "WEI": "Weidmüller", "MWP": "Mean Well", "RIT": "Rittal",
    "WAGO": "WAGO", "LAPP": "Lapp", "OMR": "Omron", "IFM": "ifm", "SICK": "SICK", "PIL": "Pilz",
    "BAL": "Balluff", "ABB": "ABB", "EAT": "Eaton", "MUR": "Murrelektronik", "HAR": "Harting",
    "BECK": "Beckhoff", "TUR": "Turck", "LEU": "Leuze", "PEP": "Pepperl+Fuchs", "SMC": "SMC", "FIN": "Finder",
    "WEID": "Weidmüller", "OBO": "OBO Bettermann", "HAG": "Hager", "LEG": "Legrand", "BOS": "Bosch Rexroth",
}


def _eplan_text(value, prefer=("sk_SK", "cs_CZ", "en_US", "de_DE")):
    """EPLAN viacjazyčný text 'de_DE@Text;en_US@Text;' → text v preferovanom jazyku."""
    if not value:
        return ""
    if "@" not in value:
        return value.strip()
    texts = {}
    for chunk in value.split(";"):
        if "@" in chunk:
            lang, text = chunk.split("@", 1)
            if text.strip():
                texts[lang.strip()] = " ".join(text.split())
    for lang in prefer:
        if texts.get(lang):
            return texts[lang]
    return next(iter(texts.values()), "")


def _eplan_length_m(part):
    """Dĺžka kábla v metroch z EPLAN (P_ARTICLE_PARTIAL_LENGTH „6 m“, „500 mm“…); 0 ak nie je."""
    import re
    txt = (part.get("P_ARTICLE_PARTIAL_LENGTH_FULL") or part.get("P_ARTICLE_PARTIAL_LENGTH") or "").strip()
    m = re.match(r"^\s*([\d.,]+)\s*([a-zA-Zµ]*)", txt)
    if not m:
        val = part.get("P_ARTICLE_PARTIAL_LENGTH_VALUE")
        try:
            return float(val) if val else 0.0      # bez jednotky – predpokladáme metre
        except ValueError:
            return 0.0
    try:
        num = float(m.group(1).replace(",", "."))
    except ValueError:
        return 0.0
    unit = m.group(2).lower()
    factor = {"mm": 0.001, "cm": 0.01, "dm": 0.1, "km": 1000.0}.get(unit, 1.0)
    return round(num * factor, 3)


def _fmt_m(v):
    return (f"{v:.3f}".rstrip("0").rstrip(".") or "0").replace(".", ",") + " m"


def parse_eplan_xml(stream):
    """Načíta EPLAN export zoznamu dielov (XML <partsList><device><part …/>).

    Vracia {"structures": {štruktúra: počet záznamov}, "articles": [...]} – pri každom artikli sú počty
    kusov rozdelené podľa štruktúry stránok (napr. '=ND+R1', '&DOK'), aby si používateľ mohol vybrať,
    ktoré časti projektu započítať (EPLAN často obsahuje aj kópie stránok v dokumentácii).
    """
    import xml.etree.ElementTree as ET

    root = ET.parse(stream).getroot()
    if root.tag != "partsList":
        raise ValueError("Toto nie je EPLAN export zoznamu dielov (chýba <partsList>).")
    structures, articles = {}, {}
    for part in root.iter("part"):
        pn = (part.get("P_ARTICLEREF_PARTNO") or "").strip()
        if not pn:
            continue
        page = part.get("P_INSTANCE_PAGEFULLNAME") or ""
        struct = page.split("/")[0] or "(bez štruktúry)"
        structures[struct] = structures.get(struct, 0) + 1
        try:
            count = float((part.get("P_ARTICLEREF_COUNT") or "1").replace(",", "."))
        except ValueError:
            count = 1.0
        a = articles.get(pn)
        if a is None:
            prefix, _, rest = pn.partition(".")
            known = rest and prefix.isalpha() and len(prefix) <= 5
            maker_code = part.get("P_ARTICLE_MANUFACTURER") or (prefix if known else "")
            descr = _eplan_text(part.get("P_ARTICLE_DESCR1")) or _eplan_text(part.get("P_ARTICLE_DESCR2"))
            typenr = (part.get("P_ARTICLE_TYPENR") or "").strip()
            name = (descr if typenr and typenr.lower() in descr.lower() else
                    " ".join(x for x in (descr, typenr) if x)) or pn
            params = []
            if typenr:
                params.append("Typ: " + typenr)
            if part.get("P_ARTICLE_ORDERNR"):
                params.append("Obj. č. (EPLAN): " + part.get("P_ARTICLE_ORDERNR"))
            params.append("EPLAN artikel: " + pn)
            note = _eplan_text(part.get("P_ARTICLE_NOTE"))
            if note:
                params.append(note[:400])
            a = articles[pn] = {
                "partno": pn,
                "order_code": rest if known else pn,
                "name": name[:255],
                "manufacturer": EPLAN_MANUFACTURERS.get(maker_code, maker_code),
                "supplier": part.get("P_ARTICLE_SUPPLIER") or "",
                "params": "\n".join(params),
                "category": "Elektro",
                "counts": {}, "tags": {}, "inst": {},
            }
        tag = (part.get("P_FUNC_DEVICETAG_FULLNAME") or "").strip()
        length = _eplan_length_m(part)
        # jednotlivé kusy (napr. kábel 1W5 nakreslený na dvoch stránkach je stále jeden kábel)
        key = tag or part.get("P_PROPUSER_DBOBJECTID") or str(len(a["inst"].get(struct, {})))
        inst = a["inst"].setdefault(struct, {})
        inst[key] = max(inst.get(key, 0.0), length)
        if length > 0:
            a["cable"] = True
        a["counts"][struct] = a["counts"].get(struct, 0) + count
        if tag:
            a["tags"].setdefault(struct, [])
            if tag not in a["tags"][struct]:
                a["tags"][struct].append(tag)
    for a in articles.values():
        if a.get("cable"):
            # káble: kusy = rôzne káble (podľa označenia), metre = súčet ich dĺžok
            a["counts"] = {s: len(v) for s, v in a["inst"].items()}
            a["meters"] = {s: round(sum(v.values()), 3) for s, v in a["inst"].items()}
            a["lengths"] = {s: {t: l for t, l in v.items() if l > 0} for s, v in a["inst"].items()}
            # kábel na metre (HELU…) vs. hotový kábel s dĺžkou v type (Festo NEBA-…-2.5-…) → na kusy
            import re
            typ = " ".join(l[4:] for l in a["params"].splitlines() if l.startswith("Typ: ")).lower()
            tokens = set(re.split(r"[^0-9a-z.,]+", typ.replace(",", ".")))
            vals = {_fmt_m(l)[:-2].replace(",", ".") for v in a["lengths"].values() for l in v.values()}
            a["per_meter"] = not (vals & tokens)
            a["params"] += "\nKábel – dĺžky podľa EPLAN: " + ", ".join(
                sorted({_fmt_m(l) for v in a["lengths"].values() for l in v.values()}))
        a.pop("inst", None)
    arts = sorted(articles.values(), key=lambda a: (a["manufacturer"].lower(), a["order_code"]))
    return {"structures": structures, "articles": arts}


def eplan_items(parsed, selected_structs, excluded=(), meters=None):
    """Z načítaného EPLAN súboru vytvorí položky pre import (len zvolené štruktúry a artikle).

    meters = artikle (partno) káblov, ktoré sa majú počítať v metroch (súčet dĺžok); None = podľa predvoľby."""
    import math
    items = []
    for a in parsed["articles"]:
        if a["partno"] in excluded:
            continue
        qty = sum(v for s, v in a["counts"].items() if s in selected_structs)
        if qty <= 0:
            continue
        tags = []
        for s in selected_structs:
            for t in a["tags"].get(s, []):
                if t not in tags:
                    tags.append(t)
        unit = None
        in_m = a.get("cable") and (a["partno"] in meters if meters is not None else a.get("per_meter"))
        if in_m:
            total = sum(v for s, v in a.get("meters", {}).items() if s in selected_structs)
            qty, unit = math.ceil(total - 1e-9), "m"
            lens = [(t, l) for s in selected_structs for t, l in a.get("lengths", {}).get(s, {}).items()]
            note = "Káble: " + ", ".join(f"{t} {_fmt_m(l)}" for t, l in lens) + f" (spolu {_fmt_m(total)})"
        elif a.get("cable"):
            lens = [(t, l) for s in selected_structs for t, l in a.get("lengths", {}).get(s, {}).items()]
            note = "Káble: " + ", ".join(f"{t} {_fmt_m(l)}" if l else t for t, l in lens)
        else:
            note = ("Označenie v schéme: " + ", ".join(tags)) if tags else ""
        items.append({"code": "", "order_code": a["order_code"], "name": a["name"],
                      "manufacturer": a["manufacturer"], "supplier": a["supplier"], "params": a["params"],
                      "category": a["category"], "image": None, "qty": int(round(qty)), "unit": unit,
                      "pp_note": note[:500]})
    return items


# --- Skenovanie čiarových / 2D kódov ------------------------------------------------

def normalize_ean(text):
    """Zjednotí zápis EAN/GTIN: bez medzier a pomlčiek, UPC-A (12) a GTIN-14 s nulou → EAN-13.

    Pre text, ktorý nie je číselný kód dĺžky 8, 12, 13 alebo 14, vráti prázdny reťazec.
    """
    digits = "".join(c for c in str(text or "") if not c.isspace() and c != "-")
    if not digits.isdigit() or len(digits) not in (8, 12, 13, 14):
        return ""
    if len(digits) == 12:
        digits = "0" + digits
    if len(digits) == 14 and digits.startswith("0"):
        digits = digits[1:]
    return digits


def ean_valid(code):
    """Kontrolná číslica EAN-8 / EAN-13 / GTIN-14."""
    if not code or not code.isdigit() or len(code) not in (8, 13, 14):
        return False
    body, check = code[:-1], int(code[-1])
    total = sum(int(d) * (3 if i % 2 == 0 else 1) for i, d in enumerate(reversed(body)))
    return (10 - total % 10) % 10 == check


def looks_like_ean(text):
    return ean_valid(normalize_ean(text))


def scan_variants(text):
    """Z naskenovaného textu vytvorí kandidátov na objednávacie číslo.

    Štítky výrobcov často obsahujú viac údajov naraz (DataMatrix/QR oddelené znakom GS) alebo
    identifikátory pred číslom dielu (ANSI MH10: 1P…, P…, 30P…; GS1: 240…). Skúšame najprv celý text.
    """
    import re

    raw = (text or "").strip()
    out = []

    def add(v):
        v = (v or "").strip()
        if v and v not in out:
            out.append(v)

    add(raw)
    for seg in re.split(r"[\x1d\x1e\x04\r\n;|]+", raw):
        seg = re.sub(r"^\][A-Za-z]\d", "", seg.strip())        # identifikátor symboliky, napr. ]C1
        seg = re.sub(r"^\[\)>\s*\d{0,2}", "", seg)              # hlavička ISO 15434 "[)>06"
        add(seg)
        m = re.match(r"^(?:1P|30P|P)(.{3,})$", seg)            # ANSI MH10.8.2 – číslo dielu
        if m:
            add(m.group(1))
        m = re.match(r"^01(\d{14})", seg)                     # GS1 AI 01 – GTIN (EAN v 2D kóde)
        if m:
            add(normalize_ean(m.group(1)))
        m = re.match(r"^240(.{3,})$", seg)                     # GS1 AI 240 – dodatočné ID produktu
        if m:
            add(m.group(1))
    return out


def decode_barcodes(stream):
    """Prečíta čiarové a 2D kódy (Code128, Code39, EAN, QR, DataMatrix…) z fotografie."""
    from PIL import Image, ImageOps

    try:
        import zxingcpp
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError("Na serveri chýba knižnica zxing-cpp (pip install zxing-cpp).") from exc
    img = ImageOps.exif_transpose(Image.open(stream)).convert("RGB")
    img.thumbnail((2400, 2400))
    codes = []
    for candidate in (img, ImageOps.autocontrast(img.convert("L"))):
        for r in zxingcpp.read_barcodes(candidate):
            if r.text and r.text not in codes:
                codes.append(r.text)
        if codes:
            break
    return codes
