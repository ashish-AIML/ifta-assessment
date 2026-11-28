"""Field- and record-level extraction confidence.

Confidence answers ONE question: "how sure are we that the curated value is what the
source document actually says?"  It does NOT say whether the document is truthful -
that is the job of the separate *risk* score (anomaly.py).  Keeping the two apart is what
lets us tell an OCR problem from a business anomaly.

Field confidence (0-1) =
    base(source kind, engine score)
    -> reconciled with human review (A2I) if available
    x penalties (handwritten, reviewer-marked illegible, failed format/range validation)

Record confidence = weighted mean of the record's critical fields (a missing critical
field counts as 0), times a document-quality factor.  Bands:
    HIGH   >= 0.85  : use as-is
    MEDIUM 0.60-0.85: usable; spot-check before relying on it in an assessment
    LOW    <  0.60  : do not rely on it without looking at the source image
"""
from __future__ import annotations
import math

BASE = {"native_cell": 0.98, "native_formula": 0.95, "native_text_date": 0.90}
HIGH, MEDIUM = 0.85, 0.60


def _num(x):
    try:
        if x is None or (isinstance(x, float) and math.isnan(x)) or x == "":
            return None
        return float(x)
    except (TypeError, ValueError):
        return None


def values_match(a, b) -> bool:
    if a is None or b is None:
        return False
    na, nb = _num(a), _num(b)
    if na is not None and nb is not None:
        return abs(na - nb) <= max(0.005 * abs(nb), 0.011)
    norm = lambda s: "".join(ch for ch in str(s).lower() if ch.isalnum())
    sa, sb = norm(a), norm(b)
    return bool(sa) and (sa == sb or sa in sb or sb in sa)


def score_field(*, source_kind: str, machine_value=None, machine_conf: float | None = None,
                review_present: bool = False, review_value=None, handwritten=False,
                illegible=False, validation_ok=True) -> dict:
    """Return final value, where it came from, confidence and whether OCR disagreed with review."""
    if source_kind in BASE:
        base = BASE[source_kind]
    else:  # OCR engines report 0-100
        base = (machine_conf or 0) / 100 if machine_value not in (None, "") else 0.0

    extraction_error = False
    if review_present and review_value not in (None, ""):
        if machine_value in (None, ""):
            final, src, conf = review_value, "human_review (machine missed)", 0.90
        elif values_match(machine_value, review_value):
            final, src, conf = review_value, "machine_confirmed_by_review", max(base, 0.97)
        else:
            final, src, conf = review_value, "human_review_override", 0.90
            extraction_error = True
    elif review_present:                      # reviewer says the field is not on the document
        final, src, conf = None, "absent_on_document", None
        extraction_error = machine_value not in (None, "")
    else:
        final, src = machine_value, ("native" if source_kind in BASE else "machine_only")
        conf = base if machine_value not in (None, "") else None

    if conf is not None:
        if handwritten:
            conf *= 0.90
        if illegible:
            conf = min(conf, 0.40)
        if not validation_ok:
            conf *= 0.60
        conf = round(min(conf, 0.99), 3)
    return {"final_value": final, "value_source": src, "field_confidence": conf,
            "extraction_error": extraction_error}


def record_confidence(field_scores: dict[str, float | None], weights: dict[str, float],
                      doc_quality: float = 1.0) -> float:
    num = den = 0.0
    for f, w in weights.items():
        c = field_scores.get(f)
        num += w * (c if c is not None else 0.0)
        den += w
    return round(doc_quality * num / den, 3) if den else 0.0


def band(c: float) -> str:
    return "HIGH" if c >= HIGH else ("MEDIUM" if c >= MEDIUM else "LOW")
