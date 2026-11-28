# Deploying the IFTA Evidence Pipeline on AWS

This guide assumes no prior AWS experience. Each step gives the command or console action, the expected result and the reason for it. Allow 60–90 minutes for a first deployment.

> **Status of this code:** the pipeline is tested locally (26 unit tests, plus a full run on the provided evidence with the exact library versions the Glue job installs). The CloudFormation template passes `cfn-lint`. The stack **has been deployed and run end to end in `us-east-2`** (see the region note in Part 1). Problems hit during that deployment, and their fixes, are in [AWS_LESSONS_LEARNED.md](AWS_LESSONS_LEARNED.md).

---

## Part 0 — What gets deployed

![architecture](architecture.png)

How it works:

1. You drop evidence files into an S3 "folder" (a **bucket**).
2. AWS notices the new file and starts a **workflow** (Step Functions).
3. The workflow runs **Tesseract OCR** inside a Lambda container (the same OCR code as the local run) on each receipt and scanned page, and saves exactly what the OCR returned.
4. A **Glue job** runs our Python package. It turns that raw output into clean tables with confidence scores, data-quality flags, features and risk scores.
5. You (or an auditor) query the tables with SQL in **Athena**, or build a dashboard.

Every bucket is encrypted with your own **KMS key**. Every component gets only the permissions it needs.

**Terms used in this guide**

| Term | Meaning |
|---|---|
| Region | The data-centre location. The production target is **ca-central-1 (Canada Central)**, so Protected A data stays in Canada. The reference deployment runs in **us-east-2** (see Part 1, step 5). |
| S3 bucket | A storage container for files ("objects"). Names are globally unique. |
| IAM role | An identity a service uses, with a list of allowed actions (permissions). |
| KMS key | An encryption key managed by AWS that you control. |
| CloudFormation stack | A set of AWS resources created together from one template file; delete the stack and they all go. |
| CloudShell | A terminal in your browser, already logged in to your account, with the AWS CLI installed. |

**Cost:** for this sample (about 20 images or pages, a few short job runs) the total should be **a few dollars at most**. Lambda is charged per GB-second (OCR of ~20 images fits in the free tier), ECR per GB of stored image (~0.5 GB), Glue per minute of compute, S3 per GB stored, and KMS about $1/month per key. Check each service's pricing page for current rates, and **set the budget alert in Part 1**.

---

## Part 1 — Set up your AWS account safely (one time, ~15 min)

1. **Create an account** at <https://aws.amazon.com> → *Create an AWS Account*. You need an email address, a phone number and a credit card.
2. **Protect the root user.** Sign in as root → top-right account name → *Security credentials* → *Assign MFA device* (use an authenticator app). Use root only for account-level tasks after this.
3. **Create an everyday admin user.**
   * Easiest: search the console for **IAM** → *Users* → *Create user* (e.g. `admin-yourname`). Tick *Provide user access to the AWS Management Console*.
   * *Attach policies directly* → `AdministratorAccess` → create.
   * Sign out, then sign back in with the new user using the account sign-in URL shown on the IAM dashboard.
   * Better practice (optional): use **IAM Identity Center** instead of IAM users.
4. **Set a budget alarm.** Search **Billing and Cost Management** → *Budgets* → *Create budget* → *Use a template* → *Monthly cost budget* → amount `$10` → your email. AWS emails you when spending gets close to that amount.
5. **Choose the region.** In the top-right region selector, pick **Canada (Central) ca-central-1**. Keep it selected for everything below.

   > **Region note.** Some accounts can't use ca-central-1, for example free-plan accounts inside an AWS-managed organization, where a service control policy blocks bucket creation there. The reference deployment of this project therefore runs in **US East (Ohio) us-east-2**. If `deploy.sh` fails with *explicit deny in a service control policy*, pick us-east-2 and use `export AWS_REGION=us-east-2` everywhere below. Use only the supplied sample evidence outside Canada.

**Expected result:** the console header shows your admin user name and the region you chose.

---

## Part 2 — (Recommended) Run the pipeline on your laptop first (~10 min)

> **Evidence files are not in the public repository.** Running the pipeline needs the three evidence documents in `data/raw/`, and the review files in `data/reviewed/` for the reviewed run (see the README in each folder). Without them you can still run the tests, open the notebook and rebuild the briefing from the bundled results in `lake/`. Parts 5 and 6 upload these same files to S3.

This confirms the logic works before AWS is involved. The local run uses the same code as AWS and gives the same results, so it's also the fallback whenever the cloud stack is unavailable.

Follow **[SETUP_AND_RUN.md](SETUP_AND_RUN.md)**. It has the prerequisites and commands for Windows (Command Prompt and PowerShell), macOS and Linux. The short version, in bash:

```bash
# macOS: brew install tesseract poppler      Ubuntu: sudo apt install tesseract-ocr poppler-utils
cd ifta-evidence-pipeline
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
export PYTHONPATH=src
python -m ifta.pipeline --root .                                  # OCR + human review
python -m ifta.pipeline --root . --no-review --lake lake_ocr_only  # machine-only comparison
python -m pytest -q tests
python -m jupyterlab notebooks/01_analysis_and_anomaly_detection.ipynb   # pip install jupyterlab first
```

**Expected result:** `scored 155 records: LOW=136, MEDIUM=16, HIGH=3`, a folder `lake/` with `bronze/ silver/ gold/ lineage/`, and `26 passed`. (The first run OCRs everything, about 2 minutes. Later runs reuse the cache in `lake/bronze/ocr` and take seconds.)

---

## Part 3 — Open CloudShell and upload the project (~5 min)

1. In the console, click the **CloudShell** icon (a `>_` symbol in the top bar, or bottom-left). Wait about 30 s for the terminal.
2. **Actions → Upload file** → choose `ifta-evidence-pipeline.zip`.

   To create the zip on Windows, run this from the folder that *contains* the project, leaving out the local virtual environments:
   ```bat
   tar -a -c -f ifta-evidence-pipeline.zip --exclude=.venv --exclude=.glue-env --exclude=__pycache__ ifta-evidence-pipeline
   ```
   On macOS / Linux: `zip -rq ifta-evidence-pipeline.zip ifta-evidence-pipeline -x '*/.venv/*' '*/__pycache__/*'`.
3. In the terminal:

```bash
unzip -q ifta-evidence-pipeline.zip && cd ifta-evidence-pipeline
export AWS_REGION=ca-central-1     # or us-east-2 (see the region note in Part 1)
aws sts get-caller-identity          # shows your account id = you are logged in
python3 -m pip install --user --quiet setuptools wheel   # needed to build the package
```

**Expected result:** a JSON block with your `Account` and `Arn`.

---

## Part 4 — Deploy the infrastructure with one command (~5 min)

```bash
bash aws/deploy.sh
```

What the script does, in order:

1. Creates an encrypted **artifact bucket** for your code.
2. Builds the `ifta` Python package (a `.whl` file) and uploads it.
3. Builds the extractor **container image** (Tesseract + Poppler + `ifta`, see `aws/lambda/evidence_extractor/Dockerfile`) with Docker and pushes it to the ECR repository `ifta-evidence-ocr` (created on first run). The first build takes a few minutes.
4. `aws cloudformation package` uploads the Glue script and the workflow definition.
5. `aws cloudformation deploy` creates the **stack** `ifta-pipeline` from `aws/cloudformation/ifta-pipeline.yaml`:

   | Resource | Purpose |
   |---|---|
   | KMS key `alias/ifta-data` | encryption for all data |
   | S3 buckets | `ifta-raw-evidence-…`, `ifta-data-lake-…`, `ifta-athena-results-…`, `ifta-access-logs-…` |
   | Lambda | `ifta-evidence-ocr` (container image from ECR) |
   | Step Functions | `ifta-extract-evidence` |
   | EventBridge rule | starts the workflow when a file arrives |
   | Glue | job `ifta-curate`, crawler `ifta-lake-crawler`, database `ifta_lake` |
   | Athena | workgroup `ifta-audit` |
   | IAM | one least-privilege role per component, plus managed policy `ifta-auditor-read-only` |

6. Copies the business thresholds and reference distances to `s3://<lake>/config/reference/`.

**Expected result:** `Successfully created/updated stack - ifta-pipeline`, then a table of **Outputs**. Copy the values of `RawBucket` and `LakeBucket` and keep them handy:

```bash
RAW=$(aws cloudformation describe-stacks --stack-name ifta-pipeline --query "Stacks[0].Outputs[?OutputKey=='RawBucket'].OutputValue" --output text)
LAKE=$(aws cloudformation describe-stacks --stack-name ifta-pipeline --query "Stacks[0].Outputs[?OutputKey=='LakeBucket'].OutputValue" --output text)
echo $RAW $LAKE
```

**Optional check:** **CloudFormation** → *Stacks* → `ifta-pipeline` → *Resources* tab lists everything created. Open **S3** and click a bucket → *Properties*: *Default encryption* shows `SSE-KMS`, and *Permissions* shows *Block all public access: On*.

---

## Part 5 — Upload evidence and watch the extraction (~5 min)

```bash
aws s3 cp data/raw/ s3://$RAW/evidence/ --recursive
```

1. Open **Step Functions** → *State machines* → `ifta-extract-evidence` → *Executions*. You'll see **three executions**, one per file.
2. Click one to see the graph:
   * **.docx:** `Register → RouteByType → ExplodeDocx → OcrEachReceipt` (14 receipts, 5 at a time).
   * **.pdf:** `Register → RouteByType → ExplodePdf → OcrEachLogPage` (7 pages, 4 at a time; each page OCRs every table cell).
   * **.xlsx:** goes straight to `Done`. Spreadsheets need no OCR; the Glue job reads values and formulas directly.
3. When all three show **Succeeded**, check what the OCR returned:

```bash
aws s3 ls s3://$LAKE/bronze/ --recursive | head -30
aws s3 ls s3://$LAKE/manifest/
```

**Expected result:** `bronze/children/receipts/Fuel_Invoices__01__image1.png …`, `bronze/children/log_pages/Distance_log_2__page01.jpg …`, `bronze/ocr/receipt01.json … receipt14.json`, `bronze/ocr/log_page01.json … log_page07.json`, and three manifest JSON files named by the file's SHA-256 hash. Every later table traces back to these manifest entries.

---

## Part 6 — Add the human-review results (~1 min)

In production, low-confidence fields go to reviewers through **Amazon A2I** (Part 10). For the sample evidence, upload the reviewer files that come with the project:

```bash
aws s3 cp data/reviewed/ s3://$LAKE/reviewed/ --recursive
```

*(Skip this step to see a machine-only run: the job detects there are no review files and runs without them.)*

---

## Part 7 — Run the curation job (~5 min, mostly start-up)

```bash
RUN=$(aws glue start-job-run --job-name ifta-curate --query JobRunId --output text); echo $RUN
aws glue get-job-run --job-name ifta-curate --run-id $RUN --query "JobRun.JobRunState"   # repeat until SUCCEEDED
```

Or in the console: **AWS Glue** → *ETL jobs* → `ifta-curate` → *Runs* tab. The first run takes a few minutes, because it installs pandas, scikit-learn and the other libraries.

**Expected result:** `SUCCEEDED`. The job log (*Runs* → *Output logs*) ends with the run summary JSON and `published run …`. In S3: `silver/`, `gold/`, `lineage/`, `history/run_id=…/` and `briefing/latest/index.html` under the lake bucket. The job then starts the **crawler**; after about a minute, **Glue → Data Catalog → Tables** lists `trips`, `fuel_purchases`, `dq_flags`, `risk_scores`, `trip_features`, `jurisdiction_month`, and the others.

### Open the executive briefing

The last step of every successful Glue run publishes a self-contained HTML report built from that run's results. A copy is archived at `history/run_id=<run_id>/briefing/index.html`, then `briefing/latest/index.html` is replaced. If a run fails, the previous report stays under `latest`.

```bash
aws s3 cp s3://$LAKE/briefing/latest/index.html briefing.html
```
In CloudShell: **Actions → Download file** → `ifta-evidence-pipeline/briefing.html`, then open it in a browser. Or in the console: **S3** → lake bucket → `briefing/latest/` → `index.html` → **Download**. The bucket is private and KMS-encrypted, so download the file rather than using an object URL.

**Expected result:** "Reviewed results (human review applied)" with the same run ID as the Glue job, 155 records scored, 3 high-priority, and three generated audit priorities. Skip Part 6 and the page says "human review NOT applied" instead.

---

## Part 8 — Query the results with Athena (~10 min)

1. Open **Athena** → *Query editor*.
2. Top-right **Workgroup** → choose **`ifta-audit`**. Query results are then encrypted and stored automatically.
3. Left panel: *Data source* `AwsDataCatalog`, *Database* `ifta_lake`.
4. Paste the queries from `aws/athena/audit_queries.sql` one at a time and click **Run**:

   | Query | What it gives you |
   |---|---|
   | 1 | the auditor work-list, highest risk first: `why_flagged` (flag explanations) and `review_context` (provisional evidence, 0 points) |
   | 2 | lineage drill-down for one record (paste a `record_id` from query 1) |
   | 3 | extraction problems vs document problems |
   | 4 | the IFTA jurisdiction-by-month view |
   | 5 | fuel logged without receipts |
   | 6 | records to check against the image |
   | 7 | how conflicting values were decided |

**Expected result:** query 1 starts with "Thunder Bay → Kingston" (risk 70, HIGH), the "SShell Canada, Lankey BC" receipt (62.2, HIGH) and "Grande Prairie → Nisku" (52.0, HIGH): 3 HIGH, 16 MEDIUM, 136 LOW. AWS runs Debian's Tesseract build in the Lambda, so small differences from your local OCR are expected in machine-only fields. Reviewed fields should match the local run.

---

## Part 9 — Give an auditor read-only access (~3 min)

**IAM** → *Users* (or a role) → *Add permissions* → *Attach policies directly* → **`ifta-auditor-read-only`**.

This policy allows:

* querying the `ifta-audit` workgroup;
* reading the catalog, the curated tables and the original evidence (to open the source image);
* downloading the executive briefing (`briefing/` and each run's archived copy);
* nothing else: no writes, no deletes.

Grant auditors this policy rather than broader access: it is the **least-privilege** access the review work needs.

---

## Part 10 — Optional extensions

**A. SageMaker notebook (analysis and ML).** **SageMaker AI** → *Studio* → create a domain (quick setup) → open JupyterLab → upload the `notebooks/` folder. Copy the gold/silver Parquet into a `lake/` folder next to it (`aws s3 sync s3://$LAKE/silver lake/silver` …) and run the notebook. For experiment tracking, create an **MLflow tracking server** in Studio and log Isolation Forest parameters and scores with `mlflow.log_params` / `mlflow.log_metrics`.

**B. QuickSight dashboard.** Sign up for **Amazon QuickSight** in your deployment region. Allow it access to Athena, S3 and the KMS key. Create a dataset from Athena → `ifta_lake.risk_scores` and `jurisdiction_month`, then build visuals that mirror the executive briefing.

**C. Amazon A2I human review.**
1. **SageMaker AI** → *Ground Truth* → *Labeling workforces* → *Private* → create a team and invite reviewers by email.
2. **Augmented AI** → *Worker task templates* → create from `aws/a2i/receipt_review_template.html`.
3. *Human review workflows* → create one (output to `s3://$LAKE/a2i-output/`, your team, the template).
4. Run `python aws/a2i/start_review.py --flow-arn <workflow ARN> --lake $LAKE` to send every receipt below 0.85 confidence for review.
5. Convert the reviewer outputs into `reviewed/` (the format of `data/reviewed/fuel_invoices_review.json`) and re-run the Glue job.

**D. Make raw evidence immutable (WORM).** Redeploy with `--parameter-overrides ... EnableObjectLock=true` on a *new* stack. Object Lock can only be enabled when a bucket is created, and locked files cannot be deleted until the retention period ends. Use this in production, not while learning.

---

## Part 11 — Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| *explicit deny in a service control policy* (bucket creation, Textract) | The account's organization blocks that region or service; no IAM change can fix it | Deploy to another region (`export AWS_REGION=us-east-2`). See [AWS_LESSONS_LEARNED.md](AWS_LESSONS_LEARNED.md) §1 |
| `deploy.sh`: *bucket already exists* | Bucket names are global; someone used `ifta-…` | `export PROJECT=ifta-yourinitials` and re-run |
| `deploy.sh`: *No module named setuptools* / wheel build fails | CloudShell Python missing build tools | `python3 -m pip install setuptools wheel` (no `--user` inside a virtualenv) |
| Stack **ROLLBACK_COMPLETE** | A resource failed to create | CloudFormation → stack → *Events* tab → first red *CREATE_FAILED* line tells you why. Delete the stack, fix, redeploy. |
| No Step Functions execution after upload | File not under `evidence/` prefix, or EventBridge notifications off | Upload to `s3://$RAW/evidence/…`; check the bucket's *Properties → Amazon EventBridge: On* |
| `deploy.sh`: *Docker is required* / `docker: command not found` | Not running in CloudShell, or Docker not installed | Run from AWS CloudShell, or install Docker locally |
| Lambda: *image manifest … not supported* | Image pushed with a build attestation | `deploy.sh` passes `--provenance=false` when buildx exists; make sure you deploy with the script |
| Lambda `OcrLogPage` times out | A page took longer than 15 min | Raise `MemorySize` (more vCPU) on `ExtractorFunction` in the template and redeploy |
| `AccessDenied` on KMS in Lambda/Glue | Role missing `kms:Decrypt` | It's in the template; if you changed the key, update the role policy |
| Glue job fails installing modules | pip could not reach PyPI | The job needs internet access (default for Glue without a VPC connection) |
| Glue job: *precomputed OCR output is missing* / *no page images* | The extraction workflow has not finished (or failed) for that file | Check Step Functions executions; re-upload the file to `evidence/` to re-run it, then start the Glue job again |
| Athena: *table not found* | Crawler not finished | Glue → Crawlers → `ifta-lake-crawler` → run, wait for *Ready* |
| Athena: *Access denied … results location* | Not using the `ifta-audit` workgroup | Switch the workgroup (top-right) |

---

## Part 12 — Clean up when finished

```bash
export AWS_REGION=us-east-2   # the region you deployed to; the script defaults to ca-central-1
bash aws/teardown.sh      # type DELETE to confirm; empties the buckets and deletes the stack
```

The KMS key is scheduled for deletion with a waiting period (you can cancel it in the KMS console during that time). Check **Billing → Bills** a day later to confirm nothing is still running.

---

## Part 13 — Operating the pipeline (handover)

### Roles and routine run
| Step | Who | What they do | Trigger |
|---|---|---|---|
| 1. Load evidence | Operator | `aws s3 cp <files> s3://$RAW/evidence/` | Manual |
| 2. Extract | Pipeline | Step Functions + the Tesseract Lambda write OCR output to `bronze/` | Automatic on upload |
| 3. Human review | Reviewer | Check low-confidence fields against the images; put the values in `s3://$LAKE/reviewed/` (format: `data/reviewed/`) | Manual |
| 4. Score and publish | Operator → pipeline | Start the Glue job `ifta-curate` (Part 7). It builds the tables, risk scores, lineage and `history/run_id=…/`, then publishes `briefing/latest/index.html` | Manual start; the rest is automatic |
| 5. Investigate | Auditor | Read the briefing (Part 7), then drill into records with Athena (Part 8, queries 1–2) | As needed |

### After every run, check
1. The Glue run is `SUCCEEDED` and its log shows the `scored …` and `briefing: …` lines.
2. The briefing header shows the new run ID, and says whether human review was applied.
3. Athena query 1 returns the same top records as the briefing.
4. `history/run_id=<id>/` exists. It is the immutable record of that run's tables and report.

### How to read the results
* **Confidence is not risk.** `confidence_band` says how reliably the evidence was read. `risk_score` says how much the evidence needs an auditor's attention. A low-confidence record should be checked against the image before anyone acts on it.
* **Where an issue came from.** `issue_origin` in `dq_flags` separates problems in the taxpayer's documents (`DOCUMENT`) from extraction issues (`EXTRACTION`). Only document issues add risk points. Without human review, 17 of 37 distance inconsistencies are labelled *probable OCR* rather than taxpayer anomalies.
* **Provisional links.** A receipt linked to a trip on city and date only (`match_type = CITY_DATE`, no unit number) is shown in `review_context` with 0 points until a fuel-card statement confirms the vehicle. Example: the "SShell Lankey" receipt and the Lankey→Burnaby trip.

### Known limits
* The current build processes one file per document type per run. The 100M-file design in `SOLUTION_DESIGN.md` §10 is a proposal, not built.
* Receipt OCR is weak (32.8% of receipt fields matched the reviewer), so receipt review is required. Textract is the planned upgrade (`SOLUTION_DESIGN.md` §2).
* The reference deployment is in us-east-2 because of account policy. Production should use ca-central-1 for data residency.
* `lineage_events` is in S3 (`lineage/`, `history/`) but isn't crawled into Athena.

### Making changes
Change the code in `src/ifta/`, run the tests (`python -m pytest -q tests`), then redeploy with `bash aws/deploy.sh` (set `AWS_REGION` first). Don't edit the `Description` of a resource with a fixed name, such as `ifta-auditor-read-only`. CloudFormation would have to replace the resource and the update fails (`AWS_LESSONS_LEARNED.md`).
