"""AWS Glue Python-shell job: run the ifta pipeline against S3 and publish silver/gold tables.

1. download raw evidence, the extractor Lambda's Tesseract OCR JSON + page images (bronze), reference config
   and (optional) human-review files to /tmp
2. ifta.pipeline.run(ocr_source="precomputed")  - identical code to the local run; reads the Lambda's OCR
   output instead of running Tesseract (Glue Python shell has no Tesseract binary)
3. upload curated Parquet: silver/<table>/, gold/<table>/ (current snapshot, partitioned where useful)
   plus an immutable copy under history/run_id=<id>/ (lineage: every published number can be traced
   back to the run, code version and inputs that produced it)
4. publish the executive briefing (self-contained HTML rendered from this run's tables):
   history/run_id=<id>/briefing/index.html (archive), then briefing/latest/index.html - written LAST, so a run
   that fails anywhere before this point leaves the previous successful report in place
5. start the Glue crawler so Athena sees new tables/columns
"""
import sys, json, shutil
from pathlib import Path
import boto3
import pandas as pd
from awsglue.utils import getResolvedOptions

from ifta.pipeline import run
from ifta.briefing import render_html

args = getResolvedOptions(sys.argv, ["RAW_BUCKET", "LAKE_BUCKET", "CRAWLER_NAME", "HUMAN_REVIEW"])
s3 = boto3.client("s3")
ROOT = Path("/tmp/ifta")
shutil.rmtree(ROOT, ignore_errors=True)
PARTITION = {"trips": ["source_system"], "trip_features": ["source_system"], "risk_scores": ["record_type"]}


def download(bucket, prefix, dest: Path, strip):
    n = 0
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
        for o in page.get("Contents", []):
            if o["Key"].endswith("/"):
                continue
            target = dest / o["Key"][len(strip):]
            target.parent.mkdir(parents=True, exist_ok=True)
            s3.download_file(bucket, o["Key"], str(target)); n += 1
    return n


def delete_prefix(bucket, prefix):
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
        keys = [{"Key": o["Key"]} for o in page.get("Contents", [])]
        if keys:
            s3.delete_objects(Bucket=bucket, Delete={"Objects": keys})


print("raw files:", download(args["RAW_BUCKET"], "evidence/", ROOT / "data/raw", "evidence/"))
print("ocr json:", download(args["LAKE_BUCKET"], "bronze/ocr/", ROOT / "lake/bronze/ocr", "bronze/ocr/"))
print("log page images:", download(args["LAKE_BUCKET"], "bronze/children/log_pages/",
                                   ROOT / "lake/bronze/children/log_pages", "bronze/children/log_pages/"))
print("reference:", download(args["LAKE_BUCKET"], "config/reference/", ROOT / "data/reference", "config/reference/"))
n_review = download(args["LAKE_BUCKET"], "reviewed/", ROOT / "data/reviewed", "reviewed/")
use_review = args["HUMAN_REVIEW"] == "true" or (args["HUMAN_REVIEW"] == "auto" and n_review > 0)
print("review files:", n_review, "-> human review", "ON" if use_review else "OFF")

summary = run(ROOT, ocr_source="precomputed", use_review=use_review)
run_id = summary["run_id"]
# render before publishing anything: a report bug fails the job before the lake or the report changes
briefing_html = render_html(ROOT / "lake").encode("utf-8")

lake = args["LAKE_BUCKET"]
for layer in ("silver", "gold", "lineage"):
    for f in sorted((ROOT / "lake" / layer).glob("*.parquet")):
        table = f.stem
        df = pd.read_parquet(f)
        out = ROOT / "publish" / layer / table
        shutil.rmtree(out, ignore_errors=True)
        if PARTITION.get(table):                                         # e.g. trips/source_system=.../part.parquet
            df.to_parquet(out, partition_cols=PARTITION[table], index=False)
        else:
            out.mkdir(parents=True)
            df.to_parquet(out / "part-0000.parquet", index=False)
        delete_prefix(lake, f"{layer}/{table}/")                        # replace current snapshot
        for p in out.rglob("*.parquet"):
            rel = p.relative_to(ROOT / "publish").as_posix()
            s3.upload_file(str(p), lake, rel)
            s3.upload_file(str(p), lake, f"history/run_id={run_id}/{rel}")
s3.put_object(Bucket=lake, Key="gold/_run_summary/latest.json", Body=json.dumps(summary, default=str).encode())
s3.put_object(Bucket=lake, Key=f"history/run_id={run_id}/run_summary.json", Body=json.dumps(summary, default=str).encode())
HTML = {"ContentType": "text/html; charset=utf-8", "CacheControl": "no-cache"}
s3.put_object(Bucket=lake, Key=f"history/run_id={run_id}/briefing/index.html", Body=briefing_html, **HTML)
s3.put_object(Bucket=lake, Key="briefing/latest/index.html", Body=briefing_html, **HTML,
              Metadata={"run-id": run_id, "human-review": str(bool(summary.get("human_review"))).lower()})
print(f"briefing: s3://{lake}/briefing/latest/index.html (archived under history/run_id={run_id}/briefing/)")
boto3.client("glue").start_crawler(Name=args["CRAWLER_NAME"])
print("published run", run_id)
