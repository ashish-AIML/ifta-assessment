"""OPTIONAL (phase 2): send low/medium-confidence receipts to an Amazon A2I human review loop.

Prerequisites (console, once): SageMaker > Augmented AI > create a private work team and a
human review workflow (flow definition) that uses receipt_review_template.html.
Usage:  python aws/a2i/start_review.py --flow-arn <arn> --lake <lake-bucket>
"""
import argparse, io, json, uuid
import boto3, pandas as pd

ap = argparse.ArgumentParser()
ap.add_argument("--flow-arn", required=True)
ap.add_argument("--lake", required=True)
ap.add_argument("--max-confidence", type=float, default=0.85)
a = ap.parse_args()
s3, a2i = boto3.client("s3"), boto3.client("sagemaker-a2i-runtime")


def read(key):
    return pd.read_parquet(io.BytesIO(s3.get_object(Bucket=a.lake, Key=key)["Body"].read()))


fuel = read("silver/fuel_purchases/part-0000.parquet")
fields = read("silver/extraction_fields/part-0000.parquet")
for r in fuel[fuel.record_confidence < a.max_confidence].itertuples():
    f = fields[fields.record_id == r.fuel_txn_id]
    payload = {"image_url": f"s3://{a.lake}/{r.evidence_image}",
               "record_id": r.fuel_txn_id, "source_ref": r.source_ref,
               "fields": [{"name": x.field, "machine_value": x.machine_value or "", "confidence": x.machine_conf}
                          for x in f.itertuples()]}
    a2i.start_human_loop(HumanLoopName=f"rcpt-{uuid.uuid4().hex[:12]}", FlowDefinitionArn=a.flow_arn,
                         HumanLoopInput={"InputContent": json.dumps(payload)})
    print("sent for review:", r.source_ref, r.record_confidence)
