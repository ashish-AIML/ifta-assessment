"""Place normalisation. Raw text is always kept; corrections are recorded, never silent."""
from __future__ import annotations
import re, difflib

GAZETTEER = {  # city -> province (subset needed for this evidence; production: Amazon Location Service / GeoNames)
    "abbotsford": "BC", "acheson": "AB", "agassiz": "BC", "barrie": "ON", "barriere": "BC", "brandon": "MB",
    "brooks": "AB", "burnaby": "BC", "caledon": "ON", "calgary": "AB", "chetwynd": "BC", "clairmont": "AB",
    "coldstream": "BC", "consort": "AB", "dawson creek": "BC", "edmonton": "AB", "fort saskatchewan": "AB",
    "fort st. john": "BC", "fox creek": "AB", "grande prairie": "AB", "hanna": "AB", "hinton": "AB", "hope": "BC",
    "jasper": "AB", "kamloops": "BC", "kelowna": "BC", "kingston": "ON", "lacombe": "AB", "langley": "BC",
    "manning": "AB", "nisku": "AB", "prince albert": "SK", "prince george": "BC", "red deer": "AB",
    "regina": "SK", "saskatoon": "SK", "spruce grove": "AB", "sudbury": "ON", "surrey": "BC",
    "thunder bay": "ON", "valemount": "BC", "valleyview": "AB", "vermilion": "AB", "wainwright": "AB",
    "whitecourt": "AB", "williams lake": "BC", "willowdale": "ON", "winnipeg": "MB",
}
ALIASES = {"fsj": "fort st. john", "fort st. jhon": "fort st. john", "fort st jhon": "fort st. john",
           "gp": "grande prairie", "pg": "prince george", "edm": "edmonton", "edm.": "edmonton",
           "fort sask": "fort saskatchewan", "barrier": "barriere"}
PROVINCES = {"AB", "BC", "SK", "MB", "ON", "QC", "YT"}


def _canon_one(token: str):
    t = re.sub(r"[^a-z. ]", "", token.lower()).strip().rstrip(".").strip()
    t = re.sub(r"\s+", " ", t)
    if not t:
        return None, None, False
    if t in ALIASES:
        return ALIASES[t], "alias", True
    if t in GAZETTEER:
        return t, "exact", False
    m = difflib.get_close_matches(t, list(GAZETTEER) + list(ALIASES), n=1, cutoff=0.75)
    if m:
        c = ALIASES.get(m[0], m[0])
        return c, "fuzzy", True
    return t, "unknown", False


def normalise_place(raw: str | None) -> dict:
    """'Nisku to Fort Sask,' -> waypoints ['nisku','fort saskatchewan'], first/last, provinces."""
    if raw is None or str(raw).strip() == "":
        return {"raw": raw, "waypoints": [], "first": None, "last": None, "provinces": [], "corrected": False, "unknown": False}
    s = str(raw)
    explicit_prov = [p for p in re.findall(r"\b([A-Z]{2})\b", s) if p in PROVINCES]
    s = re.sub(r",?\s*\b(AB|BC|SK|MB|ON|QC|YT)\b\.?", "", s)
    parts = [p for p in re.split(r"\s+to\s+|,", s, flags=re.I) if p.strip()]
    wps, corrected, unknown = [], False, False
    for p in parts:
        c, how, corr = _canon_one(p)
        if c:
            wps.append(c); corrected |= corr; unknown |= how == "unknown"
    provs = [GAZETTEER.get(w) for w in wps]
    if explicit_prov and wps and provs[-1] is None:
        provs[-1] = explicit_prov[-1]
    return {"raw": raw, "waypoints": wps, "first": wps[0] if wps else None, "last": wps[-1] if wps else None,
            "provinces": provs, "corrected": corrected, "unknown": unknown, "explicit_provinces": explicit_prov}
