"""Anomaly detection = three layers, combined into one explainable risk score.

1. Rules (dq.py)        - deterministic, each with a plain-language reason. Weighted by severity.
                          Only DOCUMENT-origin flags count toward risk; EXTRACTION flags lower *confidence*
                          instead, so an OCR problem never looks like taxpayer wrongdoing.
2. Robust statistics    - median/MAD z-scores of fill-to-fill L/100 km, distance vs same-route median,
                          BC share vs same-route median, km per day. |z| >= 3.5 -> flag.
3. Isolation Forest     - unsupervised ML over the same features; catches unusual *combinations*.
                          Used as a supporting signal (15%), never as the sole reason to audit.

risk_score (0-100) = 100 * (0.60 * rules + 0.25 * stats + 0.15 * isolation_forest)
"""
from __future__ import annotations
import numpy as np
import pandas as pd
from sklearn.ensemble import IsolationForest

from .dq import SEV_POINTS, _t

STAT_FEATURES = {
    "z_fill_l_per_100km": "fuel bought vs distance driven since the previous purchase",
    "z_distance_vs_route_median": "trip distance vs other trips on the same route",
    "z_bc_share_vs_route_median": "share of km reported in BC vs other trips on the same route",
    "z_km_per_day": "km driven in one day",
}
IF_FEATURES = ["distance_km_reported", "bc_km_share", "fill_l_per_100km", "distance_vs_route_median",
               "jurisdiction_sum_diff_km", "logged_fuel_litres"]


PEER_RULES = {  # comparisons with trips on the same route (>= 3 peers) - simpler to explain than a z-score
    "distance_vs_route_median": (lambda v: v < 0.75 or v > 1.33, "trip distance vs the median of {n} trips on the same route ({key})",
                                 lambda t: f"{t.distance_km_reported:.0f} km vs median {t.route_median_km:.0f} km"),
    "bc_share_vs_route_median": (lambda v: abs(v) >= 0.20, "share of km reported in BC vs the median of {n} trips on the same route ({key})",
                                 lambda t: f"BC share {t.bc_km_share:.0%} vs median {t.route_median_bc_share:.0%}"),
}


def stat_flags(tf: pd.DataFrame, threshold=3.5) -> pd.DataFrame:
    rows = []
    for t in tf[tf.source_system == "scanned_jurisdiction_log"].itertuples():
        for col, (test, desc, obs) in PEER_RULES.items():
            v = getattr(t, col)
            if pd.notna(v) and test(v):
                rows.append(dict(record_id=t.trip_id, record_type="trip", rule_id=f"S_{col.upper()}",
                                 category="STATISTICAL_OUTLIER", severity="MEDIUM", field=col, observed=obs(t),
                                 expected="within normal range of route peers", issue_origin="DOCUMENT",
                                 explanation="Unusual " + desc.format(n=t.route_n, key=t.route_key) + f": {obs(t)}."))
    for t in tf.itertuples():
        for z, desc in {k: v for k, v in STAT_FEATURES.items() if k in ("z_fill_l_per_100km", "z_km_per_day")}.items():
            v = getattr(t, z)
            if pd.notna(v) and abs(v) >= threshold:
                raw = getattr(t, z[2:])
                rows.append(dict(record_id=t.trip_id, record_type="trip", rule_id=f"S_{z[2:].upper()}",
                                 category="STATISTICAL_OUTLIER", severity="MEDIUM", field=z[2:],
                                 observed=f"{raw:.2f}", expected=f"|robust z| < {threshold}",
                                 explanation=f"Unusual {desc}: {abs(v):.1f} typical deviations "
                                             f"{'above' if v > 0 else 'below'} this vehicle's normal pattern.",
                                 issue_origin="DOCUMENT"))
    return pd.DataFrame(rows)


def isolation_forest(tf: pd.DataFrame, seed=42) -> pd.DataFrame:
    s = tf[tf.source_system == "scanned_jurisdiction_log"].copy()
    X = s[IF_FEATURES].copy()
    X["jurisdiction_sum_diff_km"] = X.jurisdiction_sum_diff_km.abs()
    X = X.fillna(X.median())
    Xz = (X - X.median()) / (X.quantile(0.75) - X.quantile(0.25)).replace(0, 1)
    model = IsolationForest(n_estimators=500, contamination="auto", random_state=seed).fit(Xz)
    score = -model.score_samples(Xz)                       # higher = more anomalous
    s["if_score"] = score
    s["if_percentile"] = pd.Series(score, index=s.index).rank(pct=True)
    s["if_top_drivers"] = [", ".join(f"{c} ({Xz.loc[i, c]:+.1f})" for c in sorted(Xz.columns, key=lambda c: (-round(abs(Xz.loc[i, c]), 6), c))[:3])
                           for i in s.index]
    return s[["trip_id", "if_score", "if_percentile", "if_top_drivers"]]


def score(trips_f: pd.DataFrame, fuel: pd.DataFrame, flags: pd.DataFrame, iforest: pd.DataFrame) -> pd.DataFrame:
    f = flags.copy()
    f["points"] = f.severity.map(SEV_POINTS).fillna(0)
    biz = f[f.issue_origin == "DOCUMENT"]
    rule_pts = biz[biz.category != "STATISTICAL_OUTLIER"].groupby("record_id").points.sum()
    stat_pts = biz[biz.category == "STATISTICAL_OUTLIER"].groupby("record_id").points.sum()
    # deterministic order (points, then rule id): unstable sorts gave a different reason order on Glue and locally
    reasons = (f[f.severity != "INFO"].sort_values(["points", "rule_id"], ascending=[False, True], kind="stable")
               .groupby("record_id").apply(lambda g: " | ".join(f"[{r.severity}] {r.explanation}" for r in g.itertuples()),
                                           include_groups=False))
    rows = []
    for t in trips_f.itertuples():
        rows.append({"record_id": t.trip_id, "record_type": "trip", "source_file": t.source_file, "source_ref": t.source_ref,
                     "summary": f"{t.trip_date.date() if pd.notna(t.trip_date) else 'no date'}: {_t(t.origin_raw)} -> {_t(t.destination_raw)}, "
                                f"{t.distance_km_reported:.0f} km" + (f", {t.logged_fuel_litres:.0f} L logged" if pd.notna(t.logged_fuel_litres) and t.logged_fuel_litres else ""),
                     "record_confidence": t.record_confidence, "confidence_band": t.confidence_band})
    for x in fuel.itertuples():
        rows.append({"record_id": x.fuel_txn_id, "record_type": "fuel", "source_file": x.source_file, "source_ref": x.source_ref,
                     "summary": f"{_t(x.txn_date, 'no date')}: {_t(x.vendor)}, {_t(x.city_raw)} {_t(x.province, '')} - "
                                f"{x.litres if pd.notna(x.litres) else '?'} L {_t(x.fuel_type_raw, '')}" + (f", ${x.total_cost:.2f}" if pd.notna(x.total_cost) else ""),
                     "record_confidence": x.record_confidence, "confidence_band": x.confidence_band})
    r = pd.DataFrame(rows)
    r["rule_points"] = r.record_id.map(rule_pts).fillna(0)
    r["stat_points"] = r.record_id.map(stat_pts).fillna(0)
    r = r.merge(iforest, left_on="record_id", right_on="trip_id", how="left").drop(columns="trip_id")
    rules_n = (r.rule_points / 9).clip(upper=1)
    stats_n = (r.stat_points / 4).clip(upper=1)
    has_if = r.if_percentile.notna()
    ifn = r.if_percentile.fillna(0)
    r["risk_score"] = np.where(has_if, 100 * (0.60 * rules_n + 0.25 * stats_n + 0.15 * ifn),
                               100 * (0.70 * rules_n + 0.30 * stats_n)).round(1)
    r["risk_tier"] = pd.cut(r.risk_score, [-1, 25, 50, 101], labels=["LOW", "MEDIUM", "HIGH"]).astype(str)
    r["action"] = np.where(r.confidence_band == "LOW", "VERIFY EXTRACTION FIRST (look at source image)",
                           np.where(r.risk_tier == "HIGH", "AUDIT - request supporting documents",
                                    np.where(r.risk_tier == "MEDIUM", "REVIEW", "NO ACTION")))
    r["why_flagged"] = r.record_id.map(reasons).fillna("")
    # INFO flags add no points but stay visible: e.g. receipt-trip pairings whose vehicle is not verified
    ctx = (f[f.severity == "INFO"].sort_values("rule_id", kind="stable").groupby("record_id")
           .apply(lambda g: " | ".join(f"[{r.rule_id}] {r.explanation}" for r in g.itertuples()), include_groups=False))
    r["review_context"] = r.record_id.map(ctx).fillna("")
    return r.sort_values(["risk_score", "rule_points"], ascending=False).reset_index(drop=True)
