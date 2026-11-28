"""Data-quality rules. Issues are FLAGGED, never silently corrected.

Each flag row: record_id, record_type, rule_id, category, severity, field, observed, expected,
               explanation, issue_origin
issue_origin separates the two things auditors must not confuse:
  EXTRACTION  - our reading of the document may be wrong (OCR misread, low confidence, illegible)
  DOCUMENT    - the document itself says something inconsistent / implausible (a business anomaly)
  CONTEXT     - missing context (no vehicle ID, no matching record) - neither wrong nor proven fine
"""
from __future__ import annotations
import itertools
import pandas as pd

SEV_POINTS = {"HIGH": 3, "MEDIUM": 2, "LOW": 1, "INFO": 0}


class Flags:
    def __init__(self):
        self.rows = []

    def add(self, rid, rtype, rule, cat, sev, field, observed, expected, why, origin):
        self.rows.append(dict(record_id=rid, record_type=rtype, rule_id=rule, category=cat, severity=sev,
                              field=field, observed=None if _isnull(observed) else str(observed),
                              expected=None if _isnull(expected) else str(expected), explanation=why,
                              issue_origin=origin))

    def df(self):
        return pd.DataFrame(self.rows)


def _isnull(x):
    return x is None or (isinstance(x, float) and pd.isna(x)) or (x is pd.NaT) or x is pd.NA


def _t(x, missing="?") -> str:
    """Text for an explanation: a missing value prints as '?', never as 'nan' or 'None'."""
    return missing if _isnull(x) or str(x).strip() == "" else str(x)


def _known(x) -> bool:
    """True for a real value. Do not use `if x:` on row fields: a missing value is None on pandas 2.x but a
    (truthy) NaN on pandas 3.x, which made rules fire differently on Glue and on a laptop."""
    return not _isnull(x) and str(x).strip() != ""


OCR_SUSPECT = 0.80   # an arithmetic break involving a cell below this confidence is treated as a probable OCR error


def _origin(t):
    c = getattr(t, "numeric_min_confidence", None)
    return "EXTRACTION" if c is not None and not pd.isna(c) and c < OCR_SUSPECT else "DOCUMENT"


def _why(t, text):
    if _origin(t) == "EXTRACTION":
        return text + f" A number involved was read with low confidence ({t.numeric_min_confidence:.2f}) - probable OCR misread; verify against the image before treating as an anomaly."
    return text


def run_dq(trips: pd.DataFrame, tj: pd.DataFrame, fuel: pd.DataFrame, conflicts: pd.DataFrame,
           route_ref: pd.DataFrame, cfg: dict) -> pd.DataFrame:
    F = Flags()
    ref = {}
    for r in route_ref.itertuples():
        ref[(r.city_a, r.city_b)] = ref[(r.city_b, r.city_a)] = r.approx_road_km

    # ------------------------------------------------------------------ trips
    for t in trips.itertuples():
        T = "trip"
        if t.is_duplicate_scan:
            F.add(t.trip_id, T, "D1_DUPLICATE_PAGE", "DUPLICATE", "HIGH", "page", f"page {t.page}",
                  f"unique page (same rows as page {t.duplicate_of_page})",
                  f"Page {t.page} is a second scan of page {t.duplicate_of_page}. Counting both would double the "
                  "January km and fuel. Excluded from totals; kept for traceability.", "DOCUMENT")
            continue
        if _isnull(t.trip_date):
            sev = "MEDIUM"
            why = "Trip has no date, so it cannot be placed in a reporting quarter or matched to fuel purchases."
            if t.trip_date_rule == "ambiguous_DMY_or_MDY":
                why = f"Date '{_t(t.trip_date_raw)}' is ambiguous (day/month order) and no receipt resolved it."
            F.add(t.trip_id, T, "M1_MISSING_DATE", "MISSING", sev, "trip_date", t.trip_date_raw, "a date", why, "DOCUMENT")
        if str(t.trip_date_rule).startswith("ambiguous->resolved"):
            F.add(t.trip_id, T, "C1_AMBIGUOUS_DATE_RESOLVED", "CONFLICT", "INFO" if t.trip_date_rule.endswith("receipt") else "LOW", "trip_date", t.trip_date_raw,
                  str(t.trip_date), "Ambiguous text date resolved using a same-city fuel receipt (see conflict_log).", "CONTEXT")
        F.add(t.trip_id, T, "M3_NO_VEHICLE_ID", "MISSING", "INFO", "vehicle_id", None, "VIN / unit number",
              "No VIN or unit number on the log; IFTA records must identify the vehicle.", "CONTEXT")
        s, e, d = t.start_odometer, t.end_odometer, t.distance_km_reported
        if not any(_isnull(x) for x in (s, e, d)) and abs((e - s) - d) > 1:
            F.add(t.trip_id, T, "I1_ODOMETER_VS_DISTANCE", "INCONSISTENT_DISTANCE", "HIGH", "distance_km",
                  f"reported {d:.0f} km", f"end-start = {e - s:.0f} km",
                  _why(t, f"Odometer readings imply {e - s:.0f} km but {d:.0f} km was reported (difference {d - (e - s):+.0f} km)."), _origin(t))
        if t.end_odometer_is_formula:
            F.add(t.trip_id, T, "C2_DERIVED_ODOMETER", "CONFLICT", "MEDIUM", "end_odometer", t.end_odometer_formula,
                  "an observed odometer reading",
                  f"End odometer is a spreadsheet formula ({t.end_odometer_formula}) - calculated from the claimed distance, "
                  "not read from the vehicle. It cannot corroborate the distance.", "DOCUMENT")
        if not _isnull(d) and d > cfg["max_km_per_day"] and not _isnull(t.trip_date):
            F.add(t.trip_id, T, "I6_KM_PER_DAY", "INCONSISTENT_DISTANCE", "HIGH", "distance_km", f"{d:.0f} km in one day",
                  f"<= {cfg['max_km_per_day']} km/day",
                  f"{d:.0f} km recorded on a single date exceeds what one driver can legally drive in a day "
                  f"(~{cfg['max_km_per_day']} km).", "DOCUMENT")
        if t.place_text_corrected:
            F.add(t.trip_id, T, "E3_PLACE_NAME_CORRECTED", "EXTRACTION", "INFO", "origin/destination",
                  f"{_t(t.origin_raw)} -> {_t(t.destination_raw)}", f"{t.origin} -> {t.destination}",
                  "Place name normalised (spelling/abbreviation). Raw text retained.", "EXTRACTION")
        a, b = t.origin_city, t.destination_city
        if a and b and (a, b) in ref and not _isnull(d):
            exp = ref[(a, b)]; ratio = d / exp
            lo, hi = cfg["distance_ratio_band"]
            if (ratio < lo or ratio > hi) and abs(d - exp) > cfg["distance_abs_tolerance_km"]:
                F.add(t.trip_id, T, "I5_DISTANCE_VS_ROUTE", "INCONSISTENT_DISTANCE", "MEDIUM", "distance_km",
                      f"{d:.0f} km", f"~{exp} km (approx. road distance)",
                      f"Reported distance is {ratio:.1f}x the approximate road distance {a.title()} -> {b.title()}.", "DOCUMENT")
        if t.ocr_fields_corrected_by_review:
            F.add(t.trip_id, T, "E1_OCR_CORRECTED", "EXTRACTION", "INFO", "multiple", t.ocr_fields_corrected_by_review,
                  0, f"{t.ocr_fields_corrected_by_review} OCR value(s) differed from the human-reviewed value; reviewed value used.",
                  "EXTRACTION")
        if t.confidence_band == "LOW":
            F.add(t.trip_id, T, "E2_LOW_CONFIDENCE", "EXTRACTION", "MEDIUM", "record", t.record_confidence, ">= 0.60",
                  "Record extraction confidence is LOW - check against the source image before relying on it.", "EXTRACTION")
        if isinstance(t.reviewer_note, str) and "handwritten" in t.reviewer_note.lower():
            F.add(t.trip_id, T, "C5_HANDWRITTEN_ADDITION", "CONFLICT", "MEDIUM", "fuel", t.reviewer_note, "typed entry",
                  "A value on an otherwise typed log was added by hand - possible after-the-fact alteration.", "DOCUMENT")

    # jurisdiction split and route consistency (scanned log)
    scan = trips[(trips.source_system == "scanned_jurisdiction_log") & ~trips.is_duplicate_scan]
    for t in scan.itertuples():
        parts = tj[tj.trip_id == t.trip_id]
        km_sum = parts.km.sum()
        if not _isnull(t.distance_km_reported) and abs(km_sum - t.distance_km_reported) > 1:
            missing = parts.empty or (km_sum < t.distance_km_reported * 0.5)
            F.add(t.trip_id, "trip", "I2_JURISDICTION_SUM", "INCONSISTENT_DISTANCE", "HIGH", "jurisdiction_km",
                  f"sum of jurisdictions = {km_sum:.0f} km", f"total = {t.distance_km_reported:.0f} km",
                  _why(t, f"Jurisdiction km add up to {km_sum:.0f} but the trip total is {t.distance_km_reported:.0f} "
                          f"({km_sum - t.distance_km_reported:+.0f} km)." + (" A jurisdiction column appears to be blank." if missing else "")),
                  _origin(t))
        provs = set(filter(None, str(t.route_provinces).split(","))) if _known(t.route_provinces) else set()
        for p in parts.itertuples():
            if p.km > 0 and provs and p.jurisdiction not in provs:
                F.add(t.trip_id, "trip", "I7_JURISDICTION_NOT_ON_ROUTE", "INCONSISTENT_DISTANCE", "HIGH", f"{p.jurisdiction}_km",
                      f"{p.km:.0f} km in {p.jurisdiction}", f"route provinces {sorted(provs)}",
                      f"{p.km:.0f} km allocated to {p.jurisdiction}, but the logged route ({_t(t.origin_raw)} -> {_t(t.destination_raw)}) "
                      f"does not pass through {p.jurisdiction}.", _origin(t))
    # odometer chain & location continuity for the single-unit scanned log
    s2 = scan.sort_values("start_odometer")
    for prev, cur in zip(s2.itertuples(), s2.iloc[1:].itertuples()):
        gap = cur.start_odometer - prev.end_odometer
        if abs(gap) > 1:
            F.add(cur.trip_id, "trip", "I3_ODOMETER_GAP", "INCONSISTENT_DISTANCE", "HIGH" if gap < 0 else "MEDIUM",
                  "start_odometer", cur.start_odometer, prev.end_odometer,
                  _why(cur, f"Odometer {'overlaps' if gap < 0 else 'jumps'} by {gap:+.0f} km from the previous entry."), _origin(cur))
        if _known(prev.destination_city) and _known(cur.origin_city) and prev.destination_city != cur.origin_city and abs(gap) <= 1:
            F.add(cur.trip_id, "trip", "I4_LOCATION_DISCONTINUITY", "INCONSISTENT_DISTANCE", "LOW", "origin",
                  cur.origin_raw, f"previous destination {_t(prev.destination_raw)}",
                  f"Trip starts in {_t(cur.origin_raw)} but the previous trip ended in {_t(prev.destination_raw)}, "
                  "yet the odometer is continuous - the repositioning distance is not logged anywhere.", "DOCUMENT")
    # spreadsheet log: duplicated odometer readings and odometer chains
    s1 = trips[trips.source_system == "spreadsheet_log"]
    for a, b in itertools.combinations(s1.itertuples(), 2):
        if a.start_odometer == b.start_odometer and a.end_odometer == b.end_odometer:
            for x, y in ((a, b), (b, a)):
                F.add(x.trip_id, "trip", "D2_DUPLICATE_ODOMETER", "DUPLICATE", "HIGH", "start/end_odometer",
                      f"{x.start_odometer:.0f}-{x.end_odometer:.0f} on {_t(x.trip_date)}",
                      "unique odometer readings",
                      f"Identical odometer readings to another trip ({_t(y.origin_raw)} -> {_t(y.destination_raw)}, {_t(y.trip_date)}, "
                      f"{y.source_ref}). One vehicle cannot record the same odometer twice on different dates.", "DOCUMENT")
    s1s = s1.sort_values("start_odometer")
    for prev, cur in zip(s1s.itertuples(), s1s.iloc[1:].itertuples()):
        gap = cur.start_odometer - prev.end_odometer
        if cur.start_odometer == prev.start_odometer:
            continue  # exact duplicate - handled by D2
        if 1 < abs(gap) <= 1500:
            if gap < 0:
                F.add(cur.trip_id, "trip", "I3_ODOMETER_GAP", "INCONSISTENT_DISTANCE", "HIGH", "start_odometer",
                      cur.start_odometer, prev.end_odometer,
                      f"Odometer overlaps the previous leg ({_t(prev.origin_raw)}->{_t(prev.destination_raw)}) by {-gap:.0f} km.", "DOCUMENT")
            else:
                F.add(cur.trip_id, "trip", "I3_ODOMETER_GAP", "INCONSISTENT_DISTANCE", "MEDIUM", "start_odometer",
                      cur.start_odometer, prev.end_odometer,
                      f"{gap:.0f} km between the end of {_t(prev.origin_raw)}->{_t(prev.destination_raw)} and the start of this trip "
                      "is not logged (same odometer series).", "DOCUMENT")

    # ------------------------------------------------------------------ fuel
    sig = fuel.dropna(subset=["litres", "total_cost"]).groupby(["litres", "price_per_litre", "total_cost"])
    for _, g in sig:
        if len(g) > 1:
            for x in g.itertuples():
                others = [f"{_t(o.vendor)} {_t(o.city_raw)} {_t(o.txn_date)} ({o.source_ref})" for o in g.itertuples() if o.fuel_txn_id != x.fuel_txn_id]
                F.add(x.fuel_txn_id, "fuel", "D3_DUPLICATE_RECEIPT_SIGNATURE", "DUPLICATE", "HIGH", "litres/price/total",
                      f"{x.litres} L @ {x.price_per_litre} = {x.total_cost}", "unique transaction",
                      f"Same litres, unit price and total as {'; '.join(others)} - different date/location. "
                      "Probability of a coincidental exact match is very low; possible re-used or altered receipt.", "DOCUMENT")
    for x in fuel.itertuples():
        T = "fuel"
        for f in ("txn_date", "litres", "province"):
            if _isnull(getattr(x, f)):
                F.add(x.fuel_txn_id, T, "M2_MISSING_FUEL_FIELD", "MISSING", "HIGH" if f != "province" else "MEDIUM", f, None,
                      "a value", f"Receipt has no readable {f}; it cannot support an IFTA fuel credit.", "EXTRACTION" if x.confidence_band == "LOW" else "DOCUMENT")
        if _isnull(x.total_cost) and not _isnull(x.litres):
            F.add(x.fuel_txn_id, T, "M2_MISSING_FUEL_FIELD", "MISSING", "LOW", "total_cost", None, "a value",
                  "Cardlock receipt with no price/total - tax paid cannot be verified from this document.", "DOCUMENT")
        if not any(_isnull(v) for v in (x.litres, x.price_per_litre, x.total_cost)):
            calc = x.litres * x.price_per_litre
            tol = cfg["receipt_arithmetic_tolerance"]
            ok_incl = abs(calc - x.total_cost) / x.total_cost <= tol                       # price includes tax
            ok_excl = not _isnull(x.tax_gst) and abs(calc + x.tax_gst - x.total_cost) / x.total_cost <= tol  # price + GST
            if not (ok_incl or ok_excl):
                F.add(x.fuel_txn_id, T, "F1_RECEIPT_ARITHMETIC", "CONFLICT", "HIGH", "total_cost", x.total_cost, round(calc, 2),
                      "Litres x price does not equal the total printed.", "DOCUMENT")
        if x.fuel_category == "GASOLINE":
            F.add(x.fuel_txn_id, T, "F2_FUEL_TYPE_NOT_DIESEL", "IMPLAUSIBLE_FUEL", "MEDIUM", "fuel_type", x.fuel_type_raw, "diesel",
                  f"{_t(x.fuel_type_raw)} gasoline ({x.litres if not _isnull(x.litres) else 'litres not shown'}{' L' if not _isnull(x.litres) else ''}) - consistent with a light vehicle, not an IFTA-qualified "
                  "diesel truck. Personal-use fuel must not be claimed.", "DOCUMENT")
        if not _isnull(x.litres) and x.litres > cfg["max_single_fill_litres"]:
            F.add(x.fuel_txn_id, T, "F3_FILL_EXCEEDS_TANK", "IMPLAUSIBLE_FUEL", "HIGH", "litres", x.litres,
                  f"<= {cfg['max_single_fill_litres']}", "Single fill larger than a tractor's tank capacity.", "DOCUMENT")
        if x.confidence_band == "LOW":
            F.add(x.fuel_txn_id, T, "E2_LOW_CONFIDENCE", "EXTRACTION", "MEDIUM", "record", x.record_confidence, ">= 0.60",
                  "Receipt is largely illegible - values below the confidence threshold.", "EXTRACTION")
        if x.ocr_fields_corrected_by_review:
            F.add(x.fuel_txn_id, T, "E1_OCR_CORRECTED", "EXTRACTION", "INFO", "multiple", x.ocr_fields_corrected_by_review, 0,
                  f"{x.ocr_fields_corrected_by_review} OCR value(s) corrected by human review.", "EXTRACTION")
        note = (x.reviewer_note or "").lower()
        if "duplicate" in note:
            F.add(x.fuel_txn_id, T, "D4_PRINTED_DUPLICATE", "DUPLICATE", "LOW", "document", "*** DUPLICATE ***", "original",
                  "Receipt is a reprinted duplicate copy; confirm the original was not also claimed.", "DOCUMENT")
        if any(k in note for k in ("irregular", "sshell", "steet")):
            F.add(x.fuel_txn_id, T, "C6_DOCUMENT_IRREGULARITIES", "CONFLICT", "HIGH", "document", x.vendor, "consistent vendor details",
                  "Vendor name, street, city, unit of measure, phone area code and postal code contain errors that genuine "
                  "point-of-sale printers do not make; document is digitally typeset rather than a photo/scan.", "DOCUMENT")
    return F.df()
