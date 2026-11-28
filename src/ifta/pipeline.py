"""End-to-end pipeline:  raw -> bronze (extraction JSON) -> silver (curated tables) -> gold (features, scores).

Local run (no AWS needed):
    python -m ifta.pipeline --root .                # uses Tesseract, caches OCR in lake/bronze
In AWS the extractor Lambda runs the same Tesseract code (ifta.local_ocr) and writes the OCR JSON and
page images to s3://<lake>/bronze/; the Glue Python-shell job (aws/glue/curate_job.py) downloads them and
runs this pipeline with --ocr-source precomputed (reads that output, never runs OCR itself).
--ocr-source textract reads Amazon Textract JSON from lake/bronze/textract/ instead.
"""
from __future__ import annotations
import argparse, json, re, shutil, sys, datetime as dt
from pathlib import Path

import pandas as pd
import yaml
from PIL import Image

from . import __version__
from .lineage import LineageLog, now_utc, sha256_file
from .ingest import register, explode_docx, explode_pdf
from .extract import extract_xlsx_log, extract_scanned_log, extract_receipt, detect_duplicate_pages, _ocr_data_rows
from .curate import fields_long, build_trips, build_fuel, resolve_ambiguous_dates
from .dq import run_dq
from .features import link_fuel_to_trips, trip_features, jurisdiction_month, trends, LINKED_MATCH_TYPES, VEHICLE_VERIFIED_MATCH_TYPES
from .anomaly import stat_flags, isolation_forest, score


def _json_default(o):
    if isinstance(o, (dt.date, dt.datetime)):
        return o.isoformat()
    return str(o)


def _write(df: pd.DataFrame, path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    out = df.copy()
    for c in out.columns:
        if out[c].dtype == object:
            out[c] = out[c].map(lambda v: None if v is None or (isinstance(v, float) and pd.isna(v)) else
                                (v.isoformat() if isinstance(v, (dt.date, dt.datetime)) else str(v)))
    out.to_parquet(path.with_suffix(".parquet"), index=False)
    out.to_csv(path.with_suffix(".csv"), index=False)


def _ocr_cached(cache: Path, fn, *args):
    if cache.exists():
        return json.loads(cache.read_text())
    if fn is None:      # precomputed mode: OCR must already have been run (by the extractor Lambda)
        raise FileNotFoundError(f"{cache} not found - precomputed OCR output is missing; "
                                "run the extraction workflow for this document first")
    res = fn(*args)
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps(res, default=_json_default, indent=1))
    return res


def _precomputed_pages(pdf: Path, pages_dir: Path) -> list[dict]:
    """Page images already split out of the PDF (by the extractor Lambda), same shape as explode_pdf()."""
    files = sorted(pages_dir.glob(f"{pdf.stem}__page*.jpg"))
    if not files:
        raise FileNotFoundError(f"no page images for {pdf.name} under {pages_dir} - run the extraction workflow first")
    return [{"parent_file": pdf.name, "source_ref": f"page {i}", "position": i,
             "child_path": str(f), "child_sha256": sha256_file(f)} for i, f in enumerate(files, start=1)]


def _doc_quality(path) -> float:
    w, h = Image.open(path).size
    short = min(w, h)
    return 0.85 if short < 250 else (0.92 if short < 400 else 1.0)


def _align_review(pages_ocr, review_df):
    """Map each OCR'd data row to the reviewed row on the same page by start odometer (fallback: order)."""
    out = {}
    for pj in pages_ocr:
        p = pj["page"]
        rv = review_df[review_df.page == p].sort_values("row")
        if rv.empty:
            continue
        ocr_rows = _ocr_data_rows(pj)
        used = set()
        for idx, (_, cells) in enumerate(ocr_rows, start=1):
            txt = cells["start_km"]["text"] or ""
            match = None
            for r in rv.itertuples():
                if r.row in used:
                    continue
                s = str(int(r.start_km))
                if txt == s or (len(txt) == len(s) and sum(a != b for a, b in zip(txt, s)) <= 1):
                    match = r; break
            if match is None and idx <= len(rv):
                cand = rv.iloc[idx - 1]
                match = cand if cand.row not in used else None
            if match is not None:
                used.add(match.row if hasattr(match, "row") else match["row"])
                out[(p, idx)] = {k: (None if pd.isna(v) else v) for k, v in
                                 (match._asdict() if hasattr(match, "_asdict") else match.to_dict()).items()}
                out[(p, idx)]["date"] = out[(p, idx)].get("date")
    return out


def _handwritten(review_df):
    hw = set()
    for r in review_df.itertuples():
        note = str(r.reviewer_note or "").lower()
        if "handwritten" in note:
            for j in ("ab", "bc"):
                if f"{j} fuel" in note:
                    hw.add((r.page, r.row, f"{j}_fuel_l"))
    return hw



def _is_true(v) -> bool:
    """True only for a real True. Nullable-boolean columns yield numpy.bool_ or pd.NA, so `v is True` fails."""
    return bool(pd.notna(v) and bool(v))


def receipt_ratio_flags(tf: pd.DataFrame, cfg: dict) -> list[dict]:
    """F4: receipt litres vs trip km outside the plausible band. Adds risk points (DOCUMENT / MEDIUM) ONLY when every
    linked receipt has a confirmed vehicle; on a city+date link it is review context (CONTEXT / INFO, 0 points)
    because the receipt may belong to another vehicle or trip."""
    lo, hi = cfg["heavy_truck_l_per_100km"]
    out_of_band = tf.receipt_l_per_100km.notna() & ((tf.receipt_l_per_100km < lo) | (tf.receipt_l_per_100km > hi))
    rows = []
    for t in tf[out_of_band & (tf.distance_km_reported >= cfg["long_trip_km"])].itertuples():
        verified = _is_true(t.receipt_vehicle_verified)
        rows.append(dict(record_id=t.trip_id, record_type="trip", rule_id="F4_TRIP_FUEL_RATIO",
                         category="IMPLAUSIBLE_FUEL", severity="MEDIUM" if verified else "INFO",
                         field="receipt_l_per_100km", observed=f"{t.receipt_l_per_100km:.1f} L/100 km",
                         expected=f"{lo}-{hi} L/100 km", issue_origin="DOCUMENT" if verified else "CONTEXT",
                         explanation=("" if verified else "REVIEW CONTEXT (receipt link not vehicle-verified, no risk points): ")
                                     + f"Receipts linked to the trip cover {t.receipt_litres:.0f} L for "
                                     f"{t.distance_km_reported:.0f} km ({t.receipt_l_per_100km:.1f} L/100 km) - "
                                     f"outside the {lo}-{hi} L/100 km band, so fuel and distance evidence do not support each other."))
    return rows


def run(root: Path, ocr_source: str = "tesseract", use_review: bool = True, log=print, lake_name: str = "lake") -> dict:
    raw, lake = root / "data" / "raw", root / lake_name
    cfg = yaml.safe_load((root / "data/reference/business_thresholds.yaml").read_text())
    cfg["benchmark_l_per_100km"] = cfg.get("benchmark_l_per_100km", 40)
    L = LineageLog()
    review_files = [root / "data/reviewed" / n for n in ("distance_log_2_review.csv", "fuel_invoices_review.json")]
    if use_review and not all(p.exists() for p in review_files):     # same as the Glue job's HUMAN_REVIEW=auto
        log("review files not found in data/reviewed/ -> running on machine extraction only")
        use_review = False
    log(f"run_id={L.run_id}  pipeline v{__version__}  ocr={ocr_source}  human_review={'on' if use_review else 'off'}")

    # 1) ingest -------------------------------------------------------------------------------
    manifest = register(raw)
    (lake / "raw").mkdir(parents=True, exist_ok=True)
    for m in manifest:
        shutil.copy2(raw / m["source_file"], lake / "raw" / m["source_file"])
        L.add("ingest", None, [m["source_file"]], [f"raw/{m['source_file']}"], {"sha256": m["source_sha256"]})
    by_type = {m["doc_type"]: m for m in manifest}
    receipts_m, scan_m, xlsx_m = by_type["fuel_receipt_bundle"], by_type["scanned_distance_log"], by_type["spreadsheet_distance_log"]
    children_r = explode_docx(raw / receipts_m["source_file"], lake / "bronze/children/receipts")
    # scanned PDF: split locally for Tesseract; precomputed mode reuses the pages the extractor Lambda split out;
    # in Textract mode the PDF is sent whole to StartDocumentAnalysis
    if ocr_source == "tesseract":
        children_p = explode_pdf(raw / scan_m["source_file"], lake / "bronze/children/log_pages")
    elif ocr_source == "precomputed":
        children_p = _precomputed_pages(raw / scan_m["source_file"], lake / "bronze/children/log_pages")
    else:
        children_p = []
    for c in children_r + children_p:
        # lake-relative path (like "raw/..." above): portable, and no machine-specific absolute path in lineage
        child = Path(c["child_path"])
        child_rel = child.relative_to(lake).as_posix() if child.is_relative_to(lake) else child.name
        L.add("explode_container", None, [c["parent_file"]], [child_rel], {"source_ref": c["source_ref"], "sha256": c["child_sha256"]})
    log(f"ingested {len(manifest)} files -> {len(children_r)} receipt images, {len(children_p) or 'n/a (Textract)'} log pages")

    # 2) extract (bronze) --------------------------------------------------------------------
    if ocr_source in ("tesseract", "precomputed"):
        if ocr_source == "tesseract":
            from .local_ocr import ocr_table_page, ocr_receipt
        else:               # read the Lambda's OCR output; OpenCV/Tesseract are not needed (or installed) in Glue
            ocr_table_page = ocr_receipt = None
        pages_ocr = [_ocr_cached(lake / f"bronze/ocr/log_page{c['position']:02d}.json", ocr_table_page, c["child_path"], c["position"])
                     for c in children_p]
        rec_ocr = [_ocr_cached(lake / f"bronze/ocr/receipt{c['position']:02d}.json", ocr_receipt, c["child_path"]) for c in children_r]
    else:   # textract JSON produced in AWS and synced to lake/bronze/textract/
        from .textract_adapter import expense_to_lines, tables_to_grids
        tdir = lake / "bronze/textract"
        pages_ocr = tables_to_grids([json.loads(p.read_text()) for p in sorted((tdir / "log").glob("*.json"))])
        rec_ocr = [expense_to_lines(json.loads((tdir / f"receipts/{Path(c['child_path']).stem}.json").read_text())) for c in children_r]
    log("OCR / extraction outputs ready (bronze)")

    review_dir = root / "data/reviewed"
    log_review = pd.read_csv(review_dir / "distance_log_2_review.csv") if use_review else pd.DataFrame(columns=["page", "row", "reviewer_note"])
    rcpt_review = json.loads((review_dir / "fuel_invoices_review.json").read_text()) if use_review else {}

    xlsx_recs, xlsx_raw = extract_xlsx_log(raw / xlsx_m["source_file"], xlsx_m["source_file"], xlsx_m["source_sha256"])
    (lake / "bronze/xlsx").mkdir(parents=True, exist_ok=True)
    (lake / "bronze/xlsx" / f"{xlsx_m['source_file']}.json").write_text(json.dumps(xlsx_raw, indent=1))
    dup_pages = detect_duplicate_pages(pages_ocr)
    review_rows = _align_review(pages_ocr, log_review) if use_review else {}
    scan_recs = extract_scanned_log(pages_ocr, scan_m["source_file"], scan_m["source_sha256"], review_rows,
                                    _handwritten(log_review) if use_review else set())
    receipt_recs = []
    for c, o in zip(children_r, rec_ocr):
        rv = rcpt_review.get(c["source_ref"]) if use_review else None
        receipt_recs += extract_receipt(o, c, receipts_m["source_sha256"], rv, _doc_quality(c["child_path"]))
    for r in xlsx_recs + scan_recs + receipt_recs:
        L.add("extract", r["record_id"], [r["source_file"], r["source_ref"]], [r["extraction_id"]], {"engine": r["engine"]})
    log(f"extracted {len(xlsx_recs)} spreadsheet trips, {len(scan_recs)} scanned trips, {len(receipt_recs)} fuel records; "
        f"duplicate pages: {dup_pages}")

    # 3) curate (silver) ---------------------------------------------------------------------
    fl = fields_long(xlsx_recs + scan_recs + receipt_recs)
    trips, tj = build_trips(xlsx_recs, scan_recs, dup_pages)
    fuel = build_fuel(receipt_recs)
    conflicts = resolve_ambiguous_dates(trips, fuel, L)
    for t in trips.itertuples():
        L.add("curate_trip", t.trip_id, [t.extraction_id], ["silver/trips"], {"confidence": t.record_confidence})
    for f in fuel.itertuples():
        L.add("curate_fuel", f.fuel_txn_id, [f.extraction_id], ["silver/fuel_purchases"], {"confidence": f.record_confidence})

    route_ref = pd.read_csv(root / "data/reference/route_distances.csv")
    flags = run_dq(trips, tj, fuel, conflicts, route_ref, cfg)
    log(f"DQ: {len(flags)} flags across {flags.record_id.nunique()} records")

    # 4) features & scoring (gold) -----------------------------------------------------------
    links = link_fuel_to_trips(trips, fuel, cfg["fuel_match_window_days"])
    tf = trip_features(trips, tj, fuel, links, cfg)
    for t in tf[tf.long_trip_without_nearby_fuel].itertuples():
        flags.loc[len(flags)] = dict(record_id=t.trip_id, record_type="trip", rule_id="F5_LONG_TRIP_NO_FUEL",
                                     category="IMPLAUSIBLE_FUEL", severity="MEDIUM", field="fuel",
                                     observed=f"{t.distance_km_reported:.0f} km, 0 receipts within +/-{cfg['fuel_match_window_days']} day",
                                     expected="a fuel purchase", issue_origin="CONTEXT",
                                     explanation=f"{t.distance_km_reported:.0f} km trip with no fuel purchase submitted nearby - fuel "
                                                 "for this distance is either unclaimed or claimed elsewhere.")
    for row in receipt_ratio_flags(tf, cfg):
        flags.loc[len(flags)] = row
    for x in links[links.match_type == "AMBIGUOUS"].itertuples():
        fr = fuel.set_index("fuel_txn_id").loc[x.fuel_txn_id]
        flags.loc[len(flags)] = dict(record_id=x.fuel_txn_id, record_type="fuel", rule_id="L1_AMBIGUOUS_RECEIPT_LINK",
                                     category="CONFLICT", severity="INFO", field="trip_id",
                                     observed=f"{x.n_candidates} equally good trips: {x.candidate_trip_ids}",
                                     expected="exactly one trip (unit no. or fuel-card identity)", issue_origin="CONTEXT",
                                     explanation=f"Receipt {fr.vendor} {fr.city_raw} {fr.txn_date} fits {x.n_candidates} trips equally well "
                                                 "and carries no unit number, so it is NOT attributed to any of them. Confirm the vehicle "
                                                 "from the fuel-card statement before using it as trip evidence.")
    for x in links[links.match_type.isin(["NO_TRIP_IN_WINDOW", "VEHICLE_MISMATCH_ONLY"])].itertuples():
        fr = fuel.set_index("fuel_txn_id").loc[x.fuel_txn_id]
        flags.loc[len(flags)] = dict(record_id=x.fuel_txn_id, record_type="fuel", rule_id="F6_FUEL_WITHOUT_TRIP",
                                     category="IMPLAUSIBLE_FUEL", severity="MEDIUM", field="txn_date",
                                     observed=str(fr.txn_date), expected="a logged trip within +/-1 day", issue_origin="CONTEXT",
                                     explanation=f"{fr.litres} L purchased in {fr.city_raw} on {fr.txn_date} but no trip is logged around "
                                                 "that date - fuel claimed without supporting distance.")
    # X1 cross-evidence: a trip and its matched receipt BOTH show duplicate indicators -> stronger together
    dup_ids = set(flags[flags.category == "DUPLICATE"].record_id)
    # Scored only for vehicle-verified links; a city+date pairing is shown as review context (INFO, 0 points).
    pairs = links[links.match_type.isin(LINKED_MATCH_TYPES) & links.trip_id.isin(dup_ids) & links.fuel_txn_id.isin(dup_ids)]
    pair_dates = trips.set_index("trip_id").trip_date
    earliest = pair_dates[pairs.trip_id].min() if len(pairs) else None
    for x in pairs.itertuples():
        if True:
            later = pair_dates[x.trip_id] != earliest     # the later pair is the likelier re-use
            verified = x.match_type in VEHICLE_VERIFIED_MATCH_TYPES
            for rid, rt in ((x.trip_id, "trip"), (x.fuel_txn_id, "fuel")):
                flags.loc[len(flags)] = dict(record_id=rid, record_type=rt, rule_id="X1_LINKED_DUPLICATE_EVIDENCE",
                                             category="DUPLICATE", field="trip+receipt",
                                             severity=("HIGH" if later else "MEDIUM") if verified else "INFO",
                                             observed=f"trip {x.trip_id} <-> receipt {x.fuel_txn_id} ({x.match_type})",
                                             expected="independent evidence",
                                             issue_origin="DOCUMENT" if verified else "CONTEXT",
                                             explanation=("" if verified else f"REVIEW CONTEXT ({x.match_type} link, vehicle not verified, "
                                                          "no risk points): ")
                                                         + ("This trip and its matching receipt BOTH repeat another trip+receipt pair "
                                                          "(same odometer readings, same litres/price/total). "
                                                          + ("This is the LATER pair - the likelier re-use of the earlier evidence."
                                                             if later else "This is the EARLIER pair - likely the original that was re-used.")))
    sf = stat_flags(tf)
    flags = pd.concat([flags, sf], ignore_index=True)
    ifo = isolation_forest(tf)
    scores = score(tf, fuel, flags, ifo)
    jm = jurisdiction_month(tf, cfg["benchmark_l_per_100km"], links, fuel)
    tr = trends(tf)
    log(f"scored {len(scores)} records: " + ", ".join(f"{k}={v}" for k, v in scores.risk_tier.value_counts().items()))

    # 5) write layers --------------------------------------------------------------------------
    S, G = lake / "silver", lake / "gold"
    _write(pd.DataFrame(manifest), lake / "raw/_manifest")
    _write(fl, S / "extraction_fields"); _write(trips, S / "trips"); _write(tj, S / "trip_jurisdiction")
    _write(fuel, S / "fuel_purchases"); _write(conflicts, S / "conflict_log"); _write(flags, S / "dq_flags")
    _write(links, S / "fuel_trip_links")
    _write(tf, G / "trip_features"); _write(jm, G / "jurisdiction_month"); _write(scores, G / "risk_scores")
    for k, v in tr.items():
        _write(v, G / f"trend_{k}")
    _write(pd.DataFrame(L.events), lake / "lineage/lineage_events")

    s2 = tf[tf.source_system == "scanned_jurisdiction_log"]
    summary = {
        "run_id": L.run_id, "pipeline_version": __version__, "finished_utc": now_utc(), "ocr_source": ocr_source,
        "human_review": use_review,
        "records": {"trips": int(len(trips)), "trips_excl_duplicate_scan": int((~trips.is_duplicate_scan).sum()),
                    "fuel_records": int(len(fuel)), "fields": int(len(fl))},
        "ocr_vs_review": {
            "fields_with_machine_and_review_value": int((fl.review_value.notna() & fl.machine_value.notna()).sum()),
            "numeric_cells_scanned_log_agreement": None},
        "dq_flags_by_category": flags[flags.severity != "INFO"].groupby("category").size().to_dict(),
        "dq_flags_by_origin": flags[flags.severity != "INFO"].groupby("issue_origin").size().to_dict(),
        "risk_tiers": scores.risk_tier.value_counts().to_dict(),
        "fuel_trip_links": {"by_match_type": links.match_type.value_counts().to_dict(),
                            "linked": int(links.match_type.isin(LINKED_MATCH_TYPES).sum()),
                            "vehicle_identity_confirmed": int((links.vehicle_check == "MATCH").sum()),
                            "linked_receipts_missing_litres": int(links[links.trip_id.notna()].merge(fuel, on="fuel_txn_id").litres.isna().sum()),
                            "linked_receipts_missing_cost": int(links[links.trip_id.notna()].merge(fuel, on="fuel_txn_id").total_cost.isna().sum())},
        "confidence_bands": {"trips": trips.confidence_band.value_counts().to_dict(), "fuel": fuel.confidence_band.value_counts().to_dict()},
        "scanned_log": {"km": float(s2.distance_km_reported.sum()), "logged_fuel_l": float(s2.logged_fuel_litres.sum()),
                        "l_per_100km": round(float(s2.logged_fuel_litres.sum() / s2.distance_km_reported.sum() * 100), 2),
                        "receipt_supported_l": (None if (s2.receipt_litres_missing_count > 0).any()
                                                else float(s2.receipt_litres.fillna(0).sum())),
                        "logged_l_without_matching_receipt": float(s2.logged_fuel_without_receipt_l.sum()),
                        "bc_km_share": round(float(s2.km_bc.sum() / s2.distance_km_reported.sum()), 3),
                        "bc_fuel_share": round(float(s2.fuel_litres_bc.sum() / s2.logged_fuel_litres.sum()), 3),
                        "excess_l_vs_benchmark_sensitivity": round(float(s2.logged_fuel_litres.sum() - s2.distance_km_reported.sum() * cfg["benchmark_l_per_100km"] / 100)),
                        "benchmark_l_per_100km": cfg["benchmark_l_per_100km"],
                        "duplicate_scan_rows_excluded": int(trips.is_duplicate_scan.sum())},
    }
    scan_fields = fl[(fl.source_file == scan_m["source_file"]) & fl.review_value.notna() & fl.machine_value.notna()]
    num = scan_fields[scan_fields.field.isin(["start_km", "end_km", "total_km", "ab_km", "bc_km", "ab_fuel_l", "bc_fuel_l"])]
    if len(num):
        summary["ocr_vs_review"]["numeric_cells_scanned_log_agreement"] = round(float((~num.extraction_error).mean()), 3)
        summary["ocr_vs_review"]["numeric_cells_compared"] = int(len(num))
    rf = fl[(fl.record_type == "fuel_purchase") & fl.review_value.notna()]
    if len(rf):
        summary["ocr_vs_review"]["receipt_fields_machine_correct"] = round(float((rf.value_source == "machine_confirmed_by_review").mean()), 3)
        summary["ocr_vs_review"]["receipt_fields_compared"] = int(len(rf))
    (lake / "gold").mkdir(parents=True, exist_ok=True)
    (lake / "gold/run_summary.json").write_text(json.dumps(summary, indent=2, default=_json_default))
    log(json.dumps(summary, indent=2, default=_json_default))
    return summary


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--root", default=".", type=Path)
    ap.add_argument("--ocr-source", choices=["tesseract", "precomputed", "textract"], default="tesseract",
                    help="tesseract: run OCR locally (cached in <lake>/bronze/ocr); precomputed: only read existing "
                         "<lake>/bronze/ocr + page images (as written by the AWS extractor Lambda); textract: read Textract JSON")
    ap.add_argument("--no-review", action="store_true", help="machine extraction only (shows raw OCR confidence)")
    ap.add_argument("--lake", default="lake", help="output folder name under --root (local stand-in for the S3 data lake)")
    a = ap.parse_args(argv)
    run(a.root.resolve(), a.ocr_source, not a.no_review, lake_name=a.lake)


if __name__ == "__main__":
    sys.exit(main())
