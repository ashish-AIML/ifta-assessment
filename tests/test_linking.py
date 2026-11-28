"""Fuel <-> trip linking must not guess a vehicle, and unknown receipt amounts must stay NULL."""
import sys, pathlib, datetime as dt
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))
import numpy as np
import pandas as pd
from ifta.features import link_fuel_to_trips, trip_features

D = dt.date(2022, 3, 1)
CFG = {"long_trip_km": 400}


def _trips(*rows):
    base = dict(is_duplicate_scan=False, trip_date=D, origin="calgary", destination="edmonton",
                source_system="spreadsheet_log", start_odometer=0.0, end_odometer=300.0, distance_km_reported=300.0)
    return pd.DataFrame([{**base, **r} for r in rows])


def _fuel(**kw):
    base = dict(fuel_txn_id="f1", txn_date=D, city="edmonton", unit_no=None, litres=200.0, total_cost=300.0,
                fuel_category="DIESEL", province="AB")
    return pd.DataFrame([{**base, **kw}])


def test_two_trucks_same_date_and_route_is_ambiguous_not_strong():
    trips = _trips({"trip_id": "t1", "vehicle_id": "TRUCK-1"}, {"trip_id": "t2", "vehicle_id": "TRUCK-2"})
    lk = link_fuel_to_trips(trips, _fuel()).iloc[0]
    assert lk.match_type == "AMBIGUOUS" and lk.trip_id is None and lk.n_candidates == 2
    assert set(lk.candidate_trip_ids.split(",")) == {"t1", "t2"}


def test_unit_number_picks_the_right_truck_and_excludes_the_other():
    trips = _trips({"trip_id": "t1", "vehicle_id": "TRUCK-1"}, {"trip_id": "t2", "vehicle_id": "TRUCK-2"})
    lk = link_fuel_to_trips(trips, _fuel(unit_no="truck-2")).iloc[0]
    assert lk.trip_id == "t2" and lk.match_type == "STRONG" and lk.vehicle_check == "MATCH"
    assert lk.excluded_vehicle_mismatch == 1


def test_known_vehicle_mismatch_is_never_linked():
    trips = _trips({"trip_id": "t1", "vehicle_id": "TRUCK-1"})
    lk = link_fuel_to_trips(trips, _fuel(unit_no="TRUCK-9")).iloc[0]
    assert lk.trip_id is None and lk.match_type == "VEHICLE_MISMATCH_ONLY"


def test_single_candidate_without_identity_is_city_date_not_strong():
    lk = link_fuel_to_trips(_trips({"trip_id": "t1", "vehicle_id": "LOG1-UNIDENTIFIED"}), _fuel()).iloc[0]
    assert lk.trip_id == "t1" and lk.match_type == "CITY_DATE" and lk.vehicle_check == "UNVERIFIED"


def test_missing_receipt_amounts_stay_null_in_gold():
    trips = _trips({"trip_id": "t1", "vehicle_id": "LOG1-UNIDENTIFIED"})
    fuel = _fuel(litres=np.nan, total_cost=np.nan)
    links = link_fuel_to_trips(trips, fuel)
    tj = pd.DataFrame([{"trip_id": "other", "jurisdiction": "AB", "km": 0.0, "fuel_litres": 0.0, "is_duplicate_scan": False}])
    tf = trip_features(trips, tj, fuel, links, CFG).iloc[0]
    assert tf.receipt_count == 1 and pd.isna(tf.receipt_litres) and pd.isna(tf.receipt_cost)
    assert tf.receipt_litres_missing_count == 1 and tf.receipt_cost_missing_count == 1


def test_pipeline_placeholder_ids_never_reject_a_plausible_match():
    # LOG2-UNIT is assigned by the pipeline, so a receipt unit number cannot contradict it
    trips = _trips({"trip_id": "t1", "vehicle_id": "LOG2-UNIT"})
    lk = link_fuel_to_trips(trips, _fuel(unit_no="TRUCK-7")).iloc[0]
    assert lk.trip_id == "t1" and lk.match_type == "CITY_DATE" and lk.vehicle_check == "UNVERIFIED"
    trips = _trips({"trip_id": "t1", "vehicle_id": "LOG1-UNIDENTIFIED"})
    assert link_fuel_to_trips(trips, _fuel(unit_no="TRUCK-7")).iloc[0].trip_id == "t1"


def test_unverified_vehicle_flag_on_trip_counts_as_no_identity():
    trips = _trips({"trip_id": "t1", "vehicle_id": "TRUCK-1", "vehicle_id_verified": False})
    lk = link_fuel_to_trips(trips, _fuel(unit_no="TRUCK-9")).iloc[0]
    assert lk.trip_id == "t1" and lk.vehicle_check == "UNVERIFIED"


def test_only_vehicle_verified_links_mark_trip_receipts_verified():
    tj = pd.DataFrame([{"trip_id": "other", "jurisdiction": "AB", "km": 0.0, "fuel_litres": 0.0, "is_duplicate_scan": False}])
    for unit, expected in ((None, False), ("TRUCK-1", True)):
        trips = _trips({"trip_id": "t1", "vehicle_id": "TRUCK-1"})
        fuel = _fuel(unit_no=unit)
        tf = trip_features(trips, tj, fuel, link_fuel_to_trips(trips, fuel), CFG).iloc[0]
        assert bool(tf.receipt_vehicle_verified) is expected


def test_undated_trips_are_kept_as_undated_not_nat_or_dropped():
    from ifta.features import jurisdiction_month
    trips = _trips({"trip_id": "t1", "vehicle_id": "LOG2-UNIT", "source_system": "scanned_jurisdiction_log"},
                   {"trip_id": "t2", "vehicle_id": "LOG2-UNIT", "source_system": "scanned_jurisdiction_log", "trip_date": None})
    tj = pd.DataFrame([{"trip_id": t, "jurisdiction": "AB", "km": 300.0, "fuel_litres": 100.0, "is_duplicate_scan": False}
                       for t in ("t1", "t2")])
    fuel = _fuel(txn_date=None)
    tf = trip_features(trips, tj, fuel, link_fuel_to_trips(trips, fuel), CFG)
    assert tf.set_index("trip_id").month.isna()["t2"] and "NaT" not in set(tf.month.dropna())
    jm = jurisdiction_month(tf, 40)
    assert set(jm.month) == {"2022-03", "UNDATED"} and jm[jm.jurisdiction == "AB"].km.sum() == 600


def test_missing_previous_destination_does_not_raise_location_discontinuity():
    from ifta.dq import _known
    assert not _known(None) and not _known(float("nan")) and not _known(pd.NA) and not _known("  ")
    assert _known("nisku") and _known(0)


def test_receipt_with_missing_city_is_date_only_not_city_match():
    trips = _trips({"trip_id": "t1", "vehicle_id": "LOG1-UNIDENTIFIED", "destination": np.nan})
    lk = link_fuel_to_trips(trips, _fuel(city=np.nan)).iloc[0]
    assert lk.trip_id == "t1" and lk.match_type == "WEAK_DATE_ONLY"


def test_f4_scores_only_on_a_vehicle_verified_out_of_band_receipt():
    # Runs the real trip_features path: receipt_vehicle_verified comes back as numpy.bool_, not Python True.
    from ifta.pipeline import receipt_ratio_flags
    cfg = {**CFG, "heavy_truck_l_per_100km": [25, 60]}
    tj = pd.DataFrame([{"trip_id": "other", "jurisdiction": "AB", "km": 0.0, "fuel_litres": 0.0, "is_duplicate_scan": False}])
    trips = _trips({"trip_id": "t1", "vehicle_id": "TRUCK-1", "distance_km_reported": 500.0})
    for unit, sev, origin in (("TRUCK-1", "MEDIUM", "DOCUMENT"), (None, "INFO", "CONTEXT")):
        fuel = _fuel(unit_no=unit, litres=900.0)                       # 180 L/100 km: far outside 25-60
        tf = trip_features(trips, tj, fuel, link_fuel_to_trips(trips, fuel), cfg)
        (f,) = receipt_ratio_flags(tf, cfg)
        assert (f["severity"], f["issue_origin"]) == (sev, origin), (unit, f)


def test_unverified_flag_works_with_nullable_boolean_dtype():
    trips = _trips({"trip_id": "t1", "vehicle_id": "TRUCK-1"})
    trips["vehicle_id_verified"] = pd.array([False], dtype="boolean")
    lk = link_fuel_to_trips(trips, _fuel(unit_no="TRUCK-9")).iloc[0]
    assert lk.trip_id == "t1" and lk.vehicle_check == "UNVERIFIED"
