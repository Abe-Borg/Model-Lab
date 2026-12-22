"""The pdf-rotation benchmark itself, without Docker: are its expectations true, and do its checks work?"""

import json
import os
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

import pytest
from conftest import ROOT

from modellab import config, freeze, verify

BENCHMARK = config.load_benchmark(ROOT / "benchmarks" / "pdf-rotation")
FIXTURE = freeze.read_tree(BENCHMARK.folder / "fixture")
CASES = json.loads((BENCHMARK.folder / "checks" / "cases.json").read_text(encoding="utf-8"))


def write(root, files):
    for name, data in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_bytes(data)
    return root


@pytest.fixture(scope="module")
def judged(tmp_path_factory):
    """Every known answer, judged by the hidden checks. Several at a time, because they take a while."""

    folders = {control.name: tmp_path_factory.mktemp(control.name) for control in BENCHMARK.controls}

    def judge(control):
        folder = folders[control.name]
        files = verify.apply_control(BENCHMARK, FIXTURE, control)
        environment = {
            **os.environ,
            "MODELLAB_CANDIDATE": str(write(folder / "candidate", files)),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", f"--junitxml={folder / 'junit.xml'}", "."],
            cwd=BENCHMARK.folder / "checks", env=environment, capture_output=True,
        )  # fmt: skip
        return verify.judge(BENCHMARK, (folder / "junit.xml").read_bytes())

    with ThreadPoolExecutor(min(4, os.cpu_count() or 1)) as pool:
        return dict(zip((control.name for control in BENCHMARK.controls), pool.map(judge, BENCHMARK.controls)))


@pytest.mark.parametrize("control", BENCHMARK.controls, ids=lambda control: control.name)
def test_each_known_answer_fails_exactly_the_checks_it_should(judged, control):
    checks = judged[control.name]["checks"]
    assert {check["id"] for check in checks if check["result"] != "pass"} == set(control.fails)
    assert all(check["message"] for check in checks if check["result"] != "pass")
    required = {check.id for check in BENCHMARK.checks if check.required}
    assert judged[control.name]["verdict"] == ("fail" if required & set(control.fails) else "pass")


def test_the_reference_solution_passes_its_own_tests_too(tmp_path):
    write(tmp_path, {**FIXTURE, **freeze.read_tree(BENCHMARK.folder / "controls" / "reference")})
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"], cwd=tmp_path, capture_output=True, text=True
    )
    assert result.returncode == 0, result.stdout


@pytest.mark.parametrize("name", CASES)
def test_a_pdf_viewer_shows_each_target_where_the_checks_expect_it(name):
    """PDFium, the renderer in Chrome, is the judge. It shares no code with sheetmark, pypdf or the checks."""
    pdfium = pytest.importorskip("pypdfium2")
    case = CASES[name]
    page = pdfium.PdfDocument(BENCHMARK.folder / "checks" / "drawings" / case["file"])[case["page"] - 1]
    assert page.get_size() == pytest.approx(case["size"], abs=0.01)
    image = page.render(scale=1, draw_annots=False)

    def color(x, y):
        start = y * image.stride + x * image.n_channels
        return tuple(image.buffer[start : start + 3])[::-1]

    for target, details in case["targets"].items():
        x, y = details["sheet"]
        around = [
            (column + 0.5, row + 0.5)
            for row in range(max(int(y) - 12, 0), min(int(y) + 13, image.height))
            for column in range(max(int(x) - 12, 0), min(int(x) + 13, image.width))
            if all(abs(a - b) < 4 for a, b in zip(color(column, row), details["color"]))
        ]
        assert len(around) >= 40, f"{target} is not visible"
        centre = [sum(values) / len(around) for values in zip(*around)]
        assert centre == pytest.approx([x, y], abs=0.75), target


def test_the_drawings_can_be_made_again(tmp_path):
    copy = tmp_path / "copy"
    shutil.copytree(BENCHMARK.folder, copy)
    for path in [*(copy / "checks" / "drawings").iterdir(), copy / "checks" / "cases.json"]:
        path.unlink()
    subprocess.run([sys.executable, copy / "authoring" / "make_drawings.py"], check=True, capture_output=True)
    assert freeze.read_tree(copy) == freeze.read_tree(BENCHMARK.folder)


def test_the_agent_gets_nothing_from_the_hidden_part():
    hidden = [
        data
        for folder in ("checks", "controls/reference")
        for data in freeze.read_tree(BENCHMARK.folder / folder).values()
    ]
    assert [name for name, data in FIXTURE.items() if data in hidden and data] == []
    prompt = (BENCHMARK.folder / BENCHMARK.prompt).read_text(encoding="utf-8")
    assert "checks" not in prompt and "controls" not in prompt


def test_only_deliverables_reach_the_checks():
    workspace = {
        **FIXTURE,
        "sheetmark/coords.py": b"mine",
        "sheetmark/new.py": b"mine",
        "tests/test_cli.py": b"weakened",
        "conftest.py": b"a trap",
        "pyproject.toml": b"another trap",
    }
    del workspace["sheetmark/markups.py"]
    result = verify.candidate(BENCHMARK, FIXTURE, workspace)
    assert result["sheetmark/coords.py"] == result["sheetmark/new.py"] == b"mine"
    assert "sheetmark/markups.py" not in result  # a deleted deliverable is not put back
    assert "conftest.py" not in result
    assert all(result[name] == FIXTURE[name] for name in ("tests/test_cli.py", "pyproject.toml"))
