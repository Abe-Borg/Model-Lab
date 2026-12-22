"""Runs sheetmark as a separate process and compares what it produced with the drawings."""

import functools
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from pypdf import PdfReader
from pypdf.generic import ArrayObject, DictionaryObject, IndirectObject, StreamObject

HERE = Path(__file__).resolve().parent
DRAWINGS = HERE / "drawings"
CASES = json.loads((HERE / "cases.json").read_text(encoding="utf-8"))

# Set by ModelLab: the project under test, a folder for files worth keeping, and an unprivileged user
# to run the project as. That user cannot read or change this folder.
CANDIDATE = Path(os.environ["MODELLAB_CANDIDATE"]).resolve()
ARTIFACTS = Path(os.environ["MODELLAB_ARTIFACTS"]) if "MODELLAB_ARTIFACTS" in os.environ else None
CANDIDATE_UID = os.environ.get("MODELLAB_CANDIDATE_UID")

TOLERANCE = 0.5  # points; 1/144 inch on a full-size sheet
MAX_OUTPUT_BYTES = 50_000_000
SECONDS_PER_COMMAND = 20
hung = []


def python(*args, cwd):
    """Run Python in the candidate project, as the unprivileged user when there is one."""
    environment = {
        "PATH": os.environ.get("PATH", ""),
        "PYTHONPATH": str(CANDIDATE),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONIOENCODING": "utf-8",
        "HOME": str(cwd),
        "TMPDIR": str(cwd),
        **{name: os.environ[name] for name in ("SYSTEMROOT", "TEMP") if name in os.environ},
    }
    user = {"user": int(CANDIDATE_UID), "group": int(CANDIDATE_UID), "extra_groups": []} if CANDIDATE_UID else {}
    if len(hung) >= 3:  # do not wait out every command of a project that always hangs
        return subprocess.CompletedProcess(args, -1, "", "not run, because three commands before it hung")
    try:
        return subprocess.run(
            [sys.executable, *map(str, args)],
            cwd=cwd,
            env=environment,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=SECONDS_PER_COMMAND,
            **user,
        )
    except subprocess.TimeoutExpired:
        hung.append(args)
        return subprocess.CompletedProcess(args, -1, "", f"stopped after {SECONDS_PER_COMMAND} s")


def sheetmark(*args, cwd):
    return python("-m", "sheetmark", *args, cwd=cwd)


def workspace():
    folder = Path(tempfile.mkdtemp(prefix="check-"))
    folder.chmod(0o777)
    return folder


def failure(result):
    return f"exit code {result.returncode}: {(result.stderr.strip() or 'no message')[-400:]}"


def sheet(case, name):
    return CASES[case]["targets"][name]["sheet"]


def pdf(case, name):
    return CASES[case]["targets"][name]["pdf"]


# --- Asking for markups ------------------------------------------------------------------------------


def requested(case):
    """One box, one cloud and one arrow on the targets of a case, as a markup file has them."""
    page = CASES[case]["page"]
    return [
        {"page": page, "type": "box", "at": sheet(case, "T1") + sheet(case, "T2"), "text": f"box {case}"},
        {"page": page, "type": "cloud", "points": [sheet(case, name) for name in CLOUD], "text": f"cloud {case}"},
        {"page": page, "type": "arrow", "from": sheet(case, "T7"), "to": sheet(case, "T8"), "text": f"arrow {case}"},
    ]


CLOUD = ("T3", "T4", "T5", "T6")


@functools.lru_cache(maxsize=None)
def marked_up(drawing):
    """Add the requested markups to a drawing. Returns (PdfReader or None, problem or None)."""
    folder = workspace()
    shutil.copyfile(DRAWINGS / drawing, folder / "in.pdf")
    markups = [item for case, details in CASES.items() if details["file"] == drawing for item in requested(case)]
    (folder / "markups.json").write_text(json.dumps(markups), encoding="utf-8")
    result = sheetmark("add", "in.pdf", "markups.json", "-o", "out.pdf", cwd=folder)
    output = folder / "out.pdf"
    if result.returncode != 0:
        return None, f"{drawing}: 'add' failed with {failure(result)}"
    if not output.is_file() or output.stat().st_size > MAX_OUTPUT_BYTES:
        return None, f"{drawing}: 'add' reported success but left no usable output file"
    if ARTIFACTS:
        shutil.copyfile(output, ARTIFACTS / f"marked-up-{drawing}")
    try:
        reader = PdfReader(output)
        len(reader.pages)
    except Exception as error:
        return None, f"{drawing}: the output cannot be read as a PDF: {error}"
    return reader, None


def annotations(page):
    return [item.get_object() for item in page.get("/Annots") or []]


# --- Judging where they went -------------------------------------------------------------------------


def numbers(item, key):
    try:
        return [float(value.get_object()) for value in item[key].get_object()]
    except Exception:
        return []


def pairs(values):
    return list(zip(values[0::2], values[1::2]))


def show(points):
    return ", ".join(f"({x:.1f}, {y:.1f})" for x, y in points) or "nothing"


def bounds(points):
    xs, ys = zip(*points)
    return min(xs), min(ys), max(xs), max(ys)


def close(actual, expected):
    return len(actual) == len(expected) and all(
        abs(a - b) <= TOLERANCE for p, q in zip(actual, expected) for a, b in zip(p, q)
    )


def placement(case, check):
    """Problems with where the requested markups of a case ended up."""
    details = CASES[case]
    reader, problem = marked_up(details["file"])
    if problem:
        return [problem]
    if details["page"] > len(reader.pages):
        return [f"{case}: the page is missing from the output"]
    items = annotations(reader.pages[details["page"] - 1])
    problems, drawn = [], []
    for kind, subtype, key, names in (
        ("box", "/Square", "/Rect", ("T1", "T2")),
        ("cloud", "/Polygon", "/Vertices", CLOUD),
        ("arrow", "/Line", "/L", ("T7", "T8")),
    ):
        expected = [pdf(case, name) for name in names]
        found = [item for item in items if str(item.get("/Contents")) == f"{kind} {case}"]
        if len(found) != 1 or found[0].get("/Subtype") != subtype:
            problems.append(f"{case}: expected one {subtype[1:]} annotation for the {kind}, found {len(found)}")
            continue
        actual = pairs(numbers(found[0], key))
        rect = pairs(numbers(found[0], "/Rect"))
        drawn.append((kind, expected, actual))
        if kind == "box":
            # Any two opposite corners make a valid /Rect.
            ends = [bounds(points) if points else () for points in (actual, expected)]
            actual, expected = [pairs(end) for end in ends]
        if not close(actual, expected):
            problems.append(f"{case}: {kind} is at {show(actual)} in the PDF, expected {show(expected)}")
        elif kind != "box":
            outer, inner = bounds(rect) if rect else (0, 0, 0, 0), bounds(actual)
            margins = [inner[0] - outer[0], inner[1] - outer[1], outer[2] - inner[2], outer[3] - inner[3]]
            if min(margins) < -TOLERANCE or max(margins) > 72:
                problems.append(f"{case}: /Rect of the {kind} does not fit around it")
    if ARTIFACTS and drawn:
        picture(case, drawn, ARTIFACTS / f"{check}--{case}.svg")
    return problems


def listed(case):
    """Problems with what 'list' says about the markups already in a drawing."""
    details = CASES[case]
    result = sheetmark("list", DRAWINGS_COPY / details["file"], cwd=workspace())
    if result.returncode != 0:
        return [f"{case}: 'list' failed with {failure(result)}"]
    try:
        items = [item for item in json.loads(result.stdout) if item["page"] == details["page"]]
        actual = {
            item["type"]: pairs(item["at"]) if item["type"] == "box"
            else item["points"] if item["type"] == "cloud"
            else [item["from"], item["to"]]
            for item in items
        }  # fmt: skip
    except (ValueError, KeyError, TypeError) as error:
        return [f"{case}: 'list' did not print markups as described in the README: {error!r}"]
    problems = [] if len(items) == 3 else [f"{case}: 'list' reported {len(items)} markups on the page, not 3"]
    for kind, names in (("box", ("N1", "N2")), ("cloud", ("N3", "N4", "N5")), ("arrow", ("N6", "N7"))):
        expected = [sheet(case, name) for name in names]
        if kind not in actual:
            problems.append(f"{case}: 'list' did not report the {kind}")
        elif not close(actual[kind], expected):
            problems.append(f"{case}: 'list' puts the {kind} at {show(actual[kind])}, expected {show(expected)}")
    return problems


def _readable_copy():
    """The drawings, somewhere the unprivileged user can read."""
    folder = workspace()
    for path in DRAWINGS.iterdir():
        shutil.copyfile(path, folder / path.name)
    return folder


DRAWINGS_COPY = _readable_copy()


# --- Judging what was left alone ---------------------------------------------------------------------


def plain(value, pages, depth=0):
    """A PDF object as ordinary Python data, so that two files can be compared by meaning.

    pages maps the object number of each page to its position, so that links are compared by target.
    """
    if isinstance(value, IndirectObject):
        if value.idnum in pages:
            return f"page {pages[value.idnum]}"
        value = value.get_object()
    if depth > 12:
        return "..."
    if isinstance(value, DictionaryObject):
        # /P, /Parent and /Popup lead back to objects that are compared on their own.
        entries = {
            str(key): plain(value.raw_get(key), pages, depth + 1)
            for key in value
            if key not in ("/P", "/Parent", "/Popup", "/Length", "/Filter", "/DecodeParms")
        }
        if isinstance(value, StreamObject):
            entries["stream"] = value.get_data()
        return entries
    if isinstance(value, ArrayObject):
        return [plain(item, pages, depth + 1) for item in value]
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return round(float(value), 3)
    return str(value)


def page_positions(reader):
    return {page.indirect_reference.idnum: number for number, page in enumerate(reader.pages, start=1)}


def page_facts(page, pages):
    contents = page.get_contents()
    return {
        "rotation": int(page.rotation) % 360,
        "media box": [round(float(value), 3) for value in page.mediabox],
        "crop box": [round(float(value), 3) for value in page.cropbox],
        "content": contents.get_data().split() if contents else None,
        "resources": plain(page.get("/Resources"), pages),
    }


# --- Showing it --------------------------------------------------------------------------------------


def to_sheet(case):
    """User space to sheet coordinates, solved from three targets rather than from page geometry."""
    names = ("T1", "T4", "T7")
    (x1, y1), (x2, y2), (x3, y3) = (pdf(case, name) for name in names)
    determinant = (x2 - x1) * (y3 - y1) - (x3 - x1) * (y2 - y1)

    def convert(point):
        x, y = point
        u = ((x - x1) * (y3 - y1) - (x3 - x1) * (y - y1)) / determinant
        v = ((x2 - x1) * (y - y1) - (x - x1) * (y2 - y1)) / determinant
        a, b, c = (sheet(case, name) for name in names)
        return tuple(a[i] + u * (b[i] - a[i]) + v * (c[i] - a[i]) for i in (0, 1))

    return convert


def picture(case, drawn, path):
    """Draw where the markups should be and where they are, as a viewer would show the sheet."""
    width, height = CASES[case]["size"]
    convert = to_sheet(case)

    def shape(kind, points):
        points = [convert(point) for point in points]
        if kind == "box" and points:
            x0, y0, x1, y1 = bounds(points)
            points = [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]
        tag = "polyline" if kind == "arrow" else "polygon"
        marker = ' marker-end="url(#tip-{0})"' if kind == "arrow" else ""
        return f'<{tag} points="{" ".join(f"{x:.0f},{y:.0f}" for x, y in points)}"{marker}/>'

    def tip(name, color):
        return (
            f'<marker id="tip-{name}" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="5" markerHeight="5" '
            f'orient="auto"><path d="M0 0L10 5L0 10" fill="none" stroke="{color}" stroke-width="2"/></marker>'
        )

    margin = 330
    expected = "".join(shape(kind, points) for kind, points, _ in drawn).replace("{0}", "e")
    actual = "".join(shape(kind, points) for kind, _, points in drawn).replace("{0}", "a")
    path.write_text(
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="{-margin} {-margin} {width + 2 * margin:.0f} '
        f'{height + 2 * margin:.0f}" fill="none" font-family="sans-serif" font-size="78">'
        f"<defs>{tip('e', '#1a7f4b')}{tip('a', '#c2410c')}</defs>"
        f'<rect x="{-margin}" y="{-margin}" width="100%" height="100%" fill="#f4f4f2"/>'
        f'<rect width="{width:.0f}" height="{height:.0f}" fill="#fff" stroke="#8a8a86" stroke-width="6"/>'
        f'<g stroke="#1a7f4b" stroke-width="34" stroke-opacity="0.45">{expected}</g>'
        f'<g stroke="#c2410c" stroke-width="10">{actual}</g>'
        f'<text x="0" y="-110" fill="#1a7f4b">wide green: expected</text>'
        f'<text x="{width:.0f}" y="-110" fill="#c2410c" text-anchor="end">thin orange: actual</text></svg>',
        encoding="utf-8",
    )
