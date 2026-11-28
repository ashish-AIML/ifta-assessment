"""Gold layer: engineered features (trip, fuel-interval, jurisdiction-month, daily/weekly/monthly trends).

Every feature is explained in docs/ (why it is useful, IFTA relevance). Duplicate-scan rows are excluded
from all aggregates so that they cannot inflate totals.
"""
from __future__ import annotations
import numpy as np
import pandas as pd


def robust_z(s: pd.Series) -> pd.Series:
    med = s.median()
    mad = (s - med).abs().median()
    scale = 1.4826 * mad if mad and not np.isnan(mad) else (s.std() or 1.0)
    return (s - med) / scale


from .curate import SURROGATE_VEHICLE_IDS

# Surrogate vehicle IDs assigned by the pipeline are NOT identity evidence: they cannot confirm or exclude a match.
UNVERIFIED_VEHICLE_IDS = set(SURROGATE_VEHICLE_IDS.values())
MATCH_TIERS = {0: "STRONG", 1: "VEHICLE_DATE", 2: "CITY_DATE", 3: "WEAK_DATE_ONLY"}
LINKED_MATCH_TYPES = set(MATCH_TIERS.values())
VEHICLE_VERIFIED_MATCH_TYPES = {"STRONG", "VEHICLE_DATE"}    # the only links allowed to add risk points


def _identity(v):
    if v is None or (isinstance(v, float) and np.isnan(v)):
        return None
    v = str(v).strip().upper()
    return v or None


def link_fuel_to_trips(trips, fuel, window_days=1) -> pd.DataFrame:
    """Match each fuel purchase to at most one trip within +/- window days, without guessing.

    Vehicle identity comes first: a receipt's unit_no (or a fuel-card -> vehicle mapping supplied as
    fuel.vehicle_id) must equal the trip's vehicle_id. A known mismatch EXCLUDES the candidate. Where
    either side has no identity the vehicle is "UNVERIFIED" and the match cannot be STRONG. Pipeline
    placeholders (LOG1-UNIDENTIFIED, LOG2-UNIT, or vehicle_id_verified == False) count as no identity.

    Only vehicle-confirmed links (STRONG, VEHICLE_DATE) may add risk points. Unverified links are kept and
    shown to auditors as review context.

      STRONG          vehicle identity confirmed + receipt city on the route + date in window
      VEHICLE_DATE    vehicle identity confirmed + date in window (city not on route)
      CITY_DATE       city on route + date in window, vehicle UNVERIFIED
      WEAK_DATE_ONLY  date in window only, vehicle UNVERIFIED
      AMBIGUOUS       two or more trips tie for the best match -> NOT linked; candidates listed for review
      NO_TRIP_IN_WINDOW / VEHICLE_MISMATCH_ONLY / NO_DATE   no link (fuel without supporting distance)
    """
    t = trips[~trips.is_duplicate_scan & trips.trip_date.notna()].copy()
    t["trip_date"] = pd.to_datetime(t.trip_date)
    rows = []
    for f in fuel.itertuples():
        base = {"fuel_txn_id": f.fuel_txn_id, "trip_id": None, "days_apart": None, "vehicle_check": None,
                "n_candidates": 0, "candidate_trip_ids": None, "excluded_vehicle_mismatch": 0}
        if pd.isna(f.txn_date):
            rows.append({**base, "match_type": "NO_DATE"})
            continue
        fd = pd.Timestamp(f.txn_date)
        fuel_vid = _identity(getattr(f, "vehicle_id", None)) or _identity(getattr(f, "unit_no", None))
        cand = t[(t.trip_date - fd).abs() <= pd.Timedelta(days=window_days)]
        scored, excluded = [], 0
        for c in cand.itertuples():
            trip_vid = _identity(c.vehicle_id)
            flag = getattr(c, "vehicle_id_verified", True)       # may be numpy.bool_ / pd.NA: never use `is False`
            if trip_vid in UNVERIFIED_VEHICLE_IDS or (pd.notna(flag) and not bool(flag)):
                trip_vid = None
            if fuel_vid and trip_vid and fuel_vid != trip_vid:
                excluded += 1
                continue
            same_vehicle = bool(fuel_vid and trip_vid)
            route = " > ".join(str(x) for x in (c.origin, c.destination) if _identity(x))
            on_route = _identity(f.city) is not None and str(f.city) in route
            tier = (0 if on_route else 1) if same_vehicle else (2 if on_route else 3)
            scored.append((tier, abs((c.trip_date - fd).days), c.trip_id))
        base["excluded_vehicle_mismatch"] = excluded
        if not scored:
            rows.append({**base, "match_type": "VEHICLE_MISMATCH_ONLY" if excluded else "NO_TRIP_IN_WINDOW"})
            continue
        scored.sort()
        tier, dd = scored[0][:2]
        best = [x[2] for x in scored if x[:2] == (tier, dd)]
        base.update(days_apart=dd, vehicle_check="MATCH" if tier <= 1 else "UNVERIFIED", n_candidates=len(best),
                    candidate_trip_ids=",".join(best))
        if len(best) > 1:
            rows.append({**base, "match_type": "AMBIGUOUS"})
        else:
            rows.append({**base, "trip_id": best[0], "match_type": MATCH_TIERS[tier]})
    return pd.DataFrame(rows)


def _sum_known(s: pd.Series) -> float:
    """Sum that stays NULL if any input is unknown: a missing receipt amount is not 0."""
    return float(s.sum()) if len(s) and s.notna().all() else np.nan


def trip_features(trips, tj, fuel, links, cfg) -> pd.DataFrame:
    t = trips[~trips.is_duplicate_scan].copy()
    t["trip_date"] = pd.to_datetime(t.trip_date)
    # Missing dates stay NULL. Never let a library turn them into the string "NaT" (pandas 2.x) or drop them
    # silently (pandas 3.x): the two behaviours gave different gold tables on Glue and on a laptop.
    dated = t.trip_date.notna()
    t["month"] = t.trip_date.dt.to_period("M").astype(str).where(dated, None)
    t["iso_week"] = t.trip_date.dt.strftime("%G-W%V").where(dated, None)
    t["distance_km_odometer"] = t.end_odometer - t.start_odometer
    t["distance_diff_km"] = t.distance_km_reported - t.distance_km_odometer
    # jurisdiction mix (scanned log)
    piv = tj[~tj.is_duplicate_scan].pivot_table(index="trip_id", columns="jurisdiction", values=["km", "fuel_litres"], aggfunc="sum").fillna(0)
    piv.columns = [f"{a}_{b.lower()}" for a, b in piv.columns]
    t = t.merge(piv, left_on="trip_id", right_index=True, how="left")
    for c in ("km_ab", "km_bc", "fuel_litres_ab", "fuel_litres_bc"):
        if c not in t:
            t[c] = 0.0
    t["jurisdiction_km_sum"] = t[["km_ab", "km_bc"]].sum(axis=1)
    scan = t.source_system == "scanned_jurisdiction_log"
    t.loc[~scan, ["jurisdiction_km_sum", "km_ab", "km_bc", "fuel_litres_ab", "fuel_litres_bc"]] = np.nan
    t["jurisdiction_sum_diff_km"] = t.jurisdiction_km_sum - t.distance_km_reported
    t["bc_km_share"] = t.km_bc / t.distance_km_reported
    t["logged_fuel_litres"] = t[["fuel_litres_ab", "fuel_litres_bc"]].sum(axis=1, min_count=1)
    # route grouping: same origin/destination provinces pattern
    t["route_key"] = t.origin.fillna("?") + " -> " + t.destination.fillna("?")   # all waypoints
    t["route_n"] = t.groupby("route_key").trip_id.transform("count")
    t["route_median_km"] = t.groupby("route_key").distance_km_reported.transform("median")
    t["route_median_bc_share"] = t.groupby("route_key").bc_km_share.transform("median")
    t["distance_vs_route_median"] = np.where(t.route_n >= 3, t.distance_km_reported / t.route_median_km, np.nan)
    t["bc_share_vs_route_median"] = np.where(t.route_n >= 3, t.bc_km_share - t.route_median_bc_share, np.nan)
    # receipts linked to the trip
    # Unknown litres/cost stay NULL (never 0); *_missing_count says how many linked receipts lack the value.
    lk = links[links.trip_id.notna()].merge(fuel[["fuel_txn_id", "litres", "total_cost", "fuel_category"]], on="fuel_txn_id")
    agg = lk.groupby("trip_id").agg(receipt_litres=("litres", _sum_known), receipt_cost=("total_cost", _sum_known),
                                    receipt_litres_missing_count=("litres", lambda s: int(s.isna().sum())),
                                    receipt_cost_missing_count=("total_cost", lambda s: int(s.isna().sum())),
                                    receipt_count=("fuel_txn_id", "count"),
                                    receipt_vehicle_verified=("vehicle_check", lambda s: bool((s == "MATCH").all())),
                                    receipt_match=("match_type", lambda s: ",".join(sorted(set(s)))))
    t = t.merge(agg, left_on="trip_id", right_index=True, how="left")
    for c in ("receipt_count", "receipt_litres_missing_count", "receipt_cost_missing_count"):
        t[c] = t[c].fillna(0).astype(int)
    t["receipt_vehicle_verified"] = t.receipt_vehicle_verified.astype("boolean")   # <NA> when no receipt is linked
    # receipts that could belong to this trip but tie with another trip (AMBIGUOUS, not linked)
    amb = links[links.match_type == "AMBIGUOUS"].candidate_trip_ids.dropna().str.split(",").explode()
    t["ambiguous_receipt_candidates"] = t.trip_id.map(amb.value_counts()).fillna(0).astype(int)
    t["receipt_l_per_100km"] = t.receipt_litres / t.distance_km_reported * 100
    t["receipt_cost_per_km"] = t.receipt_cost / t.distance_km_reported
    t["long_trip_without_nearby_fuel"] = (t.distance_km_reported >= cfg["long_trip_km"]) & (t.receipt_count == 0) & (t.ambiguous_receipt_candidates == 0) & t.trip_date.notna() & ~scan
    # litres logged with no matching receipt in the supplied evidence; NULL when a linked receipt's litres are unknown
    known_receipt_l = np.where(t.receipt_count == 0, 0.0, t.receipt_litres)
    t["logged_fuel_without_receipt_l"] = np.where(scan, t.logged_fuel_litres.fillna(0) - known_receipt_l, np.nan)
    # fill-to-fill consumption on the single-unit log (litres bought / km since previous purchase)
    s = t[scan].sort_values("start_odometer")
    fills = s[s.logged_fuel_litres.fillna(0) > 0][["trip_id", "end_odometer", "logged_fuel_litres"]].copy()
    fills["km_since_prev_fill"] = fills.end_odometer.diff()
    fills["fill_l_per_100km"] = fills.logged_fuel_litres / fills.km_since_prev_fill * 100
    fills["rolling3_l_per_100km"] = (fills.logged_fuel_litres.rolling(3).sum() / fills.km_since_prev_fill.rolling(3).sum() * 100)
    t = t.merge(fills[["trip_id", "km_since_prev_fill", "fill_l_per_100km", "rolling3_l_per_100km"]], on="trip_id", how="left")
    t["km_per_day"] = t.groupby(["vehicle_id", "trip_date"]).distance_km_reported.transform("sum")
    for c in ("fill_l_per_100km", "distance_vs_route_median", "bc_share_vs_route_median", "km_per_day"):
        t[f"z_{c}"] = np.nan
        m = t[c].notna() & scan
        if m.sum() >= 5:
            t.loc[m, f"z_{c}"] = robust_z(t.loc[m, c])
    return t


def jurisdiction_month(tf: pd.DataFrame, benchmark_l100: float, links=None, fuel=None) -> pd.DataFrame:
    """excess_vs_benchmark_l is a SENSITIVITY estimate (logged litres above an assumed L/100 km), not a measured
    over-claim. receipt_supported_litres = litres on receipts linked to these trips and bought in that jurisdiction."""
    s = tf[tf.source_system == "scanned_jurisdiction_log"]
    rl = pd.DataFrame(columns=["month", "province", "litres"])
    if links is not None and fuel is not None:
        rl = (links[links.trip_id.isin(s.trip_id)].merge(fuel[["fuel_txn_id", "province", "litres"]], on="fuel_txn_id")
              .merge(s[["trip_id", "month"]], on="trip_id"))
    rows = []
    # undated trips are reported in their own UNDATED month so their km and litres are neither lost nor mislabelled
    for m, g in s.groupby(s.month.fillna("UNDATED")):
        km_tot, fuel_tot = g.distance_km_reported.sum(), g.logged_fuel_litres.sum()
        for j in ("ab", "bc"):
            km, fl = g[f"km_{j}"].sum(), g[f"fuel_litres_{j}"].sum()
            rows.append({"vehicle_id": "LOG2-UNIT", "month": m, "jurisdiction": j.upper(), "km": km, "fuel_litres": fl,
                         "km_share": km / km_tot, "fuel_share": fl / fuel_tot if fuel_tot else np.nan,
                         "fuel_to_distance_share_ratio": (fl / fuel_tot) / (km / km_tot) if km and fuel_tot else np.nan,
                         "fleet_l_per_100km_month": fuel_tot / km_tot * 100,
                         "fuel_used_in_jurisdiction_est_l": km * fuel_tot / km_tot,
                         "net_litres_purchased_minus_used": fl - km * fuel_tot / km_tot,
                         "receipt_supported_litres": _sum_known(rl[(rl.month == m) & (rl.province.str.upper() == j.upper())].litres)
                                                     if ((rl.month == m) & (rl.province.str.upper() == j.upper())).any() else 0.0,
                         "excess_vs_benchmark_l": (fuel_tot - km_tot * benchmark_l100 / 100) * km / km_tot})
    return pd.DataFrame(rows)


def trends(tf: pd.DataFrame) -> dict:
    s = tf[tf.trip_date.notna()]
    out = {}
    for name, key in (("daily", s.trip_date.dt.date), ("weekly", s.iso_week), ("monthly", s.month)):
        g = s.groupby([s.source_system, key]).agg(trips=("trip_id", "count"), km=("distance_km_reported", "sum"),
                                                   logged_fuel_l=("logged_fuel_litres", "sum"),
                                                   receipt_fuel_l=("receipt_litres", "sum"),
                                                   receipts_with_unknown_litres=("receipt_litres_missing_count", "sum")).reset_index()
        g.columns = ["source_system", "period", "trips", "km", "logged_fuel_l", "receipt_fuel_l", "receipts_with_unknown_litres"]
        g.loc[g.receipts_with_unknown_litres > 0, "receipt_fuel_l"] = np.nan    # partial sums would understate
        g["logged_l_per_100km"] = np.where(g.km > 0, g.logged_fuel_l / g.km * 100, np.nan)
        out[name] = g
    return out
