# IFTA Evidence Extraction, Data Quality & Anomaly Detection — Solution Design

All numbers in this document come from `lake/gold/run_summary.json` and the executed notebook `notebooks/01_analysis_and_anomaly_detection.ipynb`. Re-run `python -m ifta.pipeline --root .` to reproduce them.

---

## 1. Problem understanding

IFTA tax is calculated per jurisdiction as *distance driven there × fleet fuel consumption (L/km) × that jurisdiction's tax rate*, minus the tax already paid on fuel bought there. So an IFTA audit rests on two kinds of evidence, which must reconcile:

* **Distance by jurisdiction**: trip logs, odometers, GPS/telematics.
* **Fuel purchased by jurisdiction**: receipts, cardlock statements.

IFTA defines *what* must be kept, but not the *format*. The evidence arrives as phone photos, scans, Word files full of images, spreadsheets with formulas, and handwritten amendments. An auditor needs three things from a pipeline:

1. **Faithful extraction.** Every number must be traceable to the exact spot on the exact document it came from, with a confidence score that reflects how reliably it was read.
2. **Explicit data quality.** Errors in the evidence must be **flagged, not fixed**. A "cleaned" number that hides an inconsistency is useless as audit evidence.
3. **Risk prioritisation.** Auditors need to know which records, trips or carriers to look at first, why, and in plain language.

The design keeps two questions strictly apart:

| Question | Measured by | Owner |
|---|---|---|
| *Did we read the document correctly?* | **Extraction confidence** (per field, per record) | The pipeline / data team |
| *Is what the document says plausible and consistent?* | **Risk score** built from DQ flags, statistics and ML | The auditor |

That way an OCR misread is not reported as taxpayer wrongdoing, and a genuine anomaly is not written off as "probably OCR".

### The evidence provided

| File | What it is | Extraction method |
|---|---|---|
| `Fuel_Invoices.docx` | 14 embedded images: phone photos, scans, a digitally typeset receipt, a degraded thermal print, and a 4-line monthly co-op statement → **17 fuel records** | Explode the .docx → Tesseract line OCR per image (in the extractor Lambda, and locally) → human review. Textract AnalyzeExpense is an optional swap-in. |
| `Distance_log_1.xlsx` | 21 trip legs from 2016–2025, with origin/destination, odometers, distance and date. Some end odometers are *formulas* and some dates are text. | Native parse (cell values **and** formulas), no OCR |
| `Distance_log_2.pdf` | 7 scanned pages: a single-unit jurisdiction log (Jan–Jun 2022) with km and litres per province. One page is a duplicate scan. There are highlighter marks, red reviewer notes and handwritten additions. | Grid detection + per-cell Tesseract (in the extractor Lambda, and locally) → human review. Textract TABLES is an optional swap-in. |

---

## 2. Solution architecture (AWS)

![architecture](architecture.png)

> **What is implemented and what is proposed.** This section describes the stack that `aws/cloudformation/ifta-pipeline.yaml` actually deploys and that the reference deployment runs: **Tesseract OCR in a container Lambda**, orchestrated by Step Functions, then **Glue** builds the silver and gold tables and **Athena** queries them. Amazon Textract and Amazon A2I are **options** the design is ready for (`textract_adapter.py` already converts Textract JSON into the common shape, and `aws/a2i/` has a review template), but they are not in the deployed flow. The scale-up to 100 million files in §10 is a **proposal**. The current pipeline processes one file of each document type per run.

### Components and data flow (as deployed)

| # | Component | Role | Why this service |
|---|---|---|---|
| 1 | **S3 raw-evidence bucket** (`evidence/`) | Landing zone. Versioned, SSE-KMS with Bucket Key, TLS-only policy, access logging. Object Lock (WORM) is optional. | Durable, cheap, immutable evidence store. Versioning plus a SHA-256 manifest proves the file analysed is the file received. |
| 2 | **EventBridge rule** | "Object Created" under `evidence/` starts one Step Functions execution per file. | Decoupled and event-driven. The same pattern works from 10 files to millions. |
| 3 | **Step Functions** `extract-evidence` | Register (hash, version, type) → route by type → explode .docx / .pdf → a Map state runs one OCR task per receipt image or log page, with retries → write bronze OCR JSON. Spreadsheets skip OCR. | Visual, auditable orchestration. Every execution is logged with its input and output. |
| 4 | **Lambda** `evidence-ocr` (container image) | Tesseract + Poppler + the `ifta` package (`aws/lambda/evidence_extractor/`). Actions: `register`, `explode_docx`, `explode_pdf`, `ocr_receipt`, `ocr_log_page`. | It is the same OCR code as the local run, so cloud and laptop results are identical. There are no per-page OCR charges, and Textract is not available on the reference account. |
| 5 | **AWS Glue job** `ifta-curate` (Python shell) | Runs the *same* `ifta` Python package as the local run, with `ocr_source="precomputed"`. Reads the Lambda's bronze OCR, applies the human-review values, builds silver (curated) and gold (features, scores) Parquet, publishes the executive briefing HTML (`briefing/latest/index.html` plus an archived copy per run), then starts the crawler. | Serverless and reproducible, with no cluster to manage. |
| 6 | **Glue Data Catalog + crawler** | Table definitions over silver/gold. | One schema for Athena now, and for QuickSight or SageMaker later. |
| 7 | **Athena workgroup** `ifta-audit` | Auditor SQL (`aws/athena/audit_queries.sql`). Results are KMS-encrypted, with a 10 GB per-query scan cap. | Serverless, pay per query, reads Parquet directly. |
| 8 | **KMS, IAM, CloudTrail** | One customer-managed key with rotation. A least-privilege role per step. An auditor read-only managed policy. CloudTrail for API (and optionally S3 data) events. | Meets the SSE-KMS and least-privilege requirement, and records who accessed what. |

**Data flow (deployed):** upload → EventBridge → Step Functions → Tesseract Lambda → `bronze/` → Glue curate (with the reviewer values in `reviewed/`) → `silver/` + `gold/` (+ `lineage/`, `history/run_id=…`) → executive briefing `briefing/latest/index.html` → crawler → Athena.

**Options, not deployed:**

| Option | What it would change | Status |
|---|---|---|
| **Amazon Textract** (AnalyzeExpense for receipts, TABLES for logs) | Swap the OCR step. Its output is converted by `textract_adapter.py` (unit-tested), so downstream code is unchanged. Likely to lift receipt accuracy above Tesseract's 32.8%. | Adapter and tests exist. Blocked on the reference account by its service control policy. |
| **Amazon A2I** | Replaces the hand-prepared `data/reviewed/` files with a managed review loop for low-confidence fields | Template and launcher in `aws/a2i/`. Not wired into the state machine. |
| **QuickSight / SageMaker + MLflow** | Executive dashboard; model experimentation and tracking | Not deployed. The gold tables are already shaped for them. |

### Security

* **Encryption.** SSE-KMS (customer-managed key, rotation on) on the raw, lake and Athena-results buckets. Bucket Keys cut KMS request cost for many small objects. The access-log bucket uses SSE-S3, because S3 log delivery does not support KMS.
* **In transit.** Bucket policies deny any request where `aws:SecureTransport` is false.
* **Least privilege.** Each role has only what its step needs:

  | Role | Permissions |
  |---|---|
  | Extractor Lambda | read `raw/evidence/*`; write only `bronze/*` and `manifest/*`; use the key |
  | Step Functions | invoke one function |
  | EventBridge | start one state machine |
  | Glue | read evidence, bronze, config and reviewed; write only silver, gold, lineage, history and briefing; start one crawler |
  | Auditors (`ifta-auditor-read-only`) | query one Athena workgroup; read silver/gold, the original evidence and the executive briefing; no write access |

* **Public access** is blocked on every bucket, and ACLs are disabled (BucketOwnerEnforced).
* **Data residency.** The template is region-agnostic. The production target is ca-central-1, which suits *Protected A* data. The reference stack runs in **us-east-2** because the reference account's free-plan policy blocks ca-central-1. Use only the supplied sample evidence there.

---

## 3. Data ingestion, extraction & preparation

### 3.1 Ingestion

* Each file gets a **manifest entry**: file name, S3 URI, S3 version id, SHA-256, bytes, document type and ingestion time.
* **Container documents are split into children.** Each image in the .docx becomes its own object, keeping `parent_file`, its embedded path (e.g. `word/media/image5.png`) and its position. The PDF is rendered to one image per page (Poppler), keeping the page number.
* **Scope of the current build:** one file per document type per run (one receipt bundle, one spreadsheet log, one scanned log). Handling many carriers and files is the §10 proposal.

### 3.2 Extraction

| Source | Method | What is captured |
|---|---|---|
| Receipts | Tesseract line OCR + transparent regex field finder (same code in the Lambda and locally) | Each field with raw text, machine value and engine confidence |
| Scanned log | OpenCV grid detection + per-cell Tesseract with digit whitelist; max-colour-channel preprocessing removes highlighter and red ink | Each cell with text, confidence and bounding box |
| Spreadsheet | openpyxl, loaded **twice** (formulas, and cached values) | Each cell's value, formula text and cell address |

All three produce the same intermediate shape, so the same downstream code runs locally and in AWS. If Textract is enabled later, `textract_adapter.py` converts its JSON into that shape too.

**Fields extracted** (where present): invoice/receipt no., transaction date and time, vendor, city, province, fuel type, litres, price/L, total, GST/HST/PST breakdown, payment form, pump, site, unit no., odometer. For trips: trip date, origin, destination, start/end odometer, distance, km and litres per jurisdiction. **VIN or truck number appears on none of the documents.** It is flagged as missing, and the logs are assigned surrogate vehicle IDs (`LOG1-UNIDENTIFIED`, `LOG2-UNIT`).

### 3.3 Human review (human-in-the-loop)

`data/reviewed/` holds a reviewer's transcription of every scanned-log row and every receipt. The deployed Glue job reads it from `reviewed/`. With the A2I option, the A2I loop would produce it. The pipeline then compares machine and reviewer field by field:

| Outcome | `value_source` | Confidence |
|---|---|---|
| Machine = reviewer | `machine_confirmed_by_review` | max(engine, 0.97) |
| Machine ≠ reviewer | `human_review_override` | 0.90, logged as an **extraction error** |
| Machine missed the field | `human_review (machine missed)` | 0.90 |
| Reviewer: field not on document | `absent_on_document` | — |

> **Note on the reviewed values:** the reviewed transcription in this repo was prepared during development, standing in for the A2I step. Spot-check it against the images before relying on it. `--no-review` runs the pipeline on machine extraction only.

**Measured extraction quality (local OCR):**

* Scanned log: OCR matched the reviewer on **99.4% of 629 numeric cells**.
* Receipts: OCR matched the reviewer on only **32.8% of 192 receipt fields**.

**Receipts therefore have to be reviewed.** Every receipt number used in the findings is a reviewer value, and the machine-only run (`lake_ocr_only/`) shows how much would be wrong without review. Table OCR plus arithmetic checks is good enough to send only low-confidence cells to review. Receipts need every field reviewed, or a stronger engine (the Textract option) followed by review.

### 3.4 Cleaning and standardisation, without silent correction

* **Dates** are parsed with an explicit rule recorded per value (`native_excel_date`, `iso_ymd`, `month_name`, `DMY_inferred_from_document`, …).
  * **Ambiguous** text dates (e.g. `03-06-2016`) are *not* guessed. Both candidates are kept, and the date is resolved only when a point-of-sale receipt corroborates one (see §5).
  * The scanned log's d/m/y order is inferred from its unambiguous dates (e.g. `13/1/22`).
* **Places** are normalised to a gazetteer (`Lankey→Langley`, `Edmanton→Edmonton`, `FSJ→Fort St. John`, `Barrier→Barriere`). Waypoints like "Nisku to Fort Sask" are split. The raw text is always kept, and every correction is flagged (`E3_PLACE_NAME_CORRECTED`).
* **Fuel types** are mapped to DIESEL / GASOLINE (Bronze, Regular, Plus, Unleaded = gasoline).
* **Units:** a receipt showing "PRICE/G" is kept as printed and flagged among the document irregularities.

### 3.5 Joining fuel and distance

`fuel_trip_links` links each purchase to **at most one** trip within ±1 day, and never guesses:

1. **Vehicle identity first.** A receipt's unit number (or a fuel-card → vehicle mapping, when supplied) must equal the trip's `vehicle_id`. A known mismatch **excludes** the trip. If either side has no identity, the vehicle is `UNVERIFIED` and the link cannot be STRONG. Both pipeline placeholders, `LOG1-UNIDENTIFIED` and `LOG2-UNIT` (`trips.vehicle_id_verified = false`), count as **no identity**, so they can neither confirm a link nor reject a plausible one.
2. **Then city and date.** Is the receipt's city on the route, and how many days apart are they?
3. **Ties are not broken arbitrarily.** If two or more trips are equally good candidates (e.g. two trucks on the same route and date, with no unit number on the receipt), the receipt is **AMBIGUOUS**. It is linked to no trip, the candidates are listed, and an `L1_AMBIGUOUS_RECEIPT_LINK` flag asks for the fuel-card statement.

| Match type | Rule | Count (reviewed run) |
|---|---|---|
| **STRONG** | vehicle identity confirmed + city on route | 0 (no receipt carries a unit number) |
| **VEHICLE_DATE** | vehicle identity confirmed, city not on route | 0 |
| **CITY_DATE** | city on route, vehicle unverified, single candidate | 11 |
| **WEAK_DATE_ONLY** | date only, vehicle unverified (UFA Hanna ↔ Brooks→Edmonton) | 1 |
| **AMBIGUOUS** | two or more equally good trips, not linked | 0 |
| **NO_TRIP_IN_WINDOW** | no trip within ±1 day: the 4 Cornerstone statement lines, Sept 2022 | 4 |
| **NO_DATE** | the illegible Co-op receipt | 1 |

A unit test (`tests/test_linking.py`) covers the two-truck case. Without a unit number it returns AMBIGUOUS; with one it links the right truck. Unmatched purchases are fuel with no supporting distance, and are flagged.

**Only vehicle-verified links add risk points.** Two rules depend on a receipt↔trip link:

* **F4** compares receipt litres with trip km.
* **X1** treats a suspicious receipt and a suspicious trip as one re-used pair.

On a STRONG or VEHICLE_DATE link they score normally. On a CITY_DATE or WEAK_DATE_ONLY link, which is every link in this evidence, they are kept as **review context**: severity INFO, 0 points, `issue_origin = CONTEXT`. They are shown in `risk_scores.review_context` and the `dq_flags` table, so auditors still see the pairing without the score depending on it. Each receipt and each trip is scored on its own evidence.

**Unknown amounts stay NULL.** Three linked receipts have a missing value (Shell Burnaby: no litres; UFA Hanna and one cardlock: no cost). Gold keeps `receipt_litres` / `receipt_cost` NULL for those trips, and `receipt_litres_missing_count` / `receipt_cost_missing_count` record why. A sum over a month that contains one of them is NULL, not an understated total.

### 3.6 Assumptions and limitations

* Thresholds are business parameters in `data/reference/business_thresholds.yaml`:

  | Parameter | Value |
  |---|---|
  | Plausible tractor consumption | 25–60 L/100 km |
  | Benchmark consumption | 40 L/100 km |
  | Max km per day | 1,300 |
  | Tank capacity | 1,400 L |
  | Fuel-match window | ±1 day |

  These need sign-off from the audit branch.
* `route_distances.csv` holds **approximate** road distances entered by an analyst. They are used only for a soft flag with a ±33–50% band and a 50 km minimum. In production, replace them with Amazon Location Service route calculation.
* The scanned log's "AB/BC Fuel" columns are read as litres **logged as purchased** in that jurisdiction on that day.
* A receipt proves a purchase was recorded, not when the fuel was burned. One fill can serve several trips, so receipt litres per trip are **evidence measurements, not consumption**.
* The purchase-interval ratio (`fill_l_per_100km`: litres bought ÷ km since the previous purchase) approximates consumption **only** if every purchase is a fill to full and the odometer interval is reliable. Nothing in the evidence confirms fill levels. Partial fills add noise, so the rolling 3-fill view is used for interpretation.
* The spreadsheet has no vehicle ID, and its odometer series jump around. Its rows cannot be assigned to vehicles with certainty, so odometer chains are inferred only where readings are within 1,500 km of each other.
* Textract table output may split or merge columns differently from the local grid OCR. Validate the column mapping on the first real Textract run, using the `extraction_fields` table.

---

## 4. Lineage, data quality & storage

### 4.1 Lineage: every curated value traces back to its source

| Level | Where | Contents |
|---|---|---|
| Source document | `raw/_manifest`, every silver row | `source_file`, `source_sha256`, S3 version id, `source_ref` (`word/media/image5.png`, `page 4 / row 5`, `commercial_driving_log_ifta_odo!A12:F12`, `…image14.png / line 3`) |
| Extraction output | `extraction_id` → `bronze/…json`; `extraction_fields` | Per field: raw text, machine value, engine confidence, bounding box or cell, reviewer value, final value, `value_source` |
| Transformation steps | `lineage/lineage_events` | One event per step (ingest, explode, extract, curate, resolve conflict) with `run_id`, `pipeline_version`, timestamp, inputs, outputs and details |
| Published result | `history/run_id=…/` | Immutable copy of every table, `run_summary.json` and the executive briefing (`briefing/index.html`) per run. The briefing's footer names its run ID. |

Record IDs are **deterministic hashes** of (type, source sha, location), so re-running on the same evidence produces the same IDs. Athena query 2 in `aws/athena/audit_queries.sql` drills from any risk score back to the raw OCR text.

### 4.2 Data-quality flags

Each flag records the record, rule, category, severity, field, *observed* value, *expected* value, a plain-English explanation, and an **`issue_origin`**:

* **EXTRACTION**: our reading may be wrong.
* **DOCUMENT**: the document itself is inconsistent.
* **CONTEXT**: something is missing for corroboration.

**Results** (reviewed run, excluding INFO):

| Category | Rule (count) | What was found |
|---|---|---|
| **Missing values** | M1 missing date (9) · M2 missing fuel field (5) · M3 no vehicle ID (all trips, INFO) | 9 of 21 spreadsheet trips have no date. Two cardlock receipts have no price or total. The Shell Burnaby receipt has no litres. The Co-op receipt is illegible. |
| **Duplicate records** | D1 duplicate page (17) · D2 duplicate odometer (2) · D3 duplicate receipt signature (2) · D4 printed "DUPLICATE" (1) · X1 linked duplicate evidence (4, review context: 0 points because the link is city+date only) | Page 6 of the PDF re-scans page 5 (January), which would double-count ≈13,200 km and ≈7,700 L. The Lankey 2020 trip and receipt repeat the Langley 2016 trip and receipt. The Barrie receipt is a printed duplicate. |
| **Inconsistent distances** | I1 odometer vs distance (2) · I2 jurisdiction sum (4) · I3 odometer gap (2) · I4 location discontinuity (7) · I5 distance vs route (2) · I6 >1,300 km/day (1) · I7 jurisdiction not on route (1) | Thunder Bay→Kingston: 625 km by odometer vs 1,625 reported. Brooks→Edmonton: 498 vs 450. Four rows where AB + BC ≠ total. Grande Prairie→Nisku shows 130 BC km. Caledon→Red Deer is 3,250 km "in one day". |
| **Implausible fuel** | F2 gasoline not diesel (11) · F4 fuel/distance out of band (2, review context: 0 points) · F6 fuel without trip (4) · S fill-to-fill outliers (3) | 11 of 17 fuel records are small gasoline purchases. 963 L after 550 km; 680 L after 430 km. Caledon→Red Deer has 46 L for 3,250 km. |
| **Conflicting values** | C1 ambiguous date resolved (1 + 1 info) · C2 derived odometer (5) · C5 handwritten additions (3) · C6 document irregularities (1) | Five end odometers are formulas, not readings. Handwritten fuel amounts sit on a typed log. One receipt has six internal irregularities. |

### 4.3 Reliability and confidence framework

**Factors that influence confidence:**

1. **Source type.** Native spreadsheet cell 0.98; formula 0.95; free-text date 0.90; OCR → the engine's own score.
2. **Engine confidence.** The Textract / Tesseract word or cell score.
3. **Human verification.** Confirmed ≥ 0.97; corrected 0.90; reviewer marked illegible ≤ 0.40.
4. **Validation.** A format or range failure (e.g. a 5-digit odometer) applies ×0.6.
5. **Handwriting.** ×0.9.
6. **Document quality.** Image resolution: ×0.85 if the short side is under 250 px, ×0.92 if under 400 px.
7. **Completeness.** A missing critical field contributes 0.

**How it is calculated.** Record confidence is the weighted mean of critical-field confidences, multiplied by document quality.

| Record type | Field weights |
|---|---|
| Trip | date 2, start odometer 2, end odometer 2, distance 3, origin 1, destination 1 |
| Fuel | date 2, litres 3, province 2, vendor 1, total 1, fuel type 1 |

**How auditors should read it:**

| Band | Meaning | Use |
|---|---|---|
| **HIGH ≥ 0.85** | We are confident the values are what the document says | Use directly |
| **MEDIUM 0.60–0.85** | Some fields missing, ambiguous or unverified | Usable; glance at the source before quoting a number |
| **LOW < 0.60** | Largely unreadable or unverified | Do not rely on it; open the image (`action = VERIFY EXTRACTION FIRST`) |

*Confidence is not risk.* A HIGH-confidence record can be high-risk: we read it perfectly, and what it says is implausible.

**Effect of human review:**

| Confidence band | Without review | With review |
|---|---|---|
| Receipts LOW | 12 of 14 | 1 of 17 (the genuinely illegible Co-op receipt) |
| Trips LOW | 15 | 0 |

### 4.4 Conflicting values: which source wins

Source hierarchy (`curate.SOURCE_RANK`), with the rationale for each rank:

| Rank | Source | Why it ranks here |
|---|---|---|
| 1 | Machine-printed point-of-sale receipt | Created by a third party at the moment of the transaction; hardest to alter |
| 2 | Observed odometer reading | Read from the vehicle |
| 3 | Driver-entered values | Distance, jurisdiction split, text dates |
| 4 | Spreadsheet formula | Derived from other claims; not independent evidence |

**Rules:**

* When sources disagree on the **same fact**, the higher-ranked source wins. The decision goes into `conflict_log` with both values, the evidence, the rule and the confidence.
  * Example: `03-06-2016` resolves to 3 June 2016 because a Petro-Canada Edmonton receipt is dated 2016-06-03 (confidence 0.85).
  * Example: `10-08-2022` resolves to 10 August 2022 from a same-date receipt in another town, at lower confidence (0.70).
* When the conflict is **within one document** (e.g. Thunder Bay→Kingston: formula odometer gives 625 km, distance column says 1,625 km), there is no independent arbiter. **Both values are kept, nothing is chosen, and the record is flagged** for the auditor.
  * Context for the auditor: a 1,625 km end odometer would overlap the next leg's start, while the route itself is ~1,560 km. The document is internally contradictory.

### 4.5 Extraction error vs business anomaly

| Signal | Interpretation |
|---|---|
| OCR value ≠ reviewer value | Extraction error (`E1`), logged; reviewer value used |
| Arithmetic break (start + total ≠ end, Σ jurisdictions ≠ total, odometer gaps) where **any involved cell is below 0.80 confidence** | **Probable OCR misread**: `issue_origin = EXTRACTION`, "verify against the image" |
| Same arithmetic break where **all cells are high-confidence or human-verified** | **Business anomaly**: `issue_origin = DOCUMENT` |
| Cross-document evidence (same odometer on two dates; same receipt amounts at two stations) | Business anomaly; OCR cannot create a coincidence across two documents |

**Check against the machine-only run:**

| Run | Distance inconsistencies | Labelled EXTRACTION | Labelled DOCUMENT |
|---|---|---|---|
| Machine-only (no review) | 37 | 17 | 20 |
| With human review | 19 | 0 | 19 |

The machine-only run's split almost exactly matches the reviewed outcome. The arithmetic redundancy in the logs works like a checksum.

### 4.6 Storage

* **Format:** Parquet (columnar, compressed, typed) for silver and gold; JSON for bronze, kept exactly as the engine returned it.
* **Layout:** one lake bucket with layer prefixes `bronze/ silver/ gold/ lineage/ history/`.
* **Partitioning (now):** `trips` and `trip_features` by `source_system`; `risk_scores` by `record_type`.
* **Partitioning (at scale):** see §10. Partition by `ingest_date` (bronze) and `carrier_id / reporting_quarter` (silver/gold). IFTA audits are scoped by carrier and quarter, so queries prune to a few partitions.
* **Query optimisation:**
  * Parquet column pruning.
  * Partition projection in Athena (no crawler lag).
  * Small files compacted to 128–512 MB.
  * Sort or bucket by `carrier_id` within partitions.
  * Pre-aggregated gold tables (`jurisdiction_month`, trends) for dashboards.
  * Athena workgroup scan limits.
* **For ML:** gold tables are one row per entity (trip, fuel interval, jurisdiction-month) with numeric features, labels (later, from audit outcomes) and `record_id` for lineage. SageMaker and MLflow read them directly.
* **Cost:** Intelligent-Tiering on raw and bronze after 30 days; Glacier Instant Retrieval for `history/` after 90 days; noncurrent versions expire after 90 days; Athena results expire after 30 days; Bucket Keys on.

---

## 5. ML-ready dataset (curated schema)

| Table (layer) | Grain | Key columns |
|---|---|---|
| `trips` (silver) | trip leg | trip_id, source_system, source_file, source_sha256, source_ref, extraction_id, vehicle_id, trip_date (+raw, rule, candidates), origin/destination (raw + normalised + waypoints), route_provinces, start/end_odometer, distance_km_reported, end_odometer_is_formula/_formula, fuel_ab_l/_bc_l, is_duplicate_scan, numeric_min_confidence, record_confidence, confidence_band |
| `trip_jurisdiction` (silver) | trip × jurisdiction | trip_id, jurisdiction, km, fuel_litres, km_confidence, fuel_confidence |
| `fuel_purchases` (silver) | fuel transaction | fuel_txn_id, source_ref, evidence_image, vendor, site, city (raw + normalised), province, invoice_no, txn_date, txn_time, fuel_type_raw, fuel_category, litres, price_per_litre, total_cost, tax_gst/fhst/phst/pst, tax_total, payment_method, unit_no, odometer, doc_quality, record_confidence, confidence_band |
| `extraction_fields` (silver) | record × field | raw_text, machine_value, machine_conf, review_value, final_value, value_source, field_confidence, extraction_error, cell_or_bbox |
| `dq_flags`, `conflict_log`, `fuel_trip_links` (silver) | flag / decision / link | see §4 |
| `trip_features` (gold) | trip | all features in §6, plus robust z-scores |
| `jurisdiction_month` (gold) | vehicle × month × jurisdiction | km, fuel, shares, ratio, L/100 km, estimated fuel used, net purchased − used, excess vs benchmark |
| `trend_daily/weekly/monthly` (gold) | period | trips, km, logged fuel, receipt fuel, L/100 km |
| `risk_scores` (gold) | record | rule_points, stat_points, if_score / percentile / top drivers, risk_score, risk_tier, action, why_flagged (flag explanations; only DOCUMENT-origin flags add points), review_context (provisional evidence, 0 points), record_confidence |

---

## 6. Feature engineering

| Feature | Why it is useful | IFTA / audit relevance |
|---|---|---|
| **Fuel-to-distance ratios (evidence measurements)** — `fill_l_per_100km` (purchase interval), `rolling3_l_per_100km`, `fleet_l_per_100km_month` (logged litres ÷ logged km), `receipt_l_per_100km` (receipt litres linked to a trip ÷ its km) | Consumption is the multiplier in every IFTA line, and these ratios test whether fuel and distance evidence agree | They estimate consumption only when fill levels and odometer intervals support it; otherwise they measure how much fuel evidence sits beside how much distance evidence. A high ratio can mean overstated purchases or missing distance; a low one, distance without fuel. Either way it is a lead to verify, not a finding. |
| **Fuel cost per km** — `receipt_cost_per_km` | Normalises spend across trips | Outliers point to non-fleet fuel or fabricated totals |
| **Trips without nearby fuel** — `long_trip_without_nearby_fuel`, `logged_fuel_without_receipt_l` (litres logged with no matching receipt in the supplied evidence; NULL if a linked receipt's litres are unknown), `ambiguous_receipt_candidates`, F6 fuel without trip | Tests that each kind of evidence supports the other | IFTA credits need receipts. Fuel without distance (or the reverse) is the core reconciliation failure. |
| **Jurisdiction fuel vs distance** — `fuel_to_distance_share_ratio`, `km_share`, `fuel_share`, `net_litres_purchased_minus_used` | Shows where tax is paid vs owed | Ratio below 1 for BC means fuel is used there but bought elsewhere, so tax is owed to BC. This drives where to look for under-reported BC km. |
| **Daily / weekly / monthly trends** — `trend_*` | Shows step changes, quarter-end spikes, seasonality | Picks the reporting quarter to sample |
| **Odometer integrity** — `distance_km_odometer`, `distance_diff_km`, odometer gaps, duplicate readings, `end_odometer_is_formula` | Distance must be independently observable | Distance is the tax base. Derived or duplicated readings are unauditable. |
| **Jurisdiction allocation** — `jurisdiction_sum_diff_km`, `bc_km_share`, `bc_share_vs_route_median`, km in a province not on the route | Checks the split against arithmetic and against peers on the same route | Moving km out of high-tax jurisdictions is the classic IFTA under-reporting pattern |
| **Route peer comparison** — `route_key`, `route_median_km`, `distance_vs_route_median` | Compares a trip with the same carrier's other trips on the same route | Robust to unknown true road distances. Explainable ("38% longer than the usual GP→Nisku trip"). |
| **Physical plausibility** — `km_per_day`, tank capacity | Hard limits | More than ~1,300 km/day or more than ~1,400 L per fill is impossible for one truck and driver |
| **Evidence integrity** — receipt signature duplicates, printed duplicate, handwritten additions, document irregularities, fuel type | Fabrication and personal-use indicators | Integrity findings widen the audit scope |
| **Confidence context** — `record_confidence`, `numeric_min_confidence` | Keeps extraction quality alongside each feature | Stops a model or auditor acting on a misread |

### Worked example: Grande Prairie → Nisku, 10 Feb 2022

| Feature | Value | What it tells the auditor |
|---|---|---|
| `jurisdiction_sum_diff_km` | **0**: AB 400 + BC 130 = 530 km total | The arithmetic reconciles, so a total-only check passes this trip |
| Jurisdiction on route (rule I7) / `bc_km_share` | **130 km (25%) in BC**, but the recorded route is Alberta only | The split is wrong even though the total is right |
| `bc_share_vs_route_median` | ~25% BC vs a **0% median** for the route group | The carrier's own peer trips on this route log no BC km |

The arithmetic feature says the total adds up. The jurisdiction feature says exactly what to verify: the GPS or ELD record for 10 Feb 2022 should show the actual provincial split. This trip is HIGH (52.0).

A receipt-based rule adds points only when the receipt is linked to the trip by vehicle identity. The six Isolation Forest inputs (§7) don't use receipt links.

---

## 7. Analytics & machine-learning approach

Three layers, combined into one **explainable** risk score:

```
risk_score (0–100) = 100 × (0.60 × rules + 0.25 × robust statistics + 0.15 × Isolation Forest)
```

| Layer | How it works | Why it is appropriate |
|---|---|---|
| **Rules** (`dq.py`, 25+ named rules, severity-weighted, normalised at 9 points) | Deterministic checks for arithmetic, duplicates, physical limits, evidence links | Auditors must be able to state the reason in one sentence and defend it. Rules are transparent, testable and stable with 155 records and no labels. |
| **Robust statistics** (median / MAD z-scores; same-route peer comparison) | Fill-to-fill L/100 km and km/day vs the vehicle's own pattern, \|z\| ≥ 3.5. Distance and BC share vs ≥ 3 trips on the same route. | Median and MAD aren't distorted by the outliers we want to find. Comparing a carrier with *itself* avoids needing industry benchmarks. |
| **Isolation Forest** (scikit-learn, 500 trees, seed 42) | Unsupervised, on six features of the 117 single-unit trips; reports the top three drivers | Catches unusual *combinations* the rules don't encode. Weighted only 15% and never the sole reason to audit, because there are no labels to validate it. |

Extraction-origin flags lower **confidence**, never **risk**. When confidence is LOW, the recommended action is *verify extraction first*.

**Results:** 155 records scored → **3 HIGH, 16 MEDIUM, 136 LOW**.

* F4 and X1 count only on vehicle-verified links. The 2016 Shell Langley receipt therefore scores 38.9 (MEDIUM); if the provisional city+date link counted, it would score 54.4 (HIGH).
* The 2020 "SShell Lankey" receipt stays **HIGH at 62.2** on its own evidence: matching receipt amounts plus irregularities visible on the document. The lead finding does not depend on the provisional trip link.
* **Reproducibility.** The bundled `lake/` and `lake_ocr_only/` outputs were generated with Glue's pinned library versions (`requirements-glue.txt`) in `precomputed` mode, which is the Glue job's mode. A run on a current pandas 3 / numpy 2 / scikit-learn 1.9 stack produces identical tables.
  * Three library differences are handled explicitly: missing values (NaN vs None), undated trips (a "NaT" month in one version, dropped in the other) and tie order in sorts.
  * Undated trips appear as an explicit `UNDATED` month in `jurisdiction_month` (26,855 km in the OCR-only run), so they can't drop out of the totals.

* Isolation Forest's five most unusual trips are 1 Jun (jurisdiction column blank), 4 Apr (963 L handwritten after 550 km), 7 Feb (1,027 L incl. a handwritten 550 L), 10 Apr and 25 Feb (jurisdiction km don't add up). Four of the five are also caught by named rules, so the ML layer corroborates rather than replaces them. 7 Feb is flagged mainly by the model, which is a useful lead for review.

**Limitations:**

* There are no audit outcome labels, so precision cannot be measured yet.
* The weights are expert-set; tune them once audit outcomes exist (§12).
* Peer statistics need at least 3 trips per route.
* Fill-to-fill is noisy with partial fills.
* The approximate route distances are a soft signal only.
* The analysis covers one carrier's evidence; with many carriers, cross-carrier peer groups become possible.

---

## 8. Findings & interpretation

### Key observations

1. **The scanned jurisdiction log (unit LOG2, Jan–Jun 2022) has no receipt support in the supplied evidence, and its fuel-to-distance ratio is high.**
   * 100,110 km logged. **53,834 L logged with no matching receipts in the supplied evidence.**
   * Logged litres ÷ logged km is **53.8 L/100 km** (52–58 every month). That is above the 33–45 range typical for a loaded tractor, which is itself an assumption to confirm.
   * **Sensitivity estimate, not a measured over-claim:** at an assumed 40 L/100 km, the log has ~**13,790 L** more than the benchmark; at 45, ~8,800 L. The figure depends entirely on the benchmark chosen and on whether the logged litres are full fills.
   * 28% of km are logged in BC, but only 16% of logged fuel.
   * The duplicate January page would add ≈13,200 km and ≈7,700 L if processed naively.
   * Three handwritten fuel entries; the largest is 963 L after 550 km, about 175 L/100 km.
2. **Integrity: one trip+receipt pair appears to be re-used evidence.** See §9, record 1.
3. **The spreadsheet log is largely unauditable as submitted.**
   * 9 of 21 trips have no date.
   * 5 end odometers are formulas.
   * Thunder Bay→Kingston: 1,625 km reported vs 625 km by odometer.
   * 702 km and 633 km of unlogged odometer gaps.
   * Odometer series range from 41,908 to 308,368 with no vehicle ID, suggesting several vehicles or unreliable readings.
4. **Fuel evidence is mostly not IFTA-qualified.**
   * 11 of 17 fuel records are small gasoline purchases (18–94 L), consistent with a light or personal vehicle.
   * The diesel evidence that exists (Cornerstone Sept 2022, UFA Aug 2022) mostly has no matching trip.
5. **Physically implausible trips.**
   * Caledon→Red Deer: 3,250 km on one date with 46 L of gasoline.
   * Burnaby→Langley logged as 85 km (≈25 km by road).
   * Edmonton→Kelowna logged as 575 km (≈900 km).

### Data-quality concerns that could affect the findings

* The reviewer transcription is the basis for the reviewed run; spot-check it.
* Road distances and the consumption benchmark are assumptions.
* Purchase-interval ratios assume the "fuel" columns are full fills and the odometer intervals are reliable. Neither is confirmed.
* Receipts for log 2 may exist but not have been submitted. The finding is "no matching receipts in the supplied evidence", not "fabricated".
* No receipt carries a unit number, so no fuel→trip link has confirmed vehicle identity (all are CITY_DATE or WEAK_DATE_ONLY).
* Receipt OCR matched the reviewer on only 32.8% of fields, so every receipt amount quoted here depends on the review step.

### Recommendations

1. Request fuel card or bank statements for LOG2, Jan–Jun 2022, and reconcile them to the 53,834 L logged. The statements would also supply the vehicle identity the receipt links lack.
2. Request ECM, ELD or GPS data for LOG2 to verify total and BC km, especially trips flagged I2, I7 and S_BC_SHARE.
3. Request the original Lankey receipt, the card statement and maintenance odometer records. Widen sampling given the integrity concern.
4. Exclude gasoline receipts from fuel credits unless a qualified gasoline vehicle is documented.
5. Require the carrier to resubmit the spreadsheet log with dates, unit numbers and observed (not calculated) odometers.

---

## 9. Audit prioritisation: the three highest-risk items

| Rank | Entity | Evidence | Why first |
|---|---|---|---|
| **1** | **Re-used evidence: "SShell Canada, Lankey BC" receipt (`word/media/image5.png`), 23 Aug 2020.** Risk 62.2, HIGH. The "Lankey→Burnaby" trip (`!A5:F5`) is related context. | Receipt, on its own evidence: same litres, price, total and GST as the Shell Langley receipt of 4 May 2016; six irregularities visible on the document; gasoline. Trip, scored separately: same odometer readings (41,908→41,938) as the 4 May 2016 trip. The receipt↔trip pairing is city+date only, with no unit number. It is shown as provisional context and adds no points. | An evidence-integrity finding changes the trust placed in *everything* the carrier submitted, whatever the dollar amount. It is cheap to confirm with a card statement. |
| **2** | **Unit LOG2, scanned jurisdiction log, Jan–Jun 2022 (`Distance_log_2.pdf`).** Highest-materiality entity; its top trip (10 Feb, GP→Nisku with 130 BC km) is HIGH. | 53,834 L logged with no matching receipts in the supplied evidence; logged 53.8 L/100 km (13,790 L above an assumed 40 L/100 km, a sensitivity estimate); 21 DOCUMENT-origin flags; handwritten additions; duplicate page; jurisdiction allocation errors | Largest tax exposure: fuel credits and the AB/BC km split for six months. Each issue maps to a specific document request. |
| **3** | **Undated spreadsheet chain Regina→Thunder Bay→Kingston→Sudbury→Brandon→Prince Albert→Edmonton (`!A12:F17`).** Thunder Bay→Kingston risk 70, HIGH. | ≈5,000 km with no dates; end odometers calculated from claimed distance; 1,000 km internal contradiction; 1,335 km of unlogged gaps | The distance cannot be placed in a quarter, assigned to a vehicle or verified. As submitted it cannot support a return. |

### Auditor-friendly explanation (record 1)

> The carrier submitted a Shell receipt from "Lankey, BC" dated 23 August 2020 for 29.23 litres at $1.129 a litre, $33.00 total, with $1.57 GST. In the same file there's a Shell receipt from Langley, BC dated 4 May 2016 with exactly the same litres, price, total and GST. Four identical amounts, four years apart, at different stations, is not a realistic coincidence.
>
> The 2020 receipt also has errors that a real till does not make:
> * the brand is spelled "SShell", the town "Lankey" and the street "Steet";
> * price is shown "per G" instead of per litre;
> * the phone area code is from Georgia, USA;
> * the postal code uses a letter where a digit belongs.
>
> It is a clean digital image, while the other receipts are photos or scans. The trip log matches the pattern: the 2020 trip has the same odometer readings as the 2016 trip, which an odometer cannot do.
>
> **What this means:** the 2020 receipt looks like a re-dated copy of the 2016 receipt, and the 2020 trip separately repeats the 2016 trip's odometer readings. We pair the two by town and date only (no unit number), so treat the pairing as provisional until the card statement confirms the vehicle. The amount is small, but if one record was re-used, others may have been too.
>
> **What to do:** ask for the card or bank statement for 23 Aug 2020 and the vehicle's maintenance odometer records, and widen sampling to other periods.
>
> We read this receipt correctly; a reviewer confirmed every amount against the image. So the concern is about the document, not our software.

---

## 10. Scalability: proposed scale-up from 10,000 to 100 million evidence files

> **This section is a proposal, not something built or tested.** The current build handles one file per document type per run, and has been run on the three supplied files. The middle column is what the deployed design would handle with configuration changes (multi-file selection in `pipeline.py`, higher Map concurrency). The right column is the proposed re-architecture.

| Concern | At 10k (deployed design, extended) | At 100M: proposed change and justification |
|---|---|---|
| **Ingestion** | S3 → EventBridge → one Step Functions **Standard** execution per file | Batch the event stream: EventBridge → **SQS** (buffer, DLQ) → Lambda batches. Use Step Functions **Distributed Map** over S3 inventory manifests for back-loads (10k parallel children). **Express** workflows for the high-volume per-file path (cheaper per transition). Use S3 multipart / Transfer Family / DataSync for bulk carrier uploads. |
| **Extraction** | Tesseract container Lambda, Map concurrency 4–5 per file; scales with Lambda concurrency | Move receipts to Textract (the option in §2) for accuracy. Request **Textract quota increases** and use async APIs (`StartExpenseAnalysis`, `StartDocumentAnalysis`) with **SNS completion notifications** instead of polling. Classify documents first (AnalyzeDocument / Comprehend classifier) so each gets the cheapest adequate API. Use Textract **custom adapters** trained on recurring layouts (cardlock receipts, carrier log templates). |
| **Processing** | Glue Python shell, single node, pandas | Switch to **Glue Spark (or EMR Serverless)** running the same logic as PySpark / pandas-on-Spark UDFs. Process incrementally from bronze partitions (job bookmarks). Use **Apache Iceberg** tables for MERGE/upsert, ACID and time travel. Window-based features (odometer chains, fill-to-fill) run per `carrier_id/vehicle_id` partition. |
| **Lineage & traceability** | Deterministic IDs, `extraction_fields`, `lineage_events`, `history/run_id=` | Keep the same IDs, but write lineage events to an Iceberg table (or DataZone / OpenLineage emitted from Glue). Iceberg snapshots replace `history/` copies (time travel by snapshot id). Use S3 Inventory + Object Lock on raw. Use CloudTrail Lake for access lineage. |
| **Query performance** | Small Parquet, crawler | Partition by `carrier_id` bucket + `reporting_quarter`. Use **Athena partition projection**. Iceberg compaction to 256–512 MB files, sorted by carrier/vehicle/date. Materialise gold aggregates. Point QuickSight SPICE at gold only. Enforce workgroup scan limits. |
| **Storage cost** | Lifecycle rules, Bucket Keys | Intelligent-Tiering for raw images (the bulk of bytes). Expire child images once Textract JSON exists (they can be regenerated from raw). Compress bronze JSON (zstd) and convert to Parquet after 90 days. Glacier Deep Archive for closed audit years beyond the retention period. S3 Storage Lens for monitoring; cost allocation tags per carrier/audit. |
| **Human review** | One reviewer | A2I private workforce with **confidence-based sampling**: review only fields below threshold, plus a random QA sample to measure engine accuracy over time. Reviewer agreement metrics feed confidence calibration. |
| **Governance** | IAM roles | **Lake Formation** row and column permissions (auditors see only their carriers; PII columns masked). Separate AWS accounts for raw, processing and analytics. Macie for PII discovery. |

---

## 11. AWS service selection: why, scalability, maintainability, cost

| Service | Why chosen | Scalability | Maintainability | Cost considerations |
|---|---|---|---|---|
| S3 | Evidence of record; layers as prefixes | Effectively unlimited | Lifecycle policies, no servers | Tiering, Bucket Keys, Parquet |
| KMS | Required SSE-KMS; key-level audit trail | Regional service | Automatic rotation | Bucket Keys cut request charges |
| EventBridge | Event-driven start, filters by prefix | High throughput | Declarative rules | Effectively free at this scale |
| Step Functions | Visible, retryable orchestration | Distributed Map / Express at scale | Diagram per execution aids support | Standard workflows charged per state transition; Express for volume |
| Lambda (container) | Tesseract OCR with the same code as the local run | Concurrency scales automatically | One Dockerfile; image pinned by digest | Pay per ms; no per-page OCR fee |
| Textract *(option)* | Better receipt accuracy; receipt and table models | Quotas raised on request; async APIs | Managed models, adapters | Per page; use the cheapest adequate API per document class |
| A2I *(option)* | Managed human-in-the-loop with audit trail | Private workforces | Templates as code | Reviewer time dominates, so confidence-targeted sampling |
| Glue (Python shell → Spark) | Serverless ETL, same Python code | Spark / EMR Serverless at scale | Versioned wheel, one codebase | Python shell 1 DPU for minutes; Spark only when needed |
| Glue Catalog / Athena | Serverless SQL for auditors | Partition projection, Iceberg | Schema in one place | Pay per TB scanned; Parquet + partitions minimise it |
| SageMaker + MLflow *(option)* | Experiments, model registry, notebooks | Managed training / processing | Model lineage | Use on demand; no always-on endpoint needed for batch scoring |
| QuickSight *(option)* | Executive dashboard for non-technical users | SPICE | Managed | Per-user/session pricing; read gold only |
| CloudFormation | Everything as code (`aws/cloudformation`) | — | Reproducible environments | — |

---

## 12. Future state: six more months and a team

**Build next**

* Telematics/ELD ingestion (GPS breadcrumbs) to compute **true jurisdiction km** by intersecting routes with province polygons (Amazon Location Service). Compare against reported splits to turn I7 / S_BC_SHARE into measured under-reporting in km and dollars.
* An IFTA tax engine applying quarterly rates to compute **tax impact per finding**, so prioritisation uses dollars rather than points.
* A carrier-level risk model across many carriers (peer groups by fleet size and region).
* Document-forensics features: image metadata, font and printer-pattern consistency, near-duplicate image hashing, and receipt-number sequence checks per station.
* An auditor case-management UI: work-list → record → field → image with the highlighted bounding box. Auditor decisions are captured as labels.

**Automate**

* CI/CD (CodePipeline / GitHub Actions): unit tests, cfn-lint, golden-dataset regression comparing `run_summary.json`, staged deployment.
* Confidence-driven A2I routing. Automated Textract adapter retraining from reviewer corrections.
* Data-quality monitoring (Glue Data Quality / Deequ) with alerts on drift in OCR confidence, flag rates and L/100 km distributions.

**Improve accuracy and reliability**

* Calibrate confidence against reviewer outcomes (isotonic regression), so 0.9 really means 90% correct.
* Use audit outcomes as labels: supervised models (gradient-boosted trees with SHAP explanations), with rule weights tuned to precision@k.
* Validate the rules with auditors; version the thresholds; A/B test new rules against historical audits.

**Scalability, governance and audit effectiveness**

* Iceberg, Lake Formation and a multi-account landing zone.
* OpenLineage / DataZone for lineage.
* Retention schedules aligned to IFTA record-keeping requirements.
* Measure audit hit-rate and recovered tax per hour of auditor time as the main measure of success.
