"""One Lambda, several small actions, called by the Step Functions workflow.
Runs as a container image (see Dockerfile): Tesseract + Poppler + the ifta package, so the OCR
is the SAME code the local pipeline runs (ifta.local_ocr, ifta.ingest.explode_pdf).

Actions
  register      hash the uploaded file, write a manifest entry, decide the document type
  explode_docx  copy each image embedded in a .docx to the lake
  explode_pdf   split a scanned PDF into one image per page (pdfimages) and copy them to the lake
  ocr_receipt   Tesseract line OCR of one receipt image  -> bronze/ocr/receiptNN.json
  ocr_log_page  Tesseract grid-cell OCR of one log page  -> bronze/ocr/log_pageNN.json

Object names match the local pipeline's cache (lake/bronze/...), so the Glue job runs
ifta.pipeline with ocr_source="precomputed" and reads these files instead of re-running OCR.
"""
import hashlib, io, json, os, re, tempfile, zipfile, datetime as dt
from pathlib import Path
import boto3

from ifta.ingest import explode_pdf as _explode_pdf_local
from ifta.local_ocr import ocr_receipt as _ocr_receipt, ocr_table_page as _ocr_table_page

s3 = boto3.client("s3")
LAKE = os.environ["LAKE_BUCKET"]
TYPES = {".docx": "fuel_receipt_bundle", ".pdf": "scanned_distance_log", ".xlsx": "spreadsheet_distance_log"}


def _stem(key):
    return os.path.splitext(os.path.basename(key))[0]


def _put_json(key, obj):
    s3.put_object(Bucket=LAKE, Key=key, Body=json.dumps(obj, default=str, indent=1).encode())


def register(e):
    obj = s3.get_object(Bucket=e["bucket"], Key=e["key"])
    h = hashlib.sha256()
    for chunk in iter(lambda: obj["Body"].read(1 << 20), b""):
        h.update(chunk)
    ext = os.path.splitext(e["key"])[1].lower()
    entry = {"source_file": os.path.basename(e["key"]), "s3_uri": f"s3://{e['bucket']}/{e['key']}",
             "version_id": obj.get("VersionId"), "source_sha256": h.hexdigest(), "bytes": obj["ContentLength"],
             "doc_type": TYPES.get(ext, "unsupported"),
             "ingested_utc": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")}
    s3.put_object(Bucket=LAKE, Key=f"manifest/{entry['source_sha256']}.json", Body=json.dumps(entry).encode())
    return {**e, **entry}


def explode_docx(e):
    data = s3.get_object(Bucket=e["bucket"], Key=e["key"])["Body"].read()
    out = []
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        rels = z.read("word/_rels/document.xml.rels").decode()
        rid = dict(re.findall(r'Id="(rId\d+)"[^>]*Target="(media/[^"]+)"', rels))
        rid.update({k: v for v, k in re.findall(r'Target="(media/[^"]+)"[^>]*Id="(rId\d+)"', rels)})
        order = re.findall(r'r:embed="(rId\d+)"', z.read("word/document.xml").decode())
        for i, r in enumerate(order, 1):
            target = "word/" + rid[r]
            child_key = f"bronze/children/receipts/{_stem(e['key'])}__{i:02d}__{os.path.basename(target)}"
            s3.put_object(Bucket=LAKE, Key=child_key, Body=z.read(target))
            out.append({"bucket": LAKE, "key": child_key, "parent": e["key"], "source_ref": target, "position": i})
    return {"children": out}


def explode_pdf(e):
    with tempfile.TemporaryDirectory() as tmp:
        pdf = Path(tmp) / os.path.basename(e["key"])
        s3.download_file(e["bucket"], e["key"], str(pdf))
        out = []
        for c in _explode_pdf_local(pdf, Path(tmp) / "pages"):
            child_key = f"bronze/children/log_pages/{Path(c['child_path']).name}"
            s3.upload_file(c["child_path"], LAKE, child_key)
            out.append({"bucket": LAKE, "key": child_key, "parent": e["key"], "source_ref": c["source_ref"],
                        "position": c["position"]})
    return {"children": out}


def _ocr_child(e, fn, out_key, *extra):
    with tempfile.TemporaryDirectory() as tmp:
        local = Path(tmp) / os.path.basename(e["key"])
        s3.download_file(e["bucket"], e["key"], str(local))
        result = fn(str(local), *extra)
    _put_json(out_key, result)
    return {"ocr_output": out_key}


def ocr_receipt(e):
    return _ocr_child(e, _ocr_receipt, f"bronze/ocr/receipt{int(e['position']):02d}.json")


def ocr_log_page(e):
    return _ocr_child(e, _ocr_table_page, f"bronze/ocr/log_page{int(e['position']):02d}.json", int(e["position"]))


ACTIONS = {f.__name__: f for f in (register, explode_docx, explode_pdf, ocr_receipt, ocr_log_page)}


def handler(event, context):
    return ACTIONS[event["action"]](event)
