"""Shape test for the Textract adapter using a hand-built miniature response (no AWS call)."""
import sys, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))
from ifta.textract_adapter import expense_to_lines, tables_to_grids
from ifta.extract import parse_receipt_lines


def test_expense():
    resp = {"ExpenseDocuments": [{"Blocks": [
        {"BlockType": "LINE", "Text": "PETRO-CANADA", "Confidence": 99.1},
        {"BlockType": "LINE", "Text": "2016-03-16 09:56", "Confidence": 97.0},
        {"BlockType": "LINE", "Text": "LITRES L 46.445", "Confidence": 96.5},
        {"BlockType": "LINE", "Text": "TOTAL OWED $ 40.83", "Confidence": 98.0}],
        "SummaryFields": [{"Type": {"Text": "TOTAL"}, "ValueDetection": {"Text": "40.83", "Confidence": 98.0}}]}]}
    out = expense_to_lines(resp)
    f = parse_receipt_lines(out["lines"])
    assert f["litres"][0] == 46.445 and f["total"][0] == 40.83 and str(f["date"][0]) == "2016-03-16"
    assert out["summary_fields"]["total"]["text"] == "40.83"


def test_tables():
    w = lambda i, t: {"Id": i, "BlockType": "WORD", "Text": t, "Confidence": 95.0}
    cell = lambda i, r, c, wid: {"Id": i, "BlockType": "CELL", "RowIndex": r, "ColumnIndex": c,
                                 "Relationships": [{"Type": "CHILD", "Ids": [wid]}]}
    blocks = [{"Id": "t", "BlockType": "TABLE", "Page": 3, "Relationships": [{"Type": "CHILD", "Ids": ["c1", "c2"]}]},
              cell("c1", 1, 1, "w1"), cell("c2", 2, 2, "w2"), w("w1", "DATE"), w("w2", "731600")]
    g = tables_to_grids([{"Blocks": blocks}])
    assert g[0]["page"] == 3 and g[0]["rows"][1][1]["text"] == "731600"


if __name__ == "__main__":
    test_expense(); test_tables(); print("textract adapter tests passed")
