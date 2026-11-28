#!/usr/bin/env bash
# Deploy the IFTA evidence pipeline. Run from the repository root in AWS CloudShell:
#     bash aws/deploy.sh
set -euo pipefail
REGION="${AWS_REGION:-ca-central-1}"
PROJECT="${PROJECT:-ifta}"
STACK="${PROJECT}-pipeline"
ACCOUNT=$(aws sts get-caller-identity --query Account --output text)
ARTIFACTS="${PROJECT}-artifacts-${ACCOUNT}-${REGION}"

echo "==> Account ${ACCOUNT}, region ${REGION}, stack ${STACK}"
if ! aws s3api head-bucket --bucket "$ARTIFACTS" 2>/dev/null; then
  echo "==> Creating artifact bucket ${ARTIFACTS}"
  aws s3api create-bucket --bucket "$ARTIFACTS" --region "$REGION" --create-bucket-configuration LocationConstraint="$REGION"
  aws s3api put-public-access-block --bucket "$ARTIFACTS" --public-access-block-configuration \
    BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true
  aws s3api put-bucket-encryption --bucket "$ARTIFACTS" --server-side-encryption-configuration \
    '{"Rules":[{"ApplyServerSideEncryptionByDefault":{"SSEAlgorithm":"aws:kms"},"BucketKeyEnabled":true}]}'
fi

echo "==> Building the ifta wheel (without declared dependencies)"
# Glue installs this wheel with `pip install --target`, which ignores what is already installed and would
# pull the latest pandas/pyarrow/... (no Python 3.9 wheels -> source build -> fails). The job installs pinned,
# 3.9-compatible versions via --additional-python-modules instead, so the Glue wheel declares no dependencies.
rm -rf build dist
WHEEL_SRC=$(mktemp -d)
cp -r src "$WHEEL_SRC/"
find "$WHEEL_SRC" -name __pycache__ -prune -exec rm -rf {} +
sed '/^dependencies = /d; /^\[project.optional-dependencies\]/,/^$/d' pyproject.toml > "$WHEEL_SRC/pyproject.toml"
python3 -m pip wheel --no-deps -w dist "$WHEEL_SRC" >/dev/null
rm -rf "$WHEEL_SRC"
WHEEL=$(ls dist/ifta-*.whl)
aws s3 cp "$WHEEL" "s3://${ARTIFACTS}/wheels/$(basename "$WHEEL")"
WHEEL_URI="s3://${ARTIFACTS}/wheels/$(basename "$WHEEL")"

echo "==> Building the OCR Lambda image (Tesseract + Poppler + ifta) and pushing it to ECR"
command -v docker >/dev/null || { echo "Docker is required to build the extractor image (AWS CloudShell has it)."; exit 1; }
REPO="${PROJECT}-evidence-ocr"
REGISTRY="${ACCOUNT}.dkr.ecr.${REGION}.amazonaws.com"
if ! aws ecr describe-repositories --region "$REGION" --repository-names "$REPO" >/dev/null 2>&1; then
  aws ecr create-repository --region "$REGION" --repository-name "$REPO"     --image-scanning-configuration scanOnPush=true >/dev/null
fi
# let the Lambda service (this account only) pull the image
aws ecr set-repository-policy --region "$REGION" --repository-name "$REPO" --policy-text "{\"Version\":\"2012-10-17\",
  \"Statement\":[{\"Sid\":\"LambdaPull\",\"Effect\":\"Allow\",\"Principal\":{\"Service\":\"lambda.amazonaws.com\"},
  \"Action\":[\"ecr:BatchGetImage\",\"ecr:GetDownloadUrlForLayer\"],
  \"Condition\":{\"StringLike\":{\"aws:sourceArn\":\"arn:aws:lambda:${REGION}:${ACCOUNT}:function:*\"}}}]}" >/dev/null
aws ecr get-login-password --region "$REGION" | docker login --username AWS --password-stdin "$REGISTRY" >/dev/null
BUILD_FLAGS=""
docker buildx version >/dev/null 2>&1 && BUILD_FLAGS="--provenance=false"   # Lambda rejects attestation manifests
docker build $BUILD_FLAGS --platform linux/amd64 -f aws/lambda/evidence_extractor/Dockerfile -t "${REGISTRY}/${REPO}:latest" .
docker push "${REGISTRY}/${REPO}:latest"
DIGEST=$(aws ecr describe-images --region "$REGION" --repository-name "$REPO" --image-ids imageTag=latest   --query "imageDetails[0].imageDigest" --output text)
IMAGE_URI="${REGISTRY}/${REPO}@${DIGEST}"
echo "    image: ${IMAGE_URI}"

echo "==> Packaging (uploads the Glue script and Step Functions definition)"
aws cloudformation package --region "$REGION" \
  --template-file aws/cloudformation/ifta-pipeline.yaml \
  --s3-bucket "$ARTIFACTS" --s3-prefix cfn \
  --output-template-file aws/cloudformation/packaged.yaml

echo "==> Deploying stack (takes ~3-5 minutes)"
aws cloudformation deploy --region "$REGION" --stack-name "$STACK" \
  --template-file aws/cloudformation/packaged.yaml \
  --capabilities CAPABILITY_IAM CAPABILITY_NAMED_IAM --no-fail-on-empty-changeset \
  --parameter-overrides ProjectName="$PROJECT" ArtifactBucketName="$ARTIFACTS" WheelS3Uri="$WHEEL_URI"     ExtractorImageUri="$IMAGE_URI"

LAKE=$(aws cloudformation describe-stacks --region "$REGION" --stack-name "$STACK" --query "Stacks[0].Outputs[?OutputKey=='LakeBucket'].OutputValue" --output text)
echo "==> Uploading business reference data to s3://${LAKE}/config/reference/"
aws s3 cp data/reference/ "s3://${LAKE}/config/reference/" --recursive
echo
aws cloudformation describe-stacks --region "$REGION" --stack-name "$STACK" --query "Stacks[0].Outputs" --output table
echo "Done. Next: upload evidence ->  aws s3 cp data/raw/ s3://<RawBucket>/evidence/ --recursive"
