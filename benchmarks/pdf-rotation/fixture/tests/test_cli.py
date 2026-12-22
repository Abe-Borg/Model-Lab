import json
from pathlib import Path

import pytest
from pypdf import PdfReader

from sheetmark.cli import main

SAMPLES = Path(__file__).parent.parent / "samples"
PLAN = SAMPLES / "A-101.pdf"


def add(tmp_path, markups, source=PLAN):
    markup_file, output = tmp_path / "markups.json", tmp_path / "out.pdf"
    markup_file.write_text(json.dumps(markups), encoding="utf-8")
    return main(["add", str(source), str(markup_file), "-o", str(output)]), output


def added(output, page=0):
    items = [item.get_object() for item in PdfReader(output).pages[page]["/Annots"]]
    return [item for item in items if str(item.get("/NM", "")).startswith("sheetmark-")]


def test_box(tmp_path):
    code, output = add(tmp_path, [{"page": 1, "type": "box", "at": [612, 402, 756, 474], "text": "Check"}])
    assert code == 0
    [box] = added(output)
    assert box["/Subtype"] == "/Square"
    assert box["/Rect"] == pytest.approx([612, 1254, 756, 1326])
    assert box["/Contents"] == "Check"


def test_cloud_and_arrow(tmp_path):
    code, output = add(
        tmp_path,
        [
            {"page": 1, "type": "cloud", "points": [[1000, 500], [1200, 500], [1100, 650]]},
            {"page": 2, "type": "arrow", "from": [400, 900], "to": [500, 850], "color": "#0050c8"},
        ],
    )
    assert code == 0
    [cloud] = added(output)
    assert cloud["/Subtype"] == "/Polygon"
    assert cloud["/Vertices"] == pytest.approx([1000, 1228, 1200, 1228, 1100, 1078])
    [arrow] = added(output, page=1)
    assert arrow["/L"] == pytest.approx([400, 828, 500, 878])
    assert arrow["/LE"] == ["/None", "/OpenArrow"]


def test_list_returns_what_was_added(tmp_path, capsys):
    markups = json.loads((SAMPLES / "markups.json").read_text(encoding="utf-8"))
    code, output = add(tmp_path, markups)
    assert code == 0
    assert main(["list", str(output)]) == 0
    listed = json.loads(capsys.readouterr().out)
    mine = [item for item in listed if item["author"] == "RV"]
    assert mine == [{k: v for k, v in item.items() if k != "color"} for item in markups]


@pytest.mark.parametrize(
    "markup, message",
    [
        ({"page": 7, "type": "box", "at": [1, 1, 2, 2]}, "no page 7"),
        ({"page": 1, "type": "box", "at": [1, 1, 2]}, "'at' must be"),
        ({"page": 1, "type": "blob"}, "unknown type"),
        ({"page": 1, "type": "arrow", "from": [10, 10], "to": [2593, 10]}, "off the sheet"),
    ],
)
def test_errors_leave_no_output(tmp_path, capsys, markup, message):
    code, output = add(tmp_path, [markup])
    assert code == 2
    assert message in capsys.readouterr().err
    assert not output.exists()
