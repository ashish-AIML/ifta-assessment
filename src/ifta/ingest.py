"""Ingestion: register raw files in a manifest and split container documents into child objects.

* .docx  -> each embedded image becomes a child object (parent sha + embedded path kept)
* .pdf   -> each page image becomes a child object (scanned PDFs have no text layer)
* .xlsx  -> parsed natively (no OCR needed)

In AWS this is the ``ingest_router`` Lambda triggered by S3 -> EventBridge.
"""
from __future__ import annotations
import io, zipfile, re, subprocess, tempfile, shutil
from pathlib import Path
from .lineage import sha256_file, sha256_bytes, now_utc

DOC_TYPES = {".docx": "fuel_receipt_bundle", ".pdf": "scanned_distance_log", ".xlsx": "spreadsheet_distance_log"}


def register(raw_dir: Path) -> list[dict]:
    manifest = []
    for p in sorted(raw_dir.iterdir()):
        if p.suffix.lower() not in DOC_TYPES:
            continue
        manifest.append({
            "source_file": p.name, "source_sha256": sha256_file(p), "bytes": p.stat().st_size,
            "doc_type": DOC_TYPES[p.suffix.lower()], "ingested_utc": now_utc(),
            "s3_uri": f"s3://<raw-bucket>/evidence/{p.name}",
        })
    return manifest


def explode_docx(path: Path, out_dir: Path) -> list[dict]:
    """Extract embedded images in document order (order of r:embed references in document.xml)."""
    out_dir.mkdir(parents=True, exist_ok=True)
    children = []
    with zipfile.ZipFile(path) as z:
        rels = z.read("word/_rels/document.xml.rels").decode()
        rid_to_target = dict(re.findall(r'Id="(rId\d+)"[^>]*Target="(media/[^"]+)"', rels))
        rid_to_target.update({k: v for v, k in re.findall(r'Target="(media/[^"]+)"[^>]*Id="(rId\d+)"', rels)})
        order = re.findall(r'r:embed="(rId\d+)"', z.read("word/document.xml").decode())
        for i, rid in enumerate(order, start=1):
            target = "word/" + rid_to_target[rid]
            data = z.read(target)
            child = out_dir / f"{path.stem}__{i:02d}__{Path(target).name}"
            child.write_bytes(data)
            children.append({"parent_file": path.name, "source_ref": target, "position": i,
                             "child_path": str(child), "child_sha256": sha256_bytes(data)})
    return children


def explode_pdf(path: Path, out_dir: Path) -> list[dict]:
    out_dir.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp())
    subprocess.run(["pdfimages", "-j", str(path), str(tmp / "p")], check=True)
    children = []
    for i, f in enumerate(sorted(tmp.glob("p-*.jpg")), start=1):
        child = out_dir / f"{path.stem}__page{i:02d}.jpg"
        shutil.move(str(f), child)
        children.append({"parent_file": path.name, "source_ref": f"page {i}", "position": i,
                         "child_path": str(child), "child_sha256": sha256_file(child)})
    shutil.rmtree(tmp)
    return children
