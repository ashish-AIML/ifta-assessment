"""Extractors: turn raw evidence (or raw OCR output) into field-level records.

Each extractor returns a list of *records*; each record is a dict with
  record_id, record_type, source_file, source_sha256, source_ref, extraction_id, engine
  fields: {name: {raw_text, machine_value, machine_conf, review_present, review_value,
                  final_value, value_source, field_confidence, extraction_error, ...}}
The field-level detail is what gives auditors traceability from a curated number back to
the exact cell / OCR line / reviewer decision it came from.
"""
from __future__ import annotations
import re, json, datetime as dt
import openpyxl

from .confidence import score_field, values_match
from .lineage import record_id

# ----------------------------------------------------------------------------- dates
MONTHS = {m: i for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}


def infer_document_date_order(texts) -> str | None:
    """If every unambiguous d/m/y date in a document is day-first (e.g. 13/1/22), treat the ambiguous ones
    the same way. Returns 'DMY', 'MDY' or None (mixed/unknown -> leave ambiguous)."""
    votes = set()
    for t in texts:
        m = re.fullmatch(r"(\d{1,2})[-/.](\d{1,2})[-/.](\d{2,4})", str(t or "").strip())
        if m:
            a, b = int(m.group(1)), int(m.group(2))
            if a > 12 >= b:
                votes.add("DMY")
            elif b > 12 >= a:
                votes.add("MDY")
    return votes.pop() if len(votes) == 1 else None


def parse_date_text(s, order: str | None = None) -> dict:
    """Return {'value': date|None, 'candidates': [...], 'rule': str}. Ambiguity is reported, not guessed."""
    if s is None or str(s).strip() == "":
        return {"value": None, "candidates": [], "rule": "missing"}
    if isinstance(s, (dt.datetime, dt.date)):
        d = s.date() if isinstance(s, dt.datetime) else s
        return {"value": d, "candidates": [d], "rule": "native_excel_date"}
    t = str(s).strip()
    m = re.fullmatch(r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})", t)
    if m:
        y, mo, d = map(int, m.groups())
        return {"value": dt.date(y, mo, d), "candidates": [dt.date(y, mo, d)], "rule": "iso_ymd"}
    m = re.fullmatch(r"(\d{4})(\d{2})(\d{2})", t)
    if m:
        y, mo, d = map(int, m.groups())
        try:
            return {"value": dt.date(y, mo, d), "candidates": [dt.date(y, mo, d)], "rule": "ccyymmdd"}
        except ValueError:
            pass
    m = re.fullmatch(r"([A-Za-z]{3})[a-z]*\.?\s+(\d{1,2}),?\s+(\d{4})", t)
    if m:
        d = dt.date(int(m.group(3)), MONTHS[m.group(1).lower()], int(m.group(2)))
        return {"value": d, "candidates": [d], "rule": "month_name"}
    m = re.fullmatch(r"(\d{1,2})[-/.](\d{1,2})[-/.](\d{2,4})", t)
    if m:
        a, b, y = map(int, m.groups())
        y = y + 2000 if y < 100 else y
        cands = []
        for d_, mo_, rule in ((a, b, "DMY"), (b, a, "MDY")):
            try:
                cands.append((dt.date(y, mo_, d_), rule))
            except ValueError:
                pass
        uniq = {c for c, _ in cands}
        if len(uniq) > 1 and order:
            pick = [c for c, r in cands if r == order]
            if pick:
                return {"value": pick[0], "candidates": [c for c, _ in cands], "rule": f"{order}_inferred_from_document"}
        if len(uniq) == 1:
            return {"value": cands[0][0], "candidates": [cands[0][0]], "rule": cands[0][1]}
        return {"value": None, "candidates": [c for c, _ in cands], "rule": "ambiguous_DMY_or_MDY"}
    return {"value": None, "candidates": [], "rule": "unparseable"}


def _num(s):
    if s is None:
        return None
    if isinstance(s, (int, float)):
        return float(s)
    t = re.sub(r"[^\d.]", "", str(s))
    try:
        return float(t) if t else None
    except ValueError:
        return None


def _rec(record_type, source_file, sha, source_ref, engine, extraction_id, fields, **extra):
    return {"record_id": record_id(record_type, sha, source_ref), "record_type": record_type,
            "source_file": source_file, "source_sha256": sha, "source_ref": source_ref,
            "engine": engine, "extraction_id": extraction_id, "fields": fields, **extra}


# ----------------------------------------------------------------------------- 1. spreadsheet log
def extract_xlsx_log(path, source_file, sha) -> tuple[list[dict], dict]:
    wb_f = openpyxl.load_workbook(path, data_only=False)   # formulas as written
    wb_v = openpyxl.load_workbook(path, data_only=True)    # values Excel last calculated
    ws_f, ws_v = wb_f.active, wb_v.active
    header = [c.value for c in ws_f[1]]
    col = {h: i for i, h in enumerate(header) if h}
    raw_dump, records = {"sheet": ws_f.title, "rows": []}, []
    for r in range(2, ws_f.max_row + 1):
        rf = [c.value for c in ws_f[r]]
        rv = [c.value for c in ws_v[r]]
        if all(v is None for v in rv):
            continue
        raw_dump["rows"].append({"row": r, "formulas": [str(x) if x is not None else None for x in rf],
                                 "values": [str(x) if x is not None else None for x in rv]})
        ref = f"{ws_f.title}!A{r}:F{r}"
        fields = {}
        for name, h in [("origin", "Origin"), ("destination", "Destination")]:
            v = rv[col[h]]
            fields[name] = {"raw_text": v, "cell": f"{openpyxl.utils.get_column_letter(col[h]+1)}{r}",
                            **score_field(source_kind="native_cell", machine_value=v.strip() if isinstance(v, str) else v)}
        for name, h in [("start_odometer", "Start_Odometer"), ("end_odometer", "End_Odometer"), ("distance_km", "Distance_km")]:
            v, f = rv[col[h]], rf[col[h]]
            is_formula = isinstance(f, str) and f.startswith("=")
            fields[name] = {"raw_text": f, "cell": f"{openpyxl.utils.get_column_letter(col[h]+1)}{r}",
                            "is_formula": is_formula,
                            **score_field(source_kind="native_formula" if is_formula else "native_cell", machine_value=_num(v))}
        dv = rv[col["Date"]]
        pd_ = parse_date_text(dv)
        kind = "native_cell" if pd_["rule"] == "native_excel_date" else "native_text_date"
        fields["trip_date"] = {"raw_text": None if dv is None else str(dv), "cell": f"F{r}", "parse_rule": pd_["rule"],
                               "candidates": [c.isoformat() for c in pd_["candidates"]],
                               **score_field(source_kind=kind, machine_value=pd_["value"])}
        records.append(_rec("trip", source_file, sha, ref, "openpyxl", f"bronze/{source_file}.json", fields,
                            source_system="spreadsheet_log", row_number=r))
    return records, raw_dump


# ----------------------------------------------------------------------------- 2. scanned jurisdiction log
LOG_COLS = ["date", "start_km", "origin", "destination", "end_km", "total_km",
            "ab_km", "bc_km", "sk_km", "mb_km", "on_km", "qc_km", "yt_km",
            "ab_fuel_l", "bc_fuel_l", "sk_fuel_l", "mb_fuel_l", "on_fuel_l", "qc_fuel_l"]
NUMERIC = {"start_km", "end_km", "total_km"} | {c for c in LOG_COLS if c.endswith("_km") or c.endswith("_fuel_l")}


def _ocr_data_rows(page_json):
    """Keep grid rows that look like trips (>=3 numeric cells and a 6-digit odometer)."""
    rows = []
    for i, row in enumerate(page_json["rows"][1:], start=1):
        cells = {LOG_COLS[c]: row[c] for c in range(min(len(row), len(LOG_COLS)))}
        nums = [k for k, v in cells.items() if k in NUMERIC and re.fullmatch(r"\d+", v["text"] or "")]
        has_odo = any(len(cells[k]["text"] or "") in (6, 7) for k in ("start_km", "end_km") if k in cells)
        if len(nums) >= 3 and has_odo:
            rows.append((i, cells))
    return rows


def extract_scanned_log(pages_ocr: list[dict], source_file, sha, review_rows: dict | None,
                        handwritten: set | None = None) -> list[dict]:
    """pages_ocr: [{'page': n, 'rows': grid}]  review_rows: {(page,row): {...}} from human review."""
    handwritten = handwritten or set()
    records = []
    all_dates = [c["date"]["text"] for pj in pages_ocr for _, c in _ocr_data_rows(pj)]
    all_dates += [v.get("date") for v in (review_rows or {}).values()]
    order = infer_document_date_order(all_dates)
    for pj in pages_ocr:
        p = pj["page"]
        for idx, (grid_row, cells) in enumerate(_ocr_data_rows(pj), start=1):
            rv = (review_rows or {}).get((p, idx))
            fields = {}
            for name in LOG_COLS:
                cell = cells.get(name, {"text": "", "confidence": None, "bbox": None})
                txt = (cell["text"] or "").strip()
                if name in NUMERIC:
                    mv = _num(txt) if re.fullmatch(r"\d+", txt) else (None if not txt else None)
                elif name == "date":
                    mv = parse_date_text(txt, order)["value"] if txt else None
                else:
                    mv = txt or None
                rev_val = None
                if rv is not None:
                    rv_raw = rv.get(name)
                    if name == "date":
                        rev_val = parse_date_text(rv_raw, order)["value"]
                    elif name in NUMERIC:
                        rev_val = _num(rv_raw)
                    else:
                        rev_val = rv_raw if rv_raw not in ("", None) else None
                ok = True
                if name in ("start_km", "end_km") and mv is not None:
                    ok = 100000 <= mv <= 9_999_999
                s = score_field(source_kind="ocr", machine_value=mv, machine_conf=cell["confidence"],
                                review_present=rv is not None, review_value=rev_val,
                                handwritten=(p, idx, name) in handwritten, validation_ok=ok)
                if s["final_value"] is None and not txt and rv is None:
                    s["field_confidence"] = None
                fields[name] = {"raw_text": txt, "machine_value": mv.isoformat() if isinstance(mv, dt.date) else mv,
                                "machine_conf": cell["confidence"], "bbox": cell["bbox"],
                                "review_value": rev_val.isoformat() if isinstance(rev_val, dt.date) else rev_val, **s}
            records.append(_rec("trip", source_file, sha, f"page {p} / row {idx} (grid row {grid_row})",
                                pj.get("engine", "ocr"), f"bronze/{source_file}/page{p:02d}.json", fields,
                                source_system="scanned_jurisdiction_log", page=p, row_on_page=idx,
                                reviewer_note=(rv or {}).get("reviewer_note")))
    return records


def detect_duplicate_pages(pages_ocr: list[dict]) -> dict:
    """Pages whose OCR'd start odometers mostly coincide with an earlier page are duplicate scans."""
    sigs = {}
    for pj in pages_ocr:
        sigs[pj["page"]] = {c["start_km"]["text"] for _, c in _ocr_data_rows(pj) if c["start_km"]["text"]}
    dup = {}
    pages = sorted(sigs)
    for i, a in enumerate(pages):
        for b in pages[:i]:
            if b in dup:
                continue
            inter = len(sigs[a] & sigs[b])
            if sigs[a] and inter / max(1, min(len(sigs[a]), len(sigs[b]))) >= 0.6:
                dup[a] = {"duplicate_of_page": b, "overlap": round(inter / len(sigs[a]), 2)}
                break
    return dup


# ----------------------------------------------------------------------------- 3. receipts
FUEL_WORDS = {"DIESEL": "DIESEL", "UNLEADED": "GASOLINE", "REGULAR": "GASOLINE", "BRONZE": "GASOLINE",
              "PLUS": "GASOLINE", "EREG": "GASOLINE", "SUPREME": "GASOLINE", "MULTI": "MIXED"}
VENDORS = ["PETRO-CANADA", "PETRO CANADA", "SHELL", "ESSO", "UFA", "COSTCO", "CO-OP", "CO-OPERATIVE", "HUSKY", "CHEVRON"]


def parse_receipt_lines(lines: list[dict]) -> dict:
    """Regex field finder over OCR lines -> {field: (value, conf, raw_line)}. Deliberately simple and
    transparent; in AWS, Textract AnalyzeExpense returns these as typed SummaryFields instead."""
    out = {}
    def put(k, v, ln):
        if k not in out and v not in (None, ""):
            out[k] = (v, ln["confidence"], ln["text"])
    for ln in lines:
        t = ln["text"].upper()
        for v in VENDORS:
            if v in t.replace(" ", "-") or v in t:
                put("vendor", v.title(), ln)
        m = re.search(r"(20\d{2})[-/.](\d{2})[-/.](\d{2})", t)
        if m:
            try:
                put("date", dt.date(*map(int, m.groups())), ln)
            except ValueError:          # OCR produced an impossible date - leave for review
                pass
        m = re.search(r"\b(\d{1,2}:\d{2}(:\d{2})?)\b", t)
        if m:
            put("time", m.group(1), ln)
        m = re.search(r"LIT(?:RE|ER)S?\s*:?\s*L?\s*(\d{1,4}[.,]\d{2,3})", t) or re.search(r"(\d{1,4}\.\d{3})\s*L\b", t)
        if m:
            put("litres", float(m.group(1).replace(",", ".")), ln)
        m = re.search(r"PRICE\s*/\s*[LG]\S*\s*\$?\s*(\d\.\d{3})", t) or re.search(r"AT\s*\$?(\d\.\d{3})", t)
        if m:
            put("price_per_litre", float(m.group(1)), ln)
        m = re.search(r"(TOTAL(?: OWED| FUEL)?|FUEL SALE|SALE)\D{0,12}(\d{1,5}\.\d{2})", t)
        if m:
            put("total", float(m.group(2)), ln)
        m = re.search(r"\b(GST|F-?HST|P-?HST|PST)\b.*?(\d{1,4}\.\d{2})", t)
        if m:
            put("tax_" + m.group(1).replace("-", "").lower(), float(m.group(2)), ln)
        for w, cat in FUEL_WORDS.items():
            if re.search(rf"\b{w}\b", t):
                put("fuel_type", w, ln)
        m = re.search(r"(INVOICE\s*(?:NO|NUMBER)?|TRANS\s*#?|TRAN)\s*[:#]?\s*([A-Z0-9]{5,})", t)
        if m:
            put("invoice_no", m.group(2), ln)
        m = re.search(r"\b(AB|BC|SK|MB|ON|QC)\b", t)
        if m and "province" not in out:
            put("province", m.group(1), ln)
        for prov_word, code in (("ALBERTA", "AB"), ("ONTARIO", "ON"), ("BRITISH COLUMBIA", "BC")):
            if prov_word in t:
                put("province", code, ln)
    return out


RECEIPT_FIELDS = ["vendor", "city", "province", "invoice_no", "date", "time", "fuel_type", "litres",
                  "price_per_litre", "total", "tax_gst", "tax_fhst", "tax_phst", "tax_pst", "payment", "unit_no", "odometer"]


def extract_receipt(ocr: dict, child: dict, sha_parent, review: dict | None, doc_quality: float) -> list[dict]:
    found = parse_receipt_lines(ocr["lines"])
    rv = review or {}
    taxes = {("tax_" + k.lower()): v for k, v in (rv.get("taxes") or {}).items()}
    rv_flat = {**rv, **taxes}
    illegible = rv.get("legible") is False
    recs = []
    base_fields = {}
    for f in RECEIPT_FIELDS:
        mv, mc, raw = found.get(f, (None, None, None))
        rev_val = rv_flat.get(f) if review is not None else None
        if f == "date" and rev_val:
            rev_val = dt.date.fromisoformat(rev_val)
        ok = True
        if f == "litres" and mv is not None:
            ok = 1 <= mv <= 2000
        s = score_field(source_kind="ocr", machine_value=mv, machine_conf=mc,
                        review_present=review is not None, review_value=rev_val,
                        illegible=illegible and f in ("date", "litres", "vendor", "city"), validation_ok=ok)
        iso = lambda x: x.isoformat() if isinstance(x, dt.date) else x
        base_fields[f] = {"raw_text": raw, "machine_value": iso(mv), "machine_conf": mc,
                          "review_value": iso(rev_val), **{k: iso(v) for k, v in s.items()}}
    common = dict(engine=ocr.get("engine"), extraction_id=f"bronze/{child['parent_file']}/{child['source_ref']}.json",
                  doc_quality=doc_quality, reviewer_note=rv.get("notes"), embedded_position=child["position"],
                  evidence_image=str(child["child_path"]).replace("\\", "/").split("/")[-1])
    if rv.get("statement"):          # monthly statement -> one record per line item (lineage keeps the line index)
        for i, li in enumerate(rv["line_items"], start=1):
            fields = {k: dict(v) for k, v in base_fields.items()}
            for k, src in (("date", "date"), ("time", "time"), ("city", "city"), ("province", "province"),
                           ("fuel_type", "fuel_type"), ("litres", "litres"), ("price_per_litre", "price_per_litre"),
                           ("total", "total"), ("tax_gst", "gst")):
                mv = fields[k]["machine_value"]
                s = score_field(source_kind="ocr", machine_value=None, machine_conf=None, review_present=True,
                                review_value=li[src])
                fields[k].update({"review_value": li[src], **s, "machine_value": None})
            fields["site"] = {"raw_text": li["site"], "final_value": li["site"], "field_confidence": 0.9, "value_source": "human_review"}
            recs.append(_rec("fuel_purchase", child["parent_file"], sha_parent, f"{child['source_ref']} / line {i}",
                             fields=fields, statement_total=rv.get("total"), **common))
    else:
        recs.append(_rec("fuel_purchase", child["parent_file"], sha_parent, child["source_ref"], fields=base_fields, **common))
    return recs
