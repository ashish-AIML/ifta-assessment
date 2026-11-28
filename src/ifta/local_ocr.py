"""Local OCR stand-in for Amazon Textract (used when running the pipeline without AWS).

Produces output in the SAME intermediate shape the Textract adapters produce, so the
downstream normalisation / DQ / confidence code is identical in both modes:

  table pages -> {"page": n, "rows": [[{"text": str, "confidence": 0-100, "bbox": [x,y,w,h]}, ...], ...]}
  receipts    -> {"lines": [{"text": str, "confidence": 0-100}], "engine": "tesseract"}
"""
from __future__ import annotations
import cv2, numpy as np, pytesseract
from concurrent.futures import ThreadPoolExecutor

SCALE = 3
NUMERIC_COLS = {1, 4, 5} | set(range(6, 19))      # start km, end km, total km, jurisdiction km/fuel


def _line_positions(projection, threshold, gap=6):
    idx = np.where(projection > threshold)[0]
    groups = []
    for i in idx:
        if groups and i - groups[-1][-1] <= gap:
            groups[-1].append(i)
        else:
            groups.append([i])
    return [int(np.mean(g)) for g in groups]


def detect_grid(gray):
    bw = cv2.adaptiveThreshold(gray, 255, cv2.ADAPTIVE_THRESH_MEAN_C, cv2.THRESH_BINARY_INV, 31, 15)
    H, W = bw.shape
    h = cv2.morphologyEx(bw, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, (W // 15, 1)))
    v = cv2.morphologyEx(bw, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, (1, H // 15)))
    rows = _line_positions(h.sum(1) / 255, W * 0.4)
    cols = _line_positions(v.sum(0) / 255, H * 0.4)
    if len(cols) == 19:                 # right border clipped by the scanner
        cols.append(W - 2)
    return rows, cols, bw


def _ocr_cell(args):
    crop, kind = args
    cfg = "--psm 7"
    if kind == "num":
        cfg += " -c tessedit_char_whitelist=0123456789"
    elif kind == "date":
        cfg += " -c tessedit_char_whitelist=0123456789/"
    d = pytesseract.image_to_data(crop, config=cfg, output_type=pytesseract.Output.DICT)
    words = [(t, float(c)) for t, c in zip(d["text"], d["conf"]) if t.strip() and float(c) >= 0]
    if not words:
        return "", 0.0
    text = " ".join(w for w, _ in words)
    conf = float(np.mean([c for _, c in words]))
    return text, conf


def ocr_table_page(image_path: str, page_no: int, workers: int = 8) -> dict:
    img = cv2.imread(image_path)
    # max of B,G,R: yellow highlighter and red reviewer ink become near-white, black print stays black
    gray = img.max(axis=2).astype(np.uint8)
    gray = cv2.resize(gray, None, fx=SCALE, fy=SCALE, interpolation=cv2.INTER_CUBIC)
    rows, cols, bw = detect_grid(gray)
    jobs, index = [], []
    for r in range(len(rows) - 1):
        for c in range(len(cols) - 1):
            y0, y1, x0, x1 = rows[r] + 6, rows[r + 1] - 6, cols[c] + 6, cols[c + 1] - 6
            if y1 <= y0 or x1 <= x0:
                continue
            ink = bw[y0:y1, x0:x1].mean() / 255
            if ink < 0.012:                       # empty cell -> skip OCR
                continue
            crop = cv2.copyMakeBorder(gray[y0:y1, x0:x1], 20, 20, 20, 20, cv2.BORDER_CONSTANT, value=255)
            kind = "text"
            if r > 0 and c in NUMERIC_COLS:
                kind = "num"
            elif r > 0 and c == 0:
                kind = "date"
            jobs.append((crop, kind))
            index.append((r, c, [x0 // SCALE, y0 // SCALE, (x1 - x0) // SCALE, (y1 - y0) // SCALE]))
    with ThreadPoolExecutor(workers) as ex:
        results = list(ex.map(_ocr_cell, jobs))
    grid = [[{"text": "", "confidence": None, "bbox": None} for _ in range(len(cols) - 1)]
            for _ in range(len(rows) - 1)]
    for (r, c, bbox), (text, conf) in zip(index, results):
        grid[r][c] = {"text": text, "confidence": round(conf, 1), "bbox": bbox}
    return {"page": page_no, "engine": "tesseract-grid", "n_rows": len(rows) - 1,
            "n_cols": len(cols) - 1, "rows": grid}


def ocr_receipt(image_path: str) -> dict:
    img = cv2.imread(image_path)
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    if gray.shape[1] < 900:
        gray = cv2.resize(gray, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
    d = pytesseract.image_to_data(gray, config="--psm 4", output_type=pytesseract.Output.DICT)
    lines = {}
    for i, t in enumerate(d["text"]):
        if not t.strip() or float(d["conf"][i]) < 0:
            continue
        key = (d["block_num"][i], d["par_num"][i], d["line_num"][i])
        lines.setdefault(key, []).append((t, float(d["conf"][i])))
    out = [{"text": " ".join(w for w, _ in ws), "confidence": round(float(np.mean([c for _, c in ws])), 1)}
           for _, ws in sorted(lines.items())]
    return {"engine": "tesseract", "lines": out}
