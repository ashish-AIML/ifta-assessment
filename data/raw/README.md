# Evidence files (not included in this repository)

The evidence documents are not published. To run the pipeline, place these three files here:

| File | Content |
|---|---|
| `Fuel_Invoices.docx` | fuel receipts, one image per receipt |
| `Distance_log_1.xlsx` | spreadsheet trip log (sheet `commercial_driving_log_ifta_odo`) |
| `Distance_log_2.pdf` | scanned jurisdiction log, one page per image |

Then run `python -m ifta.pipeline --root .` (see `docs/SETUP_AND_RUN.md`). Without these files you can still run the tests, open the notebook and rebuild the briefing from the bundled results in `lake/`.
