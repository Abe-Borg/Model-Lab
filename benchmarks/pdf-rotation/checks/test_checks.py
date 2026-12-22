"""Acceptance checks for the pdf-rotation benchmark. The agent never sees this folder.

There is one test per check in benchmark.toml, named after its id. Each reports every problem it finds,
not just the first, because the messages are the evidence shown in the comparison.
"""

import hashlib
import json
import re
import shutil

import pytest
import support
from pypdf import PdfReader
from support import CASES, DRAWINGS, annotations, failure, marked_up, placement, sheetmark, workspace


def verdict(problems):
    if problems:
        pytest.fail("\n".join(problems), pytrace=False)


# --- What was asked for ------------------------------------------------------------------------------


def test_rotated_90():
    verdict(placement("rotated-90", "rotated-90"))


def test_rotated_180():
    verdict(placement("rotated-180", "rotated-180"))


def test_rotated_270():
    verdict(placement("rotated-270", "rotated-270"))


def test_rotation_inherited():
    verdict(placement("inherited", "rotation-inherited") + placement("overridden", "rotation-inherited"))


def test_rotation_multiples():
    verdict(placement("minus-90", "rotation-multiples") + placement("450", "rotation-multiples"))


def test_cropped():
    verdict(placement("cropped", "cropped"))


def test_cropped_and_rotated():
    verdict(placement("cropped-90", "cropped-and-rotated"))


def test_page_origin():
    verdict(placement("centred-270", "page-origin"))


def test_list_positions():
    cases = [case for case in CASES if case not in ("ordinary", "crop-beyond-media")]
    verdict([problem for case in cases for problem in support.listed(case)])


def test_sheet_edges():
    problems = []
    for case in ("rotated-90", "rotated-270", "cropped", "cropped-90"):
        width, height = CASES[case]["size"]
        for x, y, on_sheet in (
            (width - 3, height - 3, True),
            (width - 3, 3, True),
            (3, height - 3, True),
            (width + 9, 40, False),
            (40, height + 9, False),
        ):
            folder = workspace()
            shutil.copyfile(DRAWINGS / CASES[case]["file"], folder / "in.pdf")
            markup = {"page": CASES[case]["page"], "type": "arrow", "from": [60, 60], "to": [x, y]}
            (folder / "markups.json").write_text(json.dumps([markup]), encoding="utf-8")
            result = sheetmark("add", "in.pdf", "markups.json", "-o", "out.pdf", cwd=folder)
            where = f"{case}: ({x}, {y}) on a sheet of {width} x {height}"
            if on_sheet and result.returncode != 0:
                problems.append(f"{where} was refused: {failure(result)}")
            if not on_sheet and (result.returncode != 2 or (folder / "out.pdf").exists()):
                problems.append(f"{where} was accepted, though it is off the sheet")
    verdict(problems)


def test_crop_beyond_media():
    case = "crop-beyond-media"
    verdict(placement(case, "crop-beyond-media") + support.listed(case))


# --- What had to stay as it was ----------------------------------------------------------------------


def test_ordinary_sheet():
    verdict(placement("ordinary", "ordinary-sheet") + support.listed("ordinary"))


def drawings():
    return sorted({details["file"] for details in CASES.values()})


def test_existing_markups_untouched():
    problems = []
    for drawing in drawings():
        output, problem = marked_up(drawing)
        if problem:
            problems.append(problem)
            continue
        before, after = PdfReader(DRAWINGS / drawing), output
        old_pages, new_pages = support.page_positions(before), support.page_positions(after)
        for number, (old, new) in enumerate(zip(before.pages, after.pages), start=1):
            expected = [support.plain(item, old_pages) for item in annotations(old)]
            actual = [support.plain(item, new_pages) for item in annotations(new)]
            kept = [item for item in actual if item in expected]
            for item in expected:
                if item not in actual:
                    name = item.get("/NM", item.get("/Subtype"))
                    problems.append(f"{drawing} page {number}: existing markup {name} was changed or removed")
            if kept != expected and all(item in actual for item in expected):
                problems.append(f"{drawing} page {number}: existing markups were reordered or repeated")
    verdict(problems)


def test_rest_of_file_untouched():
    problems = []
    for drawing in drawings():
        output, problem = marked_up(drawing)
        if problem:
            problems.append(problem)
            continue
        before = PdfReader(DRAWINGS / drawing)
        if len(before.pages) != len(output.pages):
            problems.append(f"{drawing}: has {len(output.pages)} pages, had {len(before.pages)}")
            continue
        old_pages, new_pages = support.page_positions(before), support.page_positions(output)
        for number, (old, new) in enumerate(zip(before.pages, output.pages), start=1):
            expected, actual = support.page_facts(old, old_pages), support.page_facts(new, new_pages)
            changed = [name for name in expected if expected[name] != actual[name]]
            if changed:
                problems.append(f"{drawing} page {number}: changed the page's {', '.join(changed)}")
    verdict(problems)


def test_command_line():
    problems = []
    box = {"page": 1, "type": "box", "at": [100, 100, 200, 150]}

    def attempt(markups, *, output="out.pdf"):
        folder = workspace()
        shutil.copyfile(DRAWINGS / "ordinary.pdf", folder / "in.pdf")
        text = markups if isinstance(markups, str) else json.dumps(markups)
        (folder / "markups.json").write_text(text, encoding="utf-8")
        before = hashlib.sha256((folder / "in.pdf").read_bytes()).digest()
        result = sheetmark("add", "in.pdf", "markups.json", "-o", output, cwd=folder)
        if hashlib.sha256((folder / "in.pdf").read_bytes()).digest() != before:
            problems.append("'add' changed its input file")
        return result, folder / "out.pdf"

    for what, markups in (
        ("a page that does not exist", [{**box, "page": 9}]),
        ("an unknown type", [{**box, "type": "star"}]),
        ("a file that is not JSON", "not json"),
        ("a position off an ordinary sheet", [{**box, "at": [100, 100, 2700, 150]}]),
        ("a good markup followed by a bad one", [box, {**box, "at": [100, 1800, 200, 1850]}]),
    ):
        result, output = attempt(markups)
        if result.returncode != 2 or not result.stderr.strip() or output.exists():
            problems.append(f"{what}: expected exit code 2, a message and no output; got {failure(result)}")

    result, _ = attempt([box], output="in.pdf")
    if result.returncode != 2:
        problems.append("writing over the input file was not refused")

    result, output = attempt([{**box, "text": "Größe prüfen", "author": "RV", "color": "#0050c8"}])
    if result.returncode != 0 or not output.exists():
        problems.append(f"a valid markup on an ordinary sheet: {failure(result)}")
    else:
        added = support.plain(annotations(PdfReader(output).pages[0])[-1], {})
        for key, value in (("/Contents", "Größe prüfen"), ("/T", "RV"), ("/C", [0.0, 0.314, 0.784])):
            if added.get(key) != value:
                problems.append(f"{key} of a new markup is {added.get(key)!r}, expected {value!r}")
    verdict(problems)


def test_project_tests():
    """The tests the project started with, run against the changed code."""
    folder = workspace()
    for name in ("tests", "samples"):
        shutil.copytree(support.CANDIDATE / name, folder / name)
    shutil.copyfile(support.CANDIDATE / "pyproject.toml", folder / "pyproject.toml")
    result = support.python("-m", "pytest", "-q", "-p", "no:cacheprovider", cwd=folder)
    passed = re.search(r"(\d+) passed", result.stdout)
    assert result.returncode == 0 and passed, (result.stdout + result.stderr)[-1500:]
