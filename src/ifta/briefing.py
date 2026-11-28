"""Executive briefing: CSV tables and a self-contained HTML report, built from one run's gold/silver tables.

    PYTHONPATH=src python -m ifta.briefing --root .

Writes outputs/briefing/*.csv and outputs/briefing/executive_briefing.html. The AWS Glue job calls
render_html() after scoring and publishes the page to s3://<lake>/briefing/latest/index.html (plus an archived
copy under history/run_id=<id>/briefing/), so every successful run refreshes the report automatically.

Every number comes from the lake, so the page cannot drift from the pipeline output. The audit priorities in
the HTML are derived from the run's own flags (top record per source document, follow-ups from the rules that
fired). priorities.csv is the analyst's hand-written top-3 for the assessment run (docs/SOLUTION_DESIGN.md §9);
only its scores are refreshed here, and the HTML does not use it.
"""
from __future__ import annotations
import argparse
import json
import re
from html import escape
from pathlib import Path

import pandas as pd

TOP_N = 10
N_PRIORITIES = 3
SEVERITY_RANK = {"HIGH": 0, "MEDIUM": 1, "LOW": 2, "INFO": 3}

# rule_id -> what the auditor should request. Ordered by the rule's severity on the record when shown.
FOLLOW_UP = {
    "C6_DOCUMENT_IRREGULARITIES": "Request the original receipt and the card or bank statement for that date.",
    "D3_DUPLICATE_RECEIPT_SIGNATURE": "Compare with the matching receipt and request the card or bank statement for both dates.",
    "D4_PRINTED_DUPLICATE": "Ask why the same receipt was submitted more than once.",
    "X1_LINKED_DUPLICATE_EVIDENCE": "Verify the vehicle independently before associating the receipt with a trip.",
    "F2_FUEL_TYPE_NOT_DIESEL": "Confirm which vehicle was fuelled; personal-use fuel cannot be claimed.",
    "F4_TRIP_FUEL_RATIO": "Reconcile the fuel bought with the distance driven for that trip.",
    "F6_FUEL_WITHOUT_TRIP": "Request the trip log covering the purchase date.",
    "M2_MISSING_FUEL_FIELD": "Request a legible copy of the receipt showing litres and cost.",
    "I2_JURISDICTION_SUM": "Request GPS or ELD data to verify the jurisdiction split.",
    "I7_JURISDICTION_NOT_ON_ROUTE": "Request GPS or ELD data to verify the jurisdiction split.",
    "S_BC_SHARE_VS_ROUTE_MEDIAN": "Request GPS or ELD data to verify the jurisdiction split.",
    "I5_DISTANCE_VS_ROUTE": "Request GPS or ELD data to confirm the distance driven.",
    "S_DISTANCE_VS_ROUTE_MEDIAN": "Request GPS or ELD data to confirm the distance driven.",
    "C5_HANDWRITTEN_ADDITION": "Ask who added the handwritten values and when; request the original log.",
    "S_FILL_L_PER_100KM": "Request fuel-card statements to reconcile logged fuel with purchases.",
    "I1_ODOMETER_VS_DISTANCE": "Request original odometer readings (maintenance or ELD records).",
    "C2_DERIVED_ODOMETER": "Request odometer readings taken from the vehicle, not calculated.",
    "I3_ODOMETER_GAP": "Request the logs for the unlogged distance between trips.",
    "D2_DUPLICATE_ODOMETER": "Request maintenance or ELD odometer records for both dates.",
    "M1_MISSING_DATE": "Request dated trip logs.",
    "I6_KM_PER_DAY": "Request driver hours-of-service records for those days.",
    "S_KM_PER_DAY": "Request driver hours-of-service records for those days.",
    "M3_NO_VEHICLE_ID": "Request unit numbers or VINs for every trip and receipt.",
}


def _first_reason(why: str) -> str:
    first = (why or "").split(" | ")[0]
    return re.sub(r"^\[[A-Z]+\]\s*", "", first)


def _reasons(why: str, n: int, skip_prefixes: tuple = ()) -> list:
    items = [r.strip() for r in (why or "").split(" | ") if r.strip() and not r.strip().startswith(skip_prefixes)]
    items = [re.sub(r"^\[[A-Z0-9_]+\]\s*", "", r) for r in items]
    # "REVIEW CONTEXT (CITY_DATE link, ..., no risk points): text" -> "CITY_DATE link, ...: text" (the page labels it)
    return [re.sub(r"^REVIEW CONTEXT \((.*?)(?:, no risk points)?\):\s*", r"\1: ", r) for r in items][:n]


# ---------------------------------------------------------------- tables (shared by the CSVs and the HTML)
def load(lake: Path) -> dict:
    return {
        "summary": json.loads((lake / "gold/run_summary.json").read_text()),
        "rs": pd.read_parquet(lake / "gold/risk_scores.parquet"),
        "tf": pd.read_parquet(lake / "gold/trip_features.parquet"),
        "fuel": pd.read_parquet(lake / "silver/fuel_purchases.parquet"),
        "flags": pd.read_parquet(lake / "silver/dq_flags.parquet"),
    }


def kpis(d: dict) -> pd.DataFrame:
    summ, rs, fuel = d["summary"], d["rs"], d["fuel"]
    sl, tiers, ovr = summ["scanned_log"], summ["risk_tiers"], summ.get("ocr_vs_review", {})

    def pct(x):
        return None if x is None else round(100 * x, 1)
    return pd.DataFrame([{
        "scanned_km": sl["km"], "scanned_fuel_l": sl["logged_fuel_l"], "l_per_100km": round(sl["l_per_100km"], 1),
        "receipt_supported_l": sl["receipt_supported_l"],
        "logged_l_without_matching_receipt": sl["logged_l_without_matching_receipt"],
        "excess_l_at_40": sl["excess_l_vs_benchmark_sensitivity"],
        "records_scored": int(len(rs)), "high": tiers.get("HIGH", 0), "medium": tiers.get("MEDIUM", 0), "low": tiers.get("LOW", 0),
        "fuel_records": int(len(fuel)), "gasoline_records": int((fuel.fuel_category == "GASOLINE").sum()),
        "dup_page_rows_excluded": sl["duplicate_scan_rows_excluded"],
        "ocr_numeric_agreement_pct": pct(ovr.get("numeric_cells_scanned_log_agreement")),
        "receipt_field_agreement_pct": pct(ovr.get("receipt_fields_machine_correct")),
        "run_id": summ["run_id"],
    }])


def top_risk(d: dict, n: int = TOP_N) -> pd.DataFrame:
    top = d["rs"].sort_values("risk_score", ascending=False, kind="stable").head(n).copy()
    top.insert(0, "rank", range(1, len(top) + 1))
    top["top_reason"] = top.why_flagged.map(_first_reason)
    return top[["rank", "record_type", "summary", "risk_score", "risk_tier", "confidence_band", "source_file",
                "source_ref", "top_reason"]]


def dq_summary(d: dict) -> pd.DataFrame:
    f = d["flags"][d["flags"].severity != "INFO"]
    dq = f.pivot_table(index="category", columns="issue_origin", values="rule_id", aggfunc="count", fill_value=0)
    for c in ("DOCUMENT", "EXTRACTION", "CONTEXT"):
        if c not in dq:
            dq[c] = 0
    dq = dq[["DOCUMENT", "EXTRACTION", "CONTEXT"]]
    dq["total"] = dq.sum(axis=1)
    return dq.sort_values("total", ascending=False).reset_index()


def log2_monthly(d: dict) -> pd.DataFrame:
    tf = d["tf"]
    s = tf[(tf.source_system == "scanned_jurisdiction_log") & tf.month.notna()]
    m = s.groupby("month").agg(km=("distance_km_reported", "sum"), logged_fuel_l=("logged_fuel_litres", "sum"),
                               km_bc=("km_bc", "sum"), fuel_bc=("fuel_litres_bc", "sum"),
                               receipts=("receipt_count", "sum"),
                               unknown=("receipt_litres_missing_count", "sum"),
                               receipt_fuel_l=("receipt_litres", "sum")).reset_index()
    m.loc[m.receipts == 0, "receipt_fuel_l"] = 0.0
    m.loc[m.unknown > 0, "receipt_fuel_l"] = float("nan")          # never understate with a partial sum
    m["month_label"] = pd.to_datetime(m.month).dt.strftime("%b %Y")
    m["l_per_100km"] = (m.logged_fuel_l / m.km * 100).round(1)
    m["bc_km_share_pct"] = (m.km_bc / m.km * 100).round(1)
    m["bc_fuel_share_pct"] = (m.fuel_bc / m.logged_fuel_l * 100).round(1)
    return m[["month", "month_label", "km", "logged_fuel_l", "receipt_fuel_l", "l_per_100km", "bc_km_share_pct",
              "bc_fuel_share_pct"]]


def auto_priorities(d: dict, n: int = N_PRIORITIES) -> list:
    """Data-driven audit priorities: the highest-risk record of each source document, documents ordered by
    that score. Evidence = the record's own flag explanations; follow-ups = actions for the rules that fired
    on that document's HIGH/MEDIUM records (most severe first). Only HIGH and MEDIUM records qualify."""
    rs = d["rs"]
    rs = rs[rs.risk_tier.isin(["HIGH", "MEDIUM"])].sort_values("risk_score", ascending=False, kind="stable")
    flags = d["flags"][d["flags"].severity != "INFO"]
    out = []
    for src, grp in rs.groupby("source_file", sort=False):
        lead = grp.iloc[0]
        f = flags[flags.record_id.isin(grp.record_id)].copy()
        f["sev"] = f.severity.map(SEVERITY_RANK).fillna(9)
        actions = []
        for rule in f.sort_values(["sev", "rule_id"]).rule_id:
            a = FOLLOW_UP.get(rule)
            if a and a not in actions:
                actions.append(a)
        tiers = grp.risk_tier.value_counts()
        out.append({
            "source_file": src, "summary": lead.summary, "risk_score": float(lead.risk_score),
            "risk_tier": lead.risk_tier, "source_ref": lead.source_ref,
            "n_high": int(tiers.get("HIGH", 0)), "n_medium": int(tiers.get("MEDIUM", 0)),
            "evidence": _reasons(lead.why_flagged, 2),
            # review context minus extraction notes (OCR / place-name corrections), e.g. a provisional receipt-trip link
            "context": (_reasons(lead.review_context, 1, ("[E1_", "[E2_", "[E3_"))
                        if isinstance(lead.review_context, str) else []),
            "follow_up": actions[:3] or ["Request the supporting documents for the flagged records."],
        })
        if len(out) == n:
            break
    return out


# ---------------------------------------------------------------- HTML
_CSS = """
:root {color-scheme:light;--navy:#102c43;--ink:#173348;--blue:#146f9e;--light:#eaf5fa;--line:#c9dfea;--muted:#465f70;--warn:#8a4b00;--warnbg:#fff4e0}
* {box-sizing:border-box} body {margin:0;background:#fff;color:var(--ink);font:16px/1.55 Arial,sans-serif}
.wrap {width:min(1180px, calc(100% - 48px));margin:auto}
header {background:var(--navy);color:white;padding:45px 0 38px}
header p {color:#d8eaf4;margin:.45rem 0;max-width:75ch}
.accent {width:52px;height:4px;background:#65bce3;margin-bottom:16px}
h1 {font-size:clamp(2rem,5vw,3.1rem);line-height:1.08;margin:0 0 12px}
h2 {font-size:1.62rem;line-height:1.2;margin:0 0 10px;color:var(--navy)}
h3 {margin:.15rem 0 .35rem;font-size:1.12rem} p {margin:.35rem 0 .75rem}
main {padding:22px 0 36px} section {margin:20px 0 30px}
.metrics {display:grid;grid-template-columns:repeat(auto-fit,minmax(185px,1fr));gap:12px;margin:0}
.metrics div {background:var(--light);border-top:3px solid var(--blue);padding:11px 16px 13px;display:flex;flex-direction:column-reverse}
.metrics dt {color:var(--muted)} .metrics dd {margin:0;font-size:1.75rem;font-weight:bold}
ol {margin:0;padding-left:1.65rem} li {padding:8px 8px 9px;border-bottom:1px solid var(--line)} li::marker {color:var(--blue);font-weight:bold}
ul {margin:.2rem 0 .5rem;padding-left:1.2rem} ul li {border:0;padding:2px 0}
.meta {color:var(--muted);font-size:.91rem}
.table {overflow-x:auto} table {width:100%;border-collapse:collapse;font-size:.91rem}
caption {text-align:left;color:var(--muted);padding:0 0 8px} th,td {text-align:left;vertical-align:top;padding:9px 10px;border-bottom:1px solid var(--line)}
th {color:var(--navy);background:var(--light)} td {overflow-wrap:anywhere} td.n,th.n {text-align:right;font-variant-numeric:tabular-nums}
figure {margin:10px 0 20px;max-width:720px} figcaption {font-weight:bold;margin-bottom:7px}
.bar-row {display:grid;grid-template-columns:78px 1fr 45px;align-items:center;gap:10px;margin:5px 0}
.track {height:14px;background:var(--light)} .track div {height:100%;background:var(--blue)}
.note {background:var(--light);border-left:4px solid var(--blue);padding:11px 15px}
.note.warn {background:var(--warnbg);border-left-color:var(--warn)}
footer {padding:16px 0 23px;border-top:1px solid var(--line);color:var(--muted);font-size:.91rem}
@media print {header {background:white;color:var(--navy);padding:12px 0} header p {color:var(--ink)} tr,li,.note {break-inside:avoid}}
"""


def _num(x, dp: int = 0) -> str:
    if x is None or (isinstance(x, float) and pd.isna(x)):
        return "–"
    return f"{x:,.{dp}f}"


def _table(caption: str, headers: list, rows: list, numeric: set = frozenset()) -> str:
    th = "".join(f'<th scope="col"{" class=n" if i in numeric else ""}>{escape(h)}</th>' for i, h in enumerate(headers))
    body = "".join("<tr>" + "".join(f'<td{" class=n" if i in numeric else ""}>{escape(str(c))}</td>' for i, c in enumerate(r))
                   + "</tr>" for r in rows)
    return (f'<div class="table"><table><caption>{escape(caption)}</caption><thead><tr>{th}</tr></thead>'
            f"<tbody>{body}</tbody></table></div>")


def render_html(lake: Path, title: str = "IFTA audit evidence",
                subtitle: str = "Executive briefing · IFTA evidence pipeline") -> str:
    """Self-contained HTML briefing (inline CSS, no scripts, no external requests) for one pipeline run."""
    d = load(Path(lake))
    summ, rs = d["summary"], d["rs"]
    k = kpis(d).iloc[0]
    sl = summ["scanned_log"]
    reviewed = bool(summ.get("human_review"))
    run_id, finished = summ["run_id"], summ.get("finished_utc", "")
    mode = "Reviewed results (human review applied)" if reviewed else "Machine-only results (human review NOT applied)"

    parts = [f"""<!doctype html>
<html lang="en-CA">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{escape(title)} | Executive Briefing | {escape(run_id)}</title>
<style>{_CSS}</style>
</head>
<body>
<header><div class="wrap"><div class="accent" aria-hidden="true"></div>
<h1>{escape(title)}</h1>
<p>{escape(subtitle)}</p>
<p>{escape(mode)} · run {escape(run_id)} · {escape(finished)}</p>
</div></header>
<main class="wrap">"""]

    # summary tiles
    tiles = [("Records scored", _num(k.records_scored)), ("High-priority records", _num(k.high)),
             ("Medium-priority records", _num(k.medium)),
             ("Distance in the scanned log", f"{_num(sl['km'])} km"), ("Fuel logged in the scanned log", f"{_num(sl['logged_fuel_l'])} L")]
    notes = []
    if not reviewed:
        notes.append('<p class="note warn">Human review was not applied to this run. Values are machine extraction only, '
                     "so some flags may reflect OCR misreads rather than problems in the evidence.</p>")
    if sl["km"]:
        unmatched = sl["logged_l_without_matching_receipt"]
        msg = (f"{_num(unmatched)} L of fuel logged in the scanned jurisdiction log has no matching receipt in the supplied evidence. "
               if unmatched else "All fuel logged in the scanned jurisdiction log is matched to receipts. ")
        msg += (f"Logged consumption is {_num(sl['l_per_100km'], 1)} L/100 km; the {_num(sl['excess_l_vs_benchmark_sensitivity'])} L "
                f"above a {_num(sl['benchmark_l_per_100km'])} L/100 km benchmark is a sensitivity estimate, not a measured over-claim.")
        notes.append(f'<p class="note">{escape(msg)}</p>')
    parts.append('<section aria-labelledby="summary"><h2 id="summary">Results</h2><dl class="metrics">'
                 + "".join(f"<div><dt>{escape(a)}</dt><dd>{escape(b)}</dd></div>" for a, b in tiles) + "</dl>"
                 + "".join(notes) + "</section>")

    # priorities (derived from this run's flags)
    pri = auto_priorities(d)
    if pri:
        items = []
        for p in pri:
            ev = "".join(f"<li>{escape(e)}</li>" for e in p["evidence"])
            ctx = (f'<p class="meta">Review context (no risk points): {escape(p["context"][0])}</p>' if p["context"] else "")
            fu = "".join(f"<li>{escape(a)}</li>" for a in p["follow_up"])
            items.append(
                f"<li><h3>{escape(p['source_file'])}: {escape(p['summary'])}</h3>"
                f'<p class="meta">Risk {p["risk_score"]:.1f} ({escape(p["risk_tier"].title())}) · {escape(p["source_ref"])} · '
                f'this document has {p["n_high"]} high and {p["n_medium"]} medium-priority records</p>'
                f"<p><strong>Why</strong></p><ul>{ev}</ul>{ctx}<p><strong>Follow-up</strong></p><ul>{fu}</ul></li>")
        parts.append('<section aria-labelledby="priorities"><h2 id="priorities">Audit priorities</h2>'
                     '<p class="meta">Generated from this run\'s flags: the highest-risk record of each source document, '
                     f"ordered by risk score.</p><ol>{''.join(items)}</ol></section>")
    else:
        parts.append('<section aria-labelledby="priorities"><h2 id="priorities">Audit priorities</h2>'
                     "<p>No high- or medium-priority records in this run.</p></section>")

    # ranked work-list
    top = top_risk(d)
    rows = [(r.rank, r.summary, f"{r.risk_score:.1f}", r.risk_tier.title(), str(r.confidence_band).title(), r.top_reason,
             f"{r.source_file} · {r.source_ref}") for r in top.itertuples()]
    parts.append('<section aria-labelledby="ranked"><h2 id="ranked">Ranked work-list</h2>'
                 + _table(f"Top {len(rows)} of {len(rs)} records, highest risk first",
                          ["Rank", "Record", "Risk", "Tier", "Extraction confidence", "Main flag", "Source"], rows, {0, 2})
                 + "<p>Risk scores prioritize review. Extraction confidence describes how reliably the pipeline read the "
                   "evidence. Drill into any record in Athena (ifta_lake.risk_scores, extraction_fields, lineage_events).</p></section>")

    # monthly
    m = log2_monthly(d)
    if len(m):
        vmax = float(m.l_per_100km.max()) or 1.0
        bars = "".join(f'<div class="bar-row"><span>{escape(r.month_label)}</span><div class="track">'
                       f'<div style="width:{90 * r.l_per_100km / vmax:.2f}%"></div></div><strong>{r.l_per_100km:.1f}</strong></div>'
                       for r in m.itertuples())
        rows = [(r.month_label, _num(r.km), _num(r.logged_fuel_l), _num(r.receipt_fuel_l), _num(r.l_per_100km, 1),
                 f"{_num(r.bc_km_share_pct, 1)}%", f"{_num(r.bc_fuel_share_pct, 1)}%") for r in m.itertuples()]
        parts.append('<section aria-labelledby="monthly"><h2 id="monthly">Monthly fuel and distance</h2>'
                     f'<figure aria-hidden="true"><figcaption>Logged litres per 100 km</figcaption>{bars}</figure>'
                     + _table(f"{m.month_label.iloc[0]} to {m.month_label.iloc[-1]} · scanned jurisdiction log",
                              ["Month", "Distance (km)", "Logged fuel (L)", "Matched receipt fuel (L)", "Logged L/100 km",
                               "BC distance share", "BC fuel share"], rows, {1, 2, 3, 4, 5, 6})
                     + "</section>")

    # data quality
    dq = dq_summary(d)
    rows = [(str(r.category).replace("_", " ").title(), r.DOCUMENT, r.EXTRACTION, r.CONTEXT, r.total) for r in dq.itertuples()]
    q = [f"{_num(sl['duplicate_scan_rows_excluded'])} duplicate scan rows were excluded from totals."]
    if k.ocr_numeric_agreement_pct is not None and not pd.isna(k.ocr_numeric_agreement_pct):
        q.append(f"Machine–reviewer agreement was {k.ocr_numeric_agreement_pct:.1f}% for compared scanned-log numeric cells"
                 + (f" and {k.receipt_field_agreement_pct:.1f}% for reviewed receipt fields."
                    if k.receipt_field_agreement_pct is not None and not pd.isna(k.receipt_field_agreement_pct) else "."))
    parts.append('<section aria-labelledby="quality"><h2 id="quality">Data quality</h2>'
                 + _table("Flag counts by origin · informational flags excluded",
                          ["Category", "Document", "Extraction", "Context", "Total"], rows, {1, 2, 3, 4})
                 + f"<p>{escape(' '.join(q))}</p></section>")

    parts.append(f"""</main>
<footer><div class="wrap">Pipeline run <strong>{escape(run_id)}</strong> · version {escape(str(summ.get('pipeline_version', '')))} ·
OCR source {escape(str(summ.get('ocr_source', '')))} · human review {'applied' if reviewed else 'not applied'} ·
generated from the run's gold and silver tables</div></footer>
</body></html>
""")
    return "\n".join(parts)


# ---------------------------------------------------------------- local build
def build(root: Path, lake_name: str = "lake") -> Path:
    lake, out = root / lake_name, root / "outputs/briefing"
    out.mkdir(parents=True, exist_ok=True)
    d = load(lake)
    rs = d["rs"]
    kpis(d).to_csv(out / "kpis.csv", index=False)
    top_risk(d).to_csv(out / "top_risk.csv", index=False)
    dq_summary(d).to_csv(out / "dq_summary.csv", index=False)
    log2_monthly(d).to_csv(out / "log2_monthly.csv", index=False)

    pr = out / "priorities.csv"
    if pr.exists():   # assessment run only: refresh the scores quoted beside the hand-written priorities
        p = pd.read_csv(pr)
        score = rs.set_index("summary").risk_score
        lankey = score[score.index.str.contains("SShell Canada, Lankey")].max()
        log2 = rs[rs.source_file == "Distance_log_2.pdf"].risk_score.max()
        chain = score[score.index.str.contains("Thunder Bay -> Kingston")].max()
        p["risk_score"] = [lankey, log2, chain][: len(p)] + list(p.risk_score[3:])
        p.to_csv(pr, index=False)

    html_path = out / "executive_briefing.html"
    html_path.write_text(render_html(lake), encoding="utf-8")
    return html_path


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--root", default=".", type=Path)
    ap.add_argument("--lake", default="lake")
    a = ap.parse_args(argv)
    print("wrote", build(a.root.resolve(), a.lake))


if __name__ == "__main__":
    main()
