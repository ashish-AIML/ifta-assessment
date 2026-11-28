# IFTA Evidence Pipeline: extraction, data quality, lineage and anomaly detection on AWS

Turns messy IFTA audit evidence into a validated, analytics- and ML-ready dataset. The deployed AWS path is Tesseract OCR in a container Lambda (Step Functions), then Glue to build the tables and Athena to query them. Textract and A2I are optional swap-ins (see `docs/SOLUTION_DESIGN.md` §2). The evidence covered here is fuel receipts (a Word file of images), a spreadsheet trip log, and a scanned jurisdiction log. Records are flagged and ranked by explainable risk for audit.

| Start here | |
|---|---|
| `docs/SETUP_AND_RUN.md` | **Local setup and run instructions** (Windows cmd / PowerShell, macOS, Linux): prerequisites, install, run, tests, notebook, troubleshooting |
| `docs/AWS_STEP_BY_STEP_GUIDE.md` | Step-by-step AWS deployment guide (CloudShell, one-command deploy) and the operating handover (Part 13) |
| `docs/AWS_LESSONS_LEARNED.md` | What went wrong in the real deployment and how it was fixed (SCPs, region, Textract → Tesseract) |
| `docs/SOLUTION_DESIGN.md` | Design write-up: architecture, DQ, confidence, lineage, storage, features, ML, findings, top-3, scalability, future state |
| `outputs/briefing/executive_briefing.html` | Executive briefing for business users: one self-contained HTML page, regenerated from each run (on AWS: `s3://<lake>/briefing/latest/index.html`) |
| `docs/architecture.png` | Architecture diagram |
| `notebooks/01_analysis_and_anomaly_detection.ipynb` | Executed analysis notebook (figures in `docs/figures/`) |
| `lake/` | Results of the reviewed run: `silver/ gold/ lineage/` (Parquet + CSV). `lake_ocr_only/` holds the machine-only run |

## Evidence not included
The evidence documents, the reviewer's transcription, and the copies the pipeline makes of them (`lake*/raw/`, `lake*/bronze/`: receipt images, log pages, OCR text) are left out of this repository. The code, reference data, curated results (silver/gold), notebook, briefing and docs are all included. To re-run the pipeline, put the evidence files in `data/raw/` as described in [data/raw/README.md](data/raw/README.md).

## Repository layout
```
src/ifta/            the pipeline (same code locally and in AWS Glue)
  ingest.py            manifest (sha256), explode .docx / .pdf into child objects
  local_ocr.py         Tesseract OCR (grid-cell OCR for tables) - used locally AND in the AWS extractor Lambda
  textract_adapter.py  OPTIONAL: Textract AnalyzeExpense / TABLES JSON -> common shape (not in the deployed flow)
  extract.py           field-level extraction for xlsx, scanned log, receipts
  confidence.py        field + record confidence scoring
  places.py            place-name normalisation (raw text always kept)
  curate.py            silver tables, conflict resolution (source hierarchy)
  dq.py                data-quality rules (flag, never silently correct)
  features.py          fuel<->trip linking (vehicle identity first, ambiguous = not linked), gold features, trends
  anomaly.py           rules + robust statistics + Isolation Forest -> risk score
  pipeline.py          orchestration: raw -> bronze -> silver -> gold
  briefing.py          executive briefing: CSV tables + self-contained HTML, built from one run's tables (also called by Glue)
aws/
  cloudformation/      one template: KMS, S3, Lambda, Step Functions, EventBridge, Glue, Athena, IAM
  lambda/              evidence-extractor container (Tesseract + Poppler, Dockerfile)
  stepfunctions/       extraction workflow definition
  glue/                curate job wrapper
  athena/              auditor SQL
  a2i/                 optional human-review template + launcher
  deploy.sh, teardown.sh
data/raw             evidence documents - not in the repository (see data/raw/README.md)
data/reviewed        human-review (A2I-equivalent) values - not in the repository (see data/reviewed/README.md)
data/reference       business thresholds, approximate route distances
tests/               unit tests (pytest)
docs/                design, setup, AWS guide, lessons learned, architecture diagram, figures
notebooks/           analysis and anomaly-detection notebook
outputs/briefing/    executive briefing (executive_briefing.html) and its CSV tables
```

## What runs automatically on AWS
| Step | Trigger | What happens |
|---|---|---|
| 1. Extract | Automatic: a file uploaded to `s3://<raw>/evidence/` | Step Functions + the Tesseract Lambda write OCR output to `bronze/` |
| 2. Human review | Manual | Reviewers check low-confidence fields; their values go to `s3://<lake>/reviewed/` |
| 3. Score | Manual: the operator starts the Glue job `ifta-curate` once the review files are ready | Silver and gold tables, risk scores, DQ flags, lineage, `history/run_id=<id>/` |
| 4. Publish the briefing | Automatic: the last step of every successful Glue run | A self-contained HTML report from that run's tables goes to `history/run_id=<id>/briefing/index.html`, then `briefing/latest/index.html` (written last, so a failed run leaves the previous report in place) |
| 5. Investigate | Auditor | Opens the briefing for the overview; drills into records with Athena |

The briefing's audit priorities are generated from each run's flags (the highest-risk record per source document, with follow-ups for the rules that fired). The written top 3 below are the analyst's reading of the run on the supplied evidence.

## Deployment status
The stack has been deployed and run end to end on AWS in **us-east-2**: Tesseract OCR in a Lambda container, Step Functions, Glue, the crawler and Athena. The template is region-agnostic. The production target is **ca-central-1**, for data residency. The reference account's free-plan policies block that region and Textract (details in `docs/AWS_LESSONS_LEARNED.md`).

## Quick start (local)

Prerequisites: Python 3.9+, plus **Tesseract** and **Poppler** on `PATH`. On Windows: `winget install UB-Mannheim.TesseractOCR` and `winget install oschwartz10612.Poppler`. On macOS: `brew install tesseract poppler`. On Ubuntu: `apt install tesseract-ocr poppler-utils`. Full details are in [docs/SETUP_AND_RUN.md](docs/SETUP_AND_RUN.md).

**1. Create the environment**

| Windows (Command Prompt) | macOS / Linux |
|---|---|
| `python -m venv .venv` | `python3 -m venv .venv` |
| `.venv\Scripts\activate.bat` | `source .venv/bin/activate` |
| `pip install -r requirements.txt` | `pip install -r requirements.txt` |
| `set "PYTHONPATH=src"` | `export PYTHONPATH=src` |

PowerShell: activate with `.venv\Scripts\Activate.ps1` and set `$env:PYTHONPATH = "src"`.

**2. Run** (same in every shell):
```bash
python -m ifta.pipeline --root .                                    # reviewed run -> lake/
python -m ifta.pipeline --root . --no-review --lake lake_ocr_only    # machine-only comparison
python -m ifta.briefing --root .                                    # rebuild outputs/briefing/ (CSVs + executive_briefing.html)
python -m pytest -q tests                                           # expect: 26 passed
```
Expected result of the first run: `scored 155 records: LOW=136, MEDIUM=16, HIGH=3`. The first two commands need the evidence files in `data/raw/` (not in the repository); the briefing and the tests work from the bundled results.

**3. Deploy to AWS (optional):** `bash aws/deploy.sh` from AWS CloudShell. See [docs/AWS_STEP_BY_STEP_GUIDE.md](docs/AWS_STEP_BY_STEP_GUIDE.md).

The bundled `lake/` and `lake_ocr_only/` were generated with the exact library versions the Glue job installs (`requirements-glue.txt`, commands inside), in `--ocr-source precomputed` mode like Glue. A current pandas 3 / numpy 2 stack gives identical tables.

## Headline results (reviewed run)
* 155 trip legs (117 unique on the scanned log plus 17 duplicate-page rows, and 21 spreadsheet rows) and 17 fuel records; 2,965 field-level extraction records with lineage.
* 155 records scored: 3 HIGH, 16 MEDIUM, 136 LOW. Receipt↔trip rules (F4, X1) add risk points only on vehicle-verified links; on city+date links they are shown as review context with 0 points.
* Scanned log: 100,110 km logged; **53,834 L logged with no matching receipts in the supplied evidence**; logged litres ÷ km = 53.8 L/100 km. The 13,790 L above an assumed 40 L/100 km benchmark is a sensitivity estimate, not a measured over-claim.
* Receipt OCR matched the reviewer on only 32.8% of 192 receipt fields, so receipts must be reviewed by a person (compare `lake/` with `lake_ocr_only/`).
* Fuel↔trip links: 11 CITY_DATE and 1 WEAK_DATE_ONLY. None is STRONG, because no receipt carries a unit number. Ties between trips are left AMBIGUOUS, not guessed. Missing receipt litres and costs stay NULL in Gold.
* The current build processes one file per document type. The 100M-file design in §10 is a proposed scale-up.
* Top 3 for audit:
  1. A re-used receipt ("SShell Lankey", 2020; risk 62.2 HIGH on its own evidence), with the matching trip as provisional context.
  2. Unit LOG2's unsupported jurisdiction log.
  3. The undated spreadsheet chain with calculated odometers.
