# AWS deployment: lessons learned

Lessons from deploying the IFTA evidence pipeline (S3, Lambda, Step Functions, Glue, Athena, CloudFormation) to a new AWS account. Each lesson is written as a general rule for future AWS deployments, then shows how it came up in this project.

---

## Pre-deployment checklist

Run through this before the first `deploy`. Most of the time lost on this project would have been saved by these checks.

- [ ] **Know whose rules apply to the account.** Run `aws organizations describe-organization`. If it returns an organization, service control policies (SCPs) can block actions no matter what your IAM role allows. See [lesson 1](#1-find-the-accounts-guardrails-before-you-design).
- [ ] **Smoke-test every managed service the design depends on** with one cheap CLI call in the target region (Textract, SageMaker, Bedrock, and so on). Do this before writing code around it.
- [ ] **Confirm the account plan.** A free-plan account can have services blocked entirely.
- [ ] **Choose the region on purpose**, and write down why (data residency, service availability, cost).
- [ ] **Lint the template:** `cfn-lint template.yaml`.
- [ ] **Put the project under git** before changing it, so every change can be reviewed and reverted.
- [ ] **Run the pipeline locally first.** Where possible, test each cloud component's code against fake inputs.
- [ ] **Set a budget alert** in Billing before creating anything.

---

## 1. Account and permissions

### 1. Find the account's guardrails before you design

**Rule:** An *explicit deny* in a service control policy beats every IAM *allow*. You can't fix it by changing your role, the stack's roles, or the template.

**How to recognise it:** the error names a policy ARN under `organizations`:

```
... is not authorized to perform: textract:AnalyzeExpense with an explicit deny in a service control policy:
arn:aws:organizations::<mgmt-account>:policy/o-xxxx/service_control_policy/p-xxxx
```

**What to do:**
1. Check whether the account is in an organization, and who manages it:
   ```bash
   aws organizations describe-organization --query "Organization.[Id,MasterAccountId,MasterAccountEmail]" --output text
   ```
2. A member account can't read the policy (`DescribePolicy` → `AccessDenied`). Only the management account can view or change it.
3. If you don't control the management account, ask its owner for an exception. Don't try to get around it.

**In this project:** the account was a **free-plan "project" account** inside an AWS-managed organization. One SCP blocked `s3:CreateBucket` in `ca-central-1`. Another blocked **all Textract calls**, so the extraction Lambda failed at runtime, *after* a successful deploy. Neither policy could be edited. We worked around them by changing region and replacing Textract with Tesseract.

**Lesson:** the deploy succeeding doesn't mean the services work. Blocked services only fail when they're first called, so smoke-test them before building around them.

### 2. Changing region to escape a block is a decision, not a fix

**Rule:** If one region is blocked, moving to another may work technically. But it may bypass a control someone set on purpose, and it changes where the data lives.

**In this project:** the design used `ca-central-1` so Canadian data stays in Canada. Moving to `us-east-2` got past the bucket block, but it also gave up that data-residency choice. That's acceptable for a reference deployment with sample data, but not for real Protected data.

**What to do:** confirm with whoever owns the account or the data before switching regions, and record the decision. Then set the region explicitly every time (`export AWS_REGION=...`). Scripts often fall back to a default region you no longer use.

---

## 2. CloudFormation

### 3. Look for the first `CREATE_FAILED` or `UPDATE_FAILED`. The rest is noise

**Rule:** When a stack fails, most events say `Resource creation cancelled` / `Resource update cancelled` or show the rollback. Only the first `CREATE_FAILED` or `UPDATE_FAILED` with a real message is the cause. The default `describe-stack-events` output is long and paginated, so the cause scrolls out of view.

```bash
aws cloudformation describe-stack-events --stack-name <stack> \
  --query "StackEvents[?contains(ResourceStatus,'FAILED')].[LogicalResourceId,ResourceStatusReason]" --output text
```

### 4. A stack in `ROLLBACK_COMPLETE` must be deleted before you redeploy

**Rule:** A stack whose first creation failed ends in `ROLLBACK_COMPLETE`, and CloudFormation can't update it. Delete it and wait before you deploy again:

```bash
aws cloudformation delete-stack --stack-name <stack>
aws cloudformation wait stack-delete-complete --stack-name <stack>
```

### 5. IAM *managed* policies need `Version: "2012-10-17"`

**Rule:** Inline role policies accept a missing `Version` field, but `AWS::IAM::ManagedPolicy` doesn't:

```
Policy document must be version 2012-10-17 or greater.
```

**What to do:** always write `Version: "2012-10-17"` in every policy document. `cfn-lint` catches this before deploy.

### 6. Custom-named resources can't be replaced in place

**Rule:** Some property changes need *replacement* (for example, changing a Lambda's `PackageType` from Zip to Image). CloudFormation creates the new resource before deleting the old one. If you set a fixed name (`FunctionName`, `BucketName`, and so on), the new resource clashes with the old one and the update fails.

**What to do:** before such a change, check the property's *Update requires* entry in the CloudFormation docs. If it says *Replacement*, give the resource a new name, or don't hard-code names unless you need them.

**In this project:** the Lambda was renamed from `ifta-evidence-extractor` to `ifta-evidence-ocr` when it became a container image.

It happened again with a small text change. Editing the `Description` of the managed policy `ifta-auditor-read-only` requires replacement. The update failed with *A policy called ifta-auditor-read-only already exists* (`AlreadyExists`), the stack rolled back to `UPDATE_ROLLBACK_COMPLETE`, and the Lambda and Glue role updates in the same change set were cancelled. The fix was to restore the original description. Permission changes in `PolicyDocument` update in place, so they went through on the next deploy. A comment in the template now warns against editing it.

### 7. Make redeploys idempotent

- Use `aws cloudformation deploy --no-fail-on-empty-changeset`. Without it, a redeploy with no template changes exits with an error, so a script running under `set -e` stops before its later steps.
- Reference container images **by digest** (`repo@sha256:...`), not `:latest`. Otherwise CloudFormation sees no change and keeps running the old image.
- Create things the stack depends on before it exists (the artifact bucket, the ECR repository and image) in the deploy script, and make that step skip when they already exist.

---

## 3. Lambda

### 8. Code that needs system binaries belongs in a container image

**Rule:** A zip Lambda only has Python and the AWS SDK. Anything that needs an OS-level binary (Tesseract, Poppler, ffmpeg, LibreOffice) should ship as a **container image** from ECR.

**What worked:**
- A Debian `python:3.12-slim` base image, using `apt-get install` for the binaries and `awslambdaric` as the entrypoint. Amazon Linux base images often lack packages like Tesseract.
- Installing the project's own package into the image, so the Lambda runs **the same code** as the local pipeline.
- `docker build --provenance=false` (when buildx is present). Lambda rejects image manifests that carry build attestations.
- An ECR repository policy that lets `lambda.amazonaws.com` pull (`ecr:BatchGetImage`, `ecr:GetDownloadUrlForLayer`), scoped to your account's functions.
- More memory gives more vCPU. CPU-heavy work like OCR needs memory raised (we used 3008 MB) and a longer timeout (up to 900 s).

### 9. Remove permissions you no longer use

When you drop a service (Textract here), remove its actions from the role too. Least privilege applies after design changes as well.

---

## 4. Glue (Python shell jobs)

### 10. `--extra-py-files` wheels must not declare dependencies

**Rule:** Glue installs `--extra-py-files` wheels with `pip install --target=...`, and `--target` **ignores packages already installed**. Any `Requires-Dist` in the wheel is installed again from PyPI at the latest version. On Glue's **Python 3.9**, the latest version may have no prebuilt wheel, so pip tries to compile from source. That fails with no compiler:

```
error: command 'cmake' failed: No such file or directory
ERROR: Failed building wheel for pyarrow
CommandFailedException: ...ifta-1.0.0-py3-none-any.whl installation failed
```

**What to do:**
- Build a **dependency-free wheel** for Glue. Strip `dependencies` from a copy of `pyproject.toml` at build time, and keep the real one for local installs.
- Pin every third-party library in `--additional-python-modules` to versions that have Python 3.9 wheels.
- The full pip log is in CloudWatch, under `/aws-glue/python-jobs/error` → log stream = the job run ID. The `ErrorMessage` field alone is too vague to debug.

### 11. Glue can't run what Lambda runs

The Glue Python shell has no system binaries either. If one step needs OCR (or any binary), run it in the container Lambda, write the results to S3, and have Glue **read** them. We added a `precomputed` mode for this, which errors clearly when the expected output is missing instead of trying to compute it.

---

## 5. Data and security

### 12. Verify encryption bucket by bucket, and know the exceptions

```bash
for b in $(aws s3api list-buckets --query "Buckets[?contains(Name,'<project>')].Name" --output text); do
  echo "$b: $(aws s3api get-bucket-encryption --bucket "$b" \
    --query 'ServerSideEncryptionConfiguration.Rules[0].ApplyServerSideEncryptionByDefault.SSEAlgorithm' --output text)"
done
```

Expect `aws:kms` everywhere **except the S3 server-access-logs bucket**. S3 can't deliver access logs to an SSE-KMS bucket, so `AES256` is correct there. Check the template before calling it a misconfiguration.

### 13. Event-triggered pipelines start on upload

An EventBridge rule on `Object Created` means **every upload is processed**. Upload only the evidence you intend to process. To rerun a failed file, upload it again. For a versioned bucket, that creates a new version and a new event.

---

## 6. Running and debugging

### 14. Get the actual error, not the status

| Service | Where the real error is |
|---|---|
| CloudFormation | first `CREATE_FAILED` / `UPDATE_FAILED` event ([lesson 3](#3-look-for-the-first-create_failed-or-update_failed-the-rest-is-noise)) |
| Step Functions | `aws stepfunctions describe-execution --execution-arn <arn> --query "[error,cause]"` |
| Lambda | `aws logs tail /aws/lambda/<function> --since 1h` |
| Glue | CloudWatch `/aws-glue/python-jobs/error`, stream = run ID |
| Athena | message in the query editor; check the workgroup first |

### 15. Test cloud code locally before each deploy cycle

A deploy-and-check cycle takes minutes, while a local test takes seconds. What worked:
- Calling the Lambda handler directly with a **fake S3 client** that reads and writes a local folder, then comparing its output with the local pipeline.
- Running the Glue step locally in `precomputed` mode, with the OCR libraries blocked (`sys.modules['cv2'] = None`) to reproduce Glue's environment.
- Diffing run summaries between local and cloud runs to confirm the same code gives the same results.

### 16. Athena basics

- Choose the project's **workgroup** (it sets the encrypted results location). Otherwise queries fail with an access error.
- The editor runs **one statement at a time**. Paste queries separately.
- The crawler must reach `READY` before tables appear: `aws glue get-crawler --name <crawler> --query Crawler.State`.

---

## 7. AWS CloudShell

- **Variables don't survive a new session or tab.** Set `AWS_REGION`, bucket names and similar again after reconnecting. An empty `$BUCKET` gives confusing errors (`Invalid bucket name ""`, or listing every bucket).
- **Upload goes to your home folder** (`~`), not your repo. Upload a zip of the changed files, then `cd <repo> && unzip -o ~/<file>.zip`.
- **It's Linux bash.** Commands from Windows docs don't apply, and the reverse is true too.
- **Inside a virtualenv, don't use `pip install --user`.** It fails with *User site-packages are not visible in this virtualenv*.
- **Shell scripts must have LF line endings.** Scripts edited on Windows with CRLF endings fail in bash with confusing errors.
- CloudShell has Docker and the AWS CLI already signed in, which makes it the easiest place to run a deploy script that builds images.

---

## 8. Local development on Windows

| Problem | Fix |
|---|---|
| `python3` → *"Python was not found"* | `python3` is a Microsoft Store stub; use `python` |
| `PYTHONPATH=src python ...` not recognised | cmd: `set "PYTHONPATH=src" && python ...` · PowerShell: `$env:PYTHONPATH="src"; python ...` |
| `source .venv/bin/activate` fails | cmd: `.venv\Scripts\activate.bat` · PowerShell: `.venv\Scripts\Activate.ps1` |
| `FileNotFoundError` calling `pdfimages` / `tesseract` | system tools aren't pip packages: `winget install oschwartz10612.Poppler` / `UB-Mannheim.TesseractOCR`, then add Tesseract's folder to PATH and open a new terminal |
| `jupyter lab` fails with a `markupsafe`/`jinja2` error | another install (Anaconda) is earlier on PATH; run `python -m jupyterlab` so the venv's copy runs |
| `bash` runs the wrong shell | on Windows `bash` may be WSL; use VS Code's **Git Bash** terminal for `.sh` scripts |

---

## 9. Cost and cleanup

- Know what keeps billing while idle: KMS keys (about $1 a month each), S3 storage (versioned buckets keep old versions), ECR image storage, CloudWatch logs.
- **Versioned buckets must be emptied of every version** before deletion. Use a teardown script that does this; deleting the stack alone fails.
- KMS keys are **scheduled** for deletion (7–30 days), not deleted immediately.
- Clean up resources created *outside* the stack too (artifact bucket, ECR repository). Our `teardown.sh` handles both.
- Check **Billing → Bills** a day after teardown.

---

## Useful commands

```bash
# who am I, and what rules apply
aws sts get-caller-identity
aws organizations describe-organization --query "Organization.[Id,MasterAccountId]" --output text

# stack status and failure reason
aws cloudformation describe-stacks --stack-name <stack> --query "Stacks[0].StackStatus" --output text
aws cloudformation describe-stack-events --stack-name <stack> \
  --query "StackEvents[?contains(ResourceStatus,'FAILED')].[LogicalResourceId,ResourceStatusReason]" --output text

# Step Functions: recent runs and failures
SM=$(aws stepfunctions list-state-machines --query "stateMachines[?name=='<name>'].stateMachineArn" --output text)
aws stepfunctions list-executions --state-machine-arn "$SM" --max-items 5 --query "executions[].[status,startDate]" --output table
for arn in $(aws stepfunctions list-executions --state-machine-arn "$SM" --status-filter FAILED --max-items 3 \
  --query "executions[].executionArn" --output text); do
  aws stepfunctions describe-execution --execution-arn "$arn" --query "[error,cause]" --output text; done

# Glue job: run, status, error log
RUN=$(aws glue start-job-run --job-name <job> --query JobRunId --output text)
aws glue get-job-run --job-name <job> --run-id $RUN --query "JobRun.[JobRunState,ErrorMessage]" --output text
aws logs get-log-events --log-group-name /aws-glue/python-jobs/error --log-stream-name $RUN \
  --query "events[].message" --output text | tail -60

# Lambda logs
aws logs tail /aws/lambda/<function> --since 1h
```
