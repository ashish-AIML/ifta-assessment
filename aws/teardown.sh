#!/usr/bin/env bash
# Delete everything the pipeline created (empties versioned buckets first). Irreversible.
set -euo pipefail
REGION="${AWS_REGION:-ca-central-1}"; PROJECT="${PROJECT:-ifta}"; STACK="${PROJECT}-pipeline"
ACCOUNT=$(aws sts get-caller-identity --query Account --output text)
read -r -p "Type DELETE to remove stack ${STACK} and all its data: " ok; [ "$ok" = "DELETE" ] || exit 1
for b in raw-evidence data-lake athena-results access-logs artifacts; do
  B="${PROJECT}-${b}-${ACCOUNT}-${REGION}"
  aws s3api head-bucket --bucket "$B" 2>/dev/null || continue
  echo "emptying $B"
  python3 - "$B" <<'PY'
import sys, boto3
b = boto3.resource("s3").Bucket(sys.argv[1]); b.object_versions.delete(); b.objects.all().delete()
PY
done
aws cloudformation delete-stack --region "$REGION" --stack-name "$STACK"
aws cloudformation wait stack-delete-complete --region "$REGION" --stack-name "$STACK"
aws s3 rb "s3://${PROJECT}-artifacts-${ACCOUNT}-${REGION}" --force || true
aws ecr delete-repository --region "$REGION" --repository-name "${PROJECT}-evidence-ocr" --force >/dev/null 2>&1 || true
echo "Stack deleted. The KMS key is scheduled for deletion by CloudFormation (7-30 day waiting period)."
