"""Silver layer: flatten field-level records into analytics-ready tables.

Tables produced
  extraction_fields   one row per (record, field): raw text, OCR value, reviewer value, final value,
                      value_source, field confidence  -> full traceability for every number
  trips               one row per trip leg (both distance logs, common schema)
  trip_jurisdiction   one row per (trip, jurisdiction) with km and litres (IFTA reporting grain)
  fuel_purchases      one row per fuel transaction (receipts and statement line items)
  conflict_log        every place two sources disagreed, which value was chosen and why
"""
from __future__ import annotations
import datetime as dt
import pandas as pd

from .confidence import record_confidence, band
from .places import normalise_place

TRIP_WEIGHTS = {"trip_date": 2, "start_odometer": 2, "end_odometer": 2, "distance_km": 3, "origin": 1, "destination": 1}
FUEL_WEIGHTS = {"date": 2, "litres": 3, "vendor": 1, "province": 2, "total": 1, "fuel_type": 1}
FUEL_CATEGORY = {"DIESEL": "DIESEL", "DIESEL CLE": "DIESEL", "UNLEADED": "GASOLINE", "REGULAR": "GASOLINE",
                 "BRONZE": "GASOLINE", "PLUS": "GASOLINE", "EREG": "GASOLINE"}

# Source hierarchy used when two sources disagree on the SAME fact (documented in docs/):
SOURCE_RANK = {"pos_receipt": 1,             # machine-printed at the point of sale, contemporaneous
               "odometer_observed": 2,       # typed odometer reading
               "driver_entry": 3,            # driver-entered distance / jurisdiction split / date text
               "spreadsheet_formula": 4}     # value calculated by a formula, not observed


# Placeholder vehicle IDs assigned by the pipeline because no document shows a VIN or unit number.
# They group rows from one log; they are NOT identity evidence and must never confirm or reject a fuel link.
SURROGATE_VEHICLE_IDS = {"scan": "LOG2-UNIT", "xlsx": "LOG1-UNIDENTIFIED"}


def fields_long(records: list[dict]) -> pd.DataFrame:
    rows = []
    for r in records:
        for name, f in r["fields"].items():
            rows.append({"record_id": r["record_id"], "record_type": r["record_type"], "field": name,
                         "source_file": r["source_file"], "source_ref": r["source_ref"],
                         "cell_or_bbox": f.get("cell") or (str(f.get("bbox")) if f.get("bbox") else None),
                         "raw_text": None if f.get("raw_text") is None else str(f.get("raw_text")),
                         "machine_value": None if f.get("machine_value") is None else str(f.get("machine_value")),
                         "machine_conf": f.get("machine_conf"),
                         "review_value": None if f.get("review_value") is None else str(f.get("review_value")),
                         "final_value": None if f.get("final_value") is None else str(f.get("final_value")),
                         "value_source": f.get("value_source"), "field_confidence": f.get("field_confidence"),
                         "extraction_error": bool(f.get("extraction_error"))})
    return pd.DataFrame(rows)


def _fv(r, k):
    return r["fields"].get(k, {}).get("final_value")


def _fc(r, k):
    return r["fields"].get(k, {}).get("field_confidence")


def build_trips(xlsx_recs, scan_recs, dup_pages: dict):
    trips, tj = [], []
    for r in xlsx_recs + scan_recs:
        scan = r["source_system"] == "scanned_jurisdiction_log"
        g = (lambda k, alt: _fv(r, k if not scan else alt))
        o, d = normalise_place(g("origin", "origin")), normalise_place(g("destination", "destination"))
        start, end = g("start_odometer", "start_km"), g("end_odometer", "end_km")
        dist = g("distance_km", "total_km")
        date = g("trip_date", "date")
        date = dt.date.fromisoformat(date) if isinstance(date, str) else date
        fs = {"trip_date": _fc(r, "trip_date" if not scan else "date"),
              "start_odometer": _fc(r, "start_odometer" if not scan else "start_km"),
              "end_odometer": _fc(r, "end_odometer" if not scan else "end_km"),
              "distance_km": _fc(r, "distance_km" if not scan else "total_km"),
              "origin": _fc(r, "origin"), "destination": _fc(r, "destination")}
        rc = record_confidence(fs, TRIP_WEIGHTS)
        num_keys = ["start_odometer", "end_odometer", "distance_km"] if not scan else ["start_km", "end_km", "total_km", "ab_km", "bc_km"]
        num_conf = [r["fields"][k]["field_confidence"] for k in num_keys if r["fields"].get(k, {}).get("field_confidence") is not None]
        dup = dup_pages.get(r.get("page")) if scan else None
        row = {
            "trip_id": r["record_id"], "source_system": r["source_system"], "source_file": r["source_file"],
            "source_sha256": r["source_sha256"], "source_ref": r["source_ref"], "extraction_id": r["extraction_id"],
            "engine": r["engine"], "page": r.get("page"), "row_number": r.get("row_number") or r.get("row_on_page"),
            "vehicle_id": SURROGATE_VEHICLE_IDS["scan" if scan else "xlsx"],
            "vehicle_id_verified": False,     # pipeline-assigned placeholder: no VIN/unit no. on any document
            "trip_date": date, "trip_date_raw": r["fields"].get("trip_date", r["fields"].get("date"))["raw_text"],
            "trip_date_rule": r["fields"].get("trip_date", {}).get("parse_rule", "ocr/review"),
            "trip_date_candidates": ",".join(r["fields"].get("trip_date", {}).get("candidates", [])),
            "origin_raw": o["raw"], "destination_raw": d["raw"],
            "origin": " > ".join(o["waypoints"]) or None, "destination": " > ".join(d["waypoints"]) or None,
            "origin_city": o["first"], "destination_city": d["last"],
            "route_provinces": ",".join(sorted({p for p in o["provinces"] + d["provinces"] if p})),
            "place_text_corrected": o["corrected"] or d["corrected"],
            "start_odometer": start, "end_odometer": end, "distance_km_reported": dist,
            "end_odometer_is_formula": bool(r["fields"].get("end_odometer", {}).get("is_formula")),
            "end_odometer_formula": r["fields"].get("end_odometer", {}).get("raw_text") if r["fields"].get("end_odometer", {}).get("is_formula") else None,
            "fuel_ab_l": _fv(r, "ab_fuel_l") if scan else None, "fuel_bc_l": _fv(r, "bc_fuel_l") if scan else None,
            "is_duplicate_scan": dup is not None, "duplicate_of_page": dup["duplicate_of_page"] if dup else None,
            "ocr_fields_corrected_by_review": sum(1 for f in r["fields"].values() if f.get("extraction_error")),
            "reviewer_note": r.get("reviewer_note"),
            "numeric_min_confidence": min(num_conf) if num_conf else None,
            "record_confidence": rc, "confidence_band": band(rc),
        }
        trips.append(row)
        if scan:
            for j in ("ab", "bc", "sk", "mb", "on", "qc", "yt"):
                km = _fv(r, f"{j}_km"); fuel = _fv(r, f"{j}_fuel_l") if j != "yt" else None
                if km or fuel:
                    tj.append({"trip_id": r["record_id"], "jurisdiction": j.upper(), "km": km or 0.0,
                               "fuel_litres": fuel or 0.0, "km_confidence": _fc(r, f"{j}_km"),
                               "fuel_confidence": _fc(r, f"{j}_fuel_l") if j != "yt" else None,
                               "is_duplicate_scan": dup is not None})
    return pd.DataFrame(trips), pd.DataFrame(tj)


def build_fuel(receipt_recs):
    rows = []
    for r in receipt_recs:
        fuel_type = _fv(r, "fuel_type")
        fs = {k: _fc(r, k) for k in FUEL_WEIGHTS}
        rc = record_confidence(fs, FUEL_WEIGHTS, r.get("doc_quality", 1.0))
        d = _fv(r, "date")
        taxes = {k: _fv(r, k) for k in ("tax_gst", "tax_fhst", "tax_phst", "tax_pst")}
        rows.append({
            "fuel_txn_id": r["record_id"], "source_file": r["source_file"], "source_sha256": r["source_sha256"],
            "source_ref": r["source_ref"], "extraction_id": r["extraction_id"], "engine": r["engine"],
            "evidence_image": f"bronze/children/receipts/{r.get('evidence_image')}",
            "vendor": _fv(r, "vendor"), "site": _fv(r, "site"), "city_raw": _fv(r, "city"),
            "city": normalise_place(_fv(r, "city"))["first"], "province": _fv(r, "province"),
            "invoice_no": _fv(r, "invoice_no"), "txn_date": dt.date.fromisoformat(d) if isinstance(d, str) else d,
            "txn_time": _fv(r, "time"), "fuel_type_raw": fuel_type,
            "fuel_category": FUEL_CATEGORY.get(str(fuel_type).upper(), "UNKNOWN") if fuel_type else "UNKNOWN",
            "litres": _fv(r, "litres"), "price_per_litre": _fv(r, "price_per_litre"), "total_cost": _fv(r, "total"),
            **taxes, "tax_total": round(sum(v for v in taxes.values() if v), 2) or None,
            "payment_method": _fv(r, "payment"), "unit_no": _fv(r, "unit_no"), "odometer": _fv(r, "odometer"),
            "doc_quality": r.get("doc_quality"), "reviewer_note": r.get("reviewer_note"),
            "ocr_fields_corrected_by_review": sum(1 for f in r["fields"].values() if f.get("extraction_error")),
            "record_confidence": rc, "confidence_band": band(rc),
        })
    return pd.DataFrame(rows)


def resolve_ambiguous_dates(trips: pd.DataFrame, fuel: pd.DataFrame, lineage) -> pd.DataFrame:
    """A text date like '03-06-2016' is ambiguous (3 June or 6 March). If a point-of-sale receipt
    (higher in the source hierarchy) in one of the trip's cities matches exactly one candidate, adopt it
    and log the decision; otherwise leave the date NULL and flag it."""
    log = []
    for i, t in trips[trips.trip_date_rule == "ambiguous_DMY_or_MDY"].iterrows():
        cands = [dt.date.fromisoformat(c) for c in t.trip_date_candidates.split(",") if c]
        cities = {t.origin_city, t.destination_city}
        hits = fuel[fuel.txn_date.isin(cands) & fuel.city.isin(cities)]
        conf, how = 0.85, "ambiguous->resolved_by_receipt"
        if hits.empty:                       # weaker: a receipt on exactly one candidate date, other city
            hits = fuel[fuel.txn_date.isin(cands)]
            conf, how = 0.70, "ambiguous->resolved_by_receipt_date_only"
        chosen = sorted(set(hits.txn_date))
        decision = {"trip_id": t.trip_id, "field": "trip_date", "source_ref": t.source_ref,
                    "values_in_conflict": f"raw '{t.trip_date_raw}' -> {', '.join(map(str, cands))}",
                    "evidence": ", ".join(f"{h.vendor} {h.city} {h.txn_date} ({h.source_ref})" for h in hits.itertuples()),
                    "rule": "SOURCE_RANK: pos_receipt(1) > driver_entry(3)"}
        if len(chosen) == 1:
            trips.at[i, "trip_date"] = chosen[0]
            trips.at[i, "trip_date_rule"] = how
            decision.update(chosen_value=str(chosen[0]), outcome=how.split("->")[1], confidence=conf)
            rc = min(0.99, t.record_confidence + TRIP_WEIGHTS["trip_date"] * conf / sum(TRIP_WEIGHTS.values()))
            trips.at[i, "record_confidence"] = round(rc, 3)
            trips.at[i, "confidence_band"] = band(rc)
        else:
            decision.update(chosen_value=None, outcome="unresolved - left NULL", confidence=None)
        log.append(decision)
        lineage.add("resolve_ambiguous_date", t.trip_id, [t.trip_date_raw], [decision.get("chosen_value")], decision)
    return pd.DataFrame(log)
