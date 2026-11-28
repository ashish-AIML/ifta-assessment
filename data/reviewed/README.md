# Human-review values (not included in this repository)

The reviewer's transcription of the evidence is not published, because it reproduces the documents' content.

The pipeline reads two files from this folder when they exist:

| File | Content |
|---|---|
| `fuel_invoices_review.json` | reviewed values for every receipt field |
| `distance_log_2_review.csv` | reviewed values for every row of the scanned log |

Without them, the pipeline runs on machine extraction only (the same as `--no-review`). The bundled `lake/` results were produced with review; `lake_ocr_only/` without.
