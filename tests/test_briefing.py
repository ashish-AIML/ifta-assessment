"""The HTML briefing is built from the run's tables, not hand-written. Run:  PYTHONPATH=src python -m pytest -q tests"""
import sys, pathlib, json, shutil
ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
import pandas as pd
from ifta.briefing import render_html, auto_priorities, load

LAKE, LAKE_OCR = ROOT / "lake", ROOT / "lake_ocr_only"


def test_html_reflects_the_run():
    summ = json.loads((LAKE / "gold/run_summary.json").read_text())
    h = render_html(LAKE)
    assert h.startswith("<!doctype html>") and summ["run_id"] in h
    assert f"<dt>High-priority records</dt><dd>{summ['risk_tiers']['HIGH']}</dd>" in h
    assert "human review applied" in h and "NOT applied" not in h
    assert "<script" not in h and "http" not in h          # self-contained: no scripts, no external requests


def test_machine_only_run_is_labelled():
    h = render_html(LAKE_OCR)
    assert "NOT applied" in h and "Human review was not applied" in h


def test_priorities_come_from_flags_one_per_document():
    pri = auto_priorities(load(LAKE))
    assert 1 <= len(pri) <= 3
    assert len({p["source_file"] for p in pri}) == len(pri)
    assert [p["risk_score"] for p in pri] == sorted((p["risk_score"] for p in pri), reverse=True)
    assert all(p["risk_tier"] in ("HIGH", "MEDIUM") and p["follow_up"] for p in pri)


def test_new_run_changes_the_page_and_text_is_escaped(tmp_path):
    lake = tmp_path / "lake"
    for sub in ("gold", "silver"):
        shutil.copytree(LAKE / sub, lake / sub)
    rs = pd.read_parquet(lake / "gold/risk_scores.parquet")
    rs.loc[rs.index[:5], "risk_tier"] = "HIGH"
    rs.loc[rs.index[0], "summary"] = "<b>injected</b> & co"
    rs.to_parquet(lake / "gold/risk_scores.parquet", index=False)
    summ = json.loads((lake / "gold/run_summary.json").read_text())
    summ["risk_tiers"]["HIGH"], summ["run_id"] = 5, "TESTRUN-1"
    (lake / "gold/run_summary.json").write_text(json.dumps(summ))
    h = render_html(lake)
    assert "<dd>5</dd>" in h and "TESTRUN-1" in h
    assert "<b>injected</b>" not in h and "&lt;b&gt;injected&lt;/b&gt; &amp; co" in h
