"""Convert Amazon Textract responses into the engine-neutral shapes used by extract.py.

* AnalyzeExpense  (receipts)       -> {"engine": "textract-expense", "lines": [...], "summary_fields": {...}}
* AnalyzeDocument FeatureTypes=["TABLES"] / StartDocumentAnalysis (scanned logs)
                                   -> [{"page": n, "engine": "textract-tables", "rows": grid}, ...]

Textract confidences are 0-100, the same scale as Tesseract, so confidence.py treats both alike.
"""
from __future__ import annotations

# Textract expense field type -> our field name
EXPENSE_MAP = {"INVOICE_RECEIPT_ID": "invoice_no", "INVOICE_RECEIPT_DATE": "date", "VENDOR_NAME": "vendor",
               "TOTAL": "total", "TAX": "tax_gst", "CITY": "city", "STATE": "province"}


def expense_to_lines(resp: dict) -> dict:
    lines, summary = [], {}
    for doc in resp.get("ExpenseDocuments", []):
        for b in doc.get("Blocks", []):
            if b.get("BlockType") == "LINE":
                lines.append({"text": b.get("Text", ""), "confidence": round(b.get("Confidence", 0.0), 1)})
        for sf in doc.get("SummaryFields", []):
            t = sf.get("Type", {}).get("Text")
            vd = sf.get("ValueDetection", {})
            if t in EXPENSE_MAP and vd.get("Text"):
                summary[EXPENSE_MAP[t]] = {"text": vd["Text"], "confidence": round(vd.get("Confidence", 0.0), 1)}
        for grp in doc.get("LineItemGroups", []):
            for li in grp.get("LineItems", []):
                for f in li.get("LineItemExpenseFields", []):
                    vd = f.get("ValueDetection", {})
                    if vd.get("Text"):
                        lines.append({"text": f"{f.get('Type', {}).get('Text', '')} {vd['Text']}",
                                      "confidence": round(vd.get("Confidence", 0.0), 1)})
    return {"engine": "textract-expense", "lines": lines, "summary_fields": summary}


def tables_to_grids(resp_pages: list[dict]) -> list[dict]:
    """resp_pages: list of GetDocumentAnalysis result pages (or one AnalyzeDocument response)."""
    blocks = [b for r in resp_pages for b in r.get("Blocks", [])]
    by_id = {b["Id"]: b for b in blocks}
    out = []
    for t in (b for b in blocks if b["BlockType"] == "TABLE"):
        cells = [by_id[i] for rel in t.get("Relationships", []) if rel["Type"] == "CHILD" for i in rel["Ids"]]
        cells = [c for c in cells if c["BlockType"] == "CELL"]
        if not cells:
            continue
        nr = max(c["RowIndex"] for c in cells); nc = max(c["ColumnIndex"] for c in cells)
        grid = [[{"text": "", "confidence": None, "bbox": None} for _ in range(nc)] for _ in range(nr)]
        for c in cells:
            words = [by_id[i] for rel in c.get("Relationships", []) if rel["Type"] == "CHILD" for i in rel["Ids"]]
            words = [w for w in words if w["BlockType"] == "WORD"]
            bb = c.get("Geometry", {}).get("BoundingBox", {})
            grid[c["RowIndex"] - 1][c["ColumnIndex"] - 1] = {
                "text": " ".join(w["Text"] for w in words),
                "confidence": round(min([w["Confidence"] for w in words] or [c.get("Confidence", 0.0)]), 1),
                "bbox": [bb.get("Left"), bb.get("Top"), bb.get("Width"), bb.get("Height")]}
        out.append({"page": t.get("Page", 1), "engine": "textract-tables", "n_rows": nr, "n_cols": nc, "rows": grid})
    return out
