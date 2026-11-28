"""Unit tests for the logic auditors rely on. Run:  PYTHONPATH=src python -m pytest -q tests"""
import sys, pathlib, datetime as dt
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))
import pandas as pd
from ifta.extract import parse_date_text, infer_document_date_order, parse_receipt_lines
from ifta.confidence import score_field, record_confidence, band
from ifta.places import normalise_place


def test_ambiguous_dates_are_not_guessed():
    r = parse_date_text("03-06-2016")
    assert r["value"] is None and r["rule"] == "ambiguous_DMY_or_MDY" and len(r["candidates"]) == 2


def test_unambiguous_and_document_order():
    assert parse_date_text("13/1/22")["value"] == dt.date(2022, 1, 13)
    assert infer_document_date_order(["13/1/22", "02/5/22", "28/2/22"]) == "DMY"
    assert parse_date_text("02/5/22", "DMY")["value"] == dt.date(2022, 5, 2)
    assert parse_date_text("Jan 7 2023")["value"] == dt.date(2023, 1, 7)


def test_confidence_review_override_is_flagged_as_extraction_error():
    s = score_field(source_kind="ocr", machine_value=1950, machine_conf=73, review_present=True, review_value=1050)
    assert s["final_value"] == 1050 and s["extraction_error"] and s["value_source"] == "human_review_override"
    s = score_field(source_kind="ocr", machine_value=1050, machine_conf=73, review_present=True, review_value=1050)
    assert s["field_confidence"] >= 0.97 and not s["extraction_error"]


def test_record_confidence_missing_critical_field_lowers_band():
    full = record_confidence({"a": 0.98, "b": 0.98}, {"a": 1, "b": 1})
    missing = record_confidence({"a": 0.98, "b": None}, {"a": 1, "b": 1})
    assert band(full) == "HIGH" and band(missing) == "LOW"


def test_place_corrections_are_recorded():
    p = normalise_place("Lankey ")
    assert p["first"] == "langley" and p["corrected"]
    assert normalise_place("Clairmont to FSJ, BC")["waypoints"] == ["clairmont", "fort st. john"]


def test_receipt_parser():
    lines = [{"text": "LITRES L 46.445", "confidence": 90}, {"text": "PRICE/L $ 0.879", "confidence": 88},
             {"text": "TOTAL OWED $ 40.83", "confidence": 91}, {"text": "2016-03-16 09:56", "confidence": 95}]
    f = parse_receipt_lines(lines)
    assert f["litres"][0] == 46.445 and f["price_per_litre"][0] == 0.879 and f["total"][0] == 40.83


def test_pipeline_outputs_exist_and_reconcile():
    root = pathlib.Path(__file__).resolve().parents[1] / "lake"
    if not (root / "gold/trip_features.parquet").exists():
        return
    tf = pd.read_parquet(root / "gold/trip_features.parquet")
    s2 = tf[tf.source_system == "scanned_jurisdiction_log"]
    assert len(s2) == 117                                   # duplicate January page excluded
    assert s2.distance_km_reported.sum() == s2.end_odometer.max() - s2.start_odometer.min()   # continuous odometer
