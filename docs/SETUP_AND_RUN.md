# Setup and run guide (local)

How to install the project on a laptop, run the pipeline, run the tests, open the notebook and rebuild the briefing outputs. Commands are given for **Windows (Command Prompt and PowerShell)** and **macOS / Linux (bash)**.

To deploy to AWS, finish this guide first, then follow [AWS_STEP_BY_STEP_GUIDE.md](AWS_STEP_BY_STEP_GUIDE.md).

Time needed: about 15 minutes, most of it installing.

---

## 1. Prerequisites

| Tool | Version | Why it's needed | Check |
|---|---|---|---|
| Python | 3.9 – 3.13 (tested on 3.13 and on Glue's 3.9 pins) | runs the pipeline | `python --version` |
| Poppler (`pdfimages`) | any recent | splits the scanned PDF into page images on every run | `pdfimages -v` |
| Tesseract OCR | 5.x | OCR of receipts and log pages. Only called when there is no cached OCR output in `lake/bronze/ocr/` | `tesseract --version` |

Both `pdfimages` and `tesseract` must be on your `PATH`. Open a **new** terminal after installing them.

### Windows
```bat
winget install -e --id UB-Mannheim.TesseractOCR
winget install -e --id oschwartz10612.Poppler
```
* Tesseract installs to `C:\Program Files\Tesseract-OCR`. If `tesseract --version` fails, add that folder to `PATH` (Start → *Edit the system environment variables* → *Environment Variables* → *Path* → *New*).
* winget normally adds Poppler's `...\poppler-<version>\Library\bin` folder to `PATH` itself. If `pdfimages -v` fails, add that folder by hand.
* Use `python`, not `python3`. On Windows `python3` is often the Microsoft Store stub.

### macOS
```bash
brew install python tesseract poppler
```

### Ubuntu / Debian
```bash
sudo apt install python3 python3-venv tesseract-ocr poppler-utils
```

---

## 2. Create a virtual environment and install

From the repository root (the folder that holds `README.md`):

**Windows – Command Prompt**
```bat
python -m venv .venv
.venv\Scripts\activate.bat
python -m pip install --upgrade pip
pip install -r requirements.txt
```

**Windows – PowerShell**
```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1      # if blocked: Set-ExecutionPolicy -Scope CurrentUser RemoteSigned
python -m pip install --upgrade pip
pip install -r requirements.txt
```

**macOS / Linux**
```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
pip install -r requirements.txt
```

The code is imported from `src/`, so each command below sets `PYTHONPATH=src`. As an alternative, `pip install -e .` installs the package and you can leave `PYTHONPATH` out.

---

## 3. Run the pipeline

> **Evidence files are not in the public repository.** Running the pipeline needs the three evidence documents in `data/raw/`, and the review files in `data/reviewed/` for the reviewed run (see the README in each folder). Without them you can still run the tests, open the notebook and rebuild the briefing from the bundled results in `lake/`.

Set `PYTHONPATH` once per terminal:

| Shell | Command |
|---|---|
| Command Prompt | `set "PYTHONPATH=src"` |
| PowerShell | `$env:PYTHONPATH = "src"` |
| bash | `export PYTHONPATH=src` |

Then the commands are the same in every shell:

```bash
# 1. Reviewed run: OCR + human-review values -> lake/
python -m ifta.pipeline --root .

# 2. Machine-only run, for comparison -> lake_ocr_only/
python -m ifta.pipeline --root . --no-review --lake lake_ocr_only

# 3. Build the executive briefing (outputs/briefing/executive_briefing.html + CSV tables) from lake/
python -m ifta.briefing --root .
```

**Expected output of run 1** (the last lines before the JSON summary):
```
ingested 3 files -> 14 receipt images, 7 log pages
OCR / extraction outputs ready (bronze)
extracted 21 spreadsheet trips, 134 scanned trips, 17 fuel records; duplicate pages: {6: {'duplicate_of_page': 5, 'overlap': 1.0}}
DQ: 281 flags across 172 records
scored 155 records: LOW=136, MEDIUM=16, HIGH=3
```

The first run OCRs every receipt and log page (about 2 minutes). Later runs reuse the cache in `lake/bronze/ocr/` and take a few seconds. To OCR from scratch, delete that folder. If `data/reviewed/` is empty, the run switches to machine extraction only and says so. Your local Tesseract version may read a few machine-only fields differently. Reviewed fields don't change.

### Command-line options

`python -m ifta.pipeline`

| Option | Default | Meaning |
|---|---|---|
| `--root PATH` | `.` | repository root (holds `data/`) |
| `--lake NAME` | `lake` | output folder under `--root`, the local stand-in for the S3 data lake |
| `--ocr-source` | `tesseract` | `tesseract`: OCR locally, reusing the cache in `<lake>/bronze/ocr`. `precomputed`: read only existing OCR JSON and page images, as the AWS Glue job does. `textract`: read Textract JSON (optional adapter) |
| `--no-review` | off | ignore `data/reviewed/`, so only machine extraction is used |

`python -m ifta.briefing` takes `--root` and `--lake` with the same meaning. Open `outputs/briefing/executive_briefing.html` in any browser. It's one self-contained file (no scripts, no internet access needed), so you can email or attach it as-is. To see the machine-only version, run `python -m ifta.briefing --root . --lake lake_ocr_only`. That overwrites `outputs/briefing/`, so run it again without `--lake` afterwards.

---

## 4. Run the tests

```bash
python -m pytest -q tests
```
Expected: `26 passed`.

---

## 5. Open the analysis notebook

```bash
python -m jupyterlab notebooks/01_analysis_and_anomaly_detection.ipynb
```
`jupyterlab` isn't in `requirements.txt`. Install it once with `pip install jupyterlab`. Use `python -m jupyterlab` rather than `jupyter lab`, so you get the virtual environment's copy and not a global Anaconda one. The notebook reads `../lake/`, so run the pipeline (step 3) first. It saves figures to `docs/figures/`.

To re-execute the whole notebook from the command line:
```bash
python -m jupyter nbconvert --to notebook --execute --inplace notebooks/01_analysis_and_anomaly_detection.ipynb
```

---

## 6. What you get

```
lake/
  raw/       copies of the evidence + _manifest (SHA-256 of every file)
  bronze/    child images (receipts, log pages), raw OCR JSON, spreadsheet dump
  silver/    trips, fuel_purchases, trip_jurisdiction, fuel_trip_links,
             extraction_fields, dq_flags, conflict_log
  gold/      trip_features, risk_scores, jurisdiction_month, trend_daily/weekly/monthly,
             run_summary.json
  lineage/   lineage_events
outputs/briefing/   executive_briefing.html (the business-user report) + kpis, priorities, top_risk,
                    dq_summary, log2_monthly CSVs
```
Every table is written as Parquet and CSV. Start with `lake/gold/risk_scores.csv` (the audit work-list) and `lake/gold/run_summary.json`. Table meanings and the scoring logic are in [SOLUTION_DESIGN.md](SOLUTION_DESIGN.md).

---

## 7. Optional: reproduce the exact AWS Glue environment

The AWS Glue job runs Python 3.9 with pinned libraries. The bundled `lake/` and `lake_ocr_only/` outputs were generated with those same pins. To reproduce them, use a separate environment with Python 3.9 or 3.10.

**Windows – Command Prompt**
```bat
py -3.10 -m venv .glue-env
.glue-env\Scripts\pip install -r requirements-glue.txt
set "PYTHONPATH=src"
.glue-env\Scripts\python -m ifta.pipeline --root . --ocr-source precomputed
.glue-env\Scripts\python -m ifta.pipeline --root . --ocr-source precomputed --no-review --lake lake_ocr_only
.glue-env\Scripts\python -m ifta.briefing --root .
.glue-env\Scripts\python -m pytest -q tests
```
**macOS / Linux**: the same steps with `python3.9 -m venv .glue-env` and `.glue-env/bin/...`.

A current pandas 3 / numpy 2 stack gives identical tables.

---

## 8. Troubleshooting

| Symptom | Fix |
|---|---|
| `ModuleNotFoundError: No module named 'ifta'` | `PYTHONPATH` isn't set in this terminal (step 3), or you're not in the repository root |
| `FileNotFoundError: ... 'pdfimages'` | Poppler isn't on `PATH`. Install it (step 1) and open a new terminal |
| `TesseractNotFoundError` | Tesseract isn't on `PATH`. Add `C:\Program Files\Tesseract-OCR` on Windows |
| `'python3' is not recognized` / opens the Microsoft Store | Use `python` on Windows |
| `Activate.ps1 cannot be loaded because running scripts is disabled` | `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned`, or use Command Prompt |
| `jupyter lab` opens the wrong Python / can't import packages | Use `python -m jupyterlab` from the activated `.venv` |
| `--ocr-source precomputed`: *precomputed OCR output is missing* | That mode doesn't OCR. Run once with the default `tesseract` mode first, so `lake/bronze/` exists |
| pytest crashes on Python 3.10.0 | Use pytest 8.3.3 (pinned in `requirements-glue.txt`) |
