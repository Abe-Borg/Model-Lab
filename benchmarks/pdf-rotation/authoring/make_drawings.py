"""Draw the PDF sheets of the pdf-rotation benchmark.

The PDFs and checks/cases.json are frozen: trials and checks use the committed files, not this script.
It is kept so that anyone can see how the drawings were made. Running it again must reproduce them:

    python benchmarks/pdf-rotation/authoring/make_drawings.py

Each test page carries small coloured discs ("targets") painted at known user-space positions. The
hidden checks ask sheetmark to put markups on the targets as a viewer shows them, then look at where the
markups are in user space. So the expected values are positions in the drawing, not the output of
another implementation. tests/test_benchmark.py renders every page with PDFium and confirms that each
target appears where cases.json says it does.

Everything here is synthetic. Uses only the standard library.
"""

import colorsys
import json
import random
from dataclasses import dataclass
from pathlib import Path

BENCHMARK = Path(__file__).resolve().parent.parent
DISC_RADIUS = 5


class Pdf:
    """Just enough of a PDF writer to control every byte, page-tree inheritance included."""

    def __init__(self):
        self.objects = []

    def add(self, body=None):
        self.objects.append(body)
        return len(self.objects)

    def stream(self, entries, data):
        head = f"<< {entries} /Length {len(data)} >>\nstream\n".encode("latin-1")
        return self.add(head + data + b"\nendstream")

    def save(self, root):
        out = bytearray(b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n")
        offsets = []
        for number, body in enumerate(self.objects, start=1):
            offsets.append(len(out))
            data = body if isinstance(body, bytes) else body.encode("latin-1")
            out += b"%d 0 obj\n" % number + data + b"\nendobj\n"
        start = len(out)
        out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(offsets) + 1)
        for offset in offsets:
            out += b"%010d 00000 n \n" % offset
        out += (
            b"trailer\n<< /Size %d /Root %d 0 R >>\nstartxref\n%d\n%%%%EOF\n"
            % (len(offsets) + 1, root, start)
        )
        return bytes(out)


@dataclass
class Page:
    media: tuple
    crop: tuple | None = None
    rotate: int | None = None  # as written on the page; None leaves /Rotate out
    shown_rotate: int = 0  # what a viewer does: 0, 90, 180 or 270 clockwise
    sheet: str = "M-201"
    title: str = "LEVEL 2 MECHANICAL PLAN"
    case: str | None = None  # name in cases.json; None draws no targets

    def visible(self):
        """The part of the page a viewer shows: the crop box, never beyond the media box."""
        if self.crop is None:
            return self.media
        return (
            max(self.media[0], self.crop[0]),
            max(self.media[1], self.crop[1]),
            min(self.media[2], self.crop[2]),
            min(self.media[3], self.crop[3]),
        )

    def size(self):
        left, bottom, right, top = self.visible()
        size = (right - left, top - bottom)
        return size if self.shown_rotate in (0, 180) else size[::-1]

    def matrix(self):
        """The PDF matrix [a b c d e f] that takes sheet coordinates to user space."""
        left, bottom, right, top = self.visible()
        return {
            0: (1, 0, 0, -1, left, top),
            90: (0, 1, 1, 0, left, bottom),
            180: (-1, 0, 0, 1, right, bottom),
            270: (0, -1, -1, 0, right, top),
        }[self.shown_rotate]

    def to_pdf(self, point):
        a, b, c, d, e, f = self.matrix()
        x, y = point
        return (a * x + c * y + e, b * x + d * y + f)


def num(value):
    return f"{value:.3f}".rstrip("0").rstrip(".") if value != int(value) else str(int(value))


def nums(values):
    return " ".join(num(value) for value in values)


class Canvas:
    """Content stream operators, in whatever coordinate system is current."""

    def __init__(self):
        self.ops = []

    def op(self, text):
        self.ops.append(text)

    def line(self, *points, width=1.0, gray=0.35, dash=None):
        path = [f"{nums(points[0])} m"] + [f"{nums(point)} l" for point in points[1:]]
        self.op(f"{num(gray)} G {num(width)} w [{dash or ''}] 0 d {' '.join(path)} S")

    def rect(self, x0, y0, x1, y1, width=1.0, gray=0.35):
        self.op(f"{num(gray)} G {num(width)} w [] 0 d {nums((x0, y0, x1 - x0, y1 - y0))} re S")

    def circle(self, x, y, radius, paint):
        k = 0.5523 * radius
        self.op(
            f"{nums((x + radius, y))} m "
            f"{nums((x + radius, y + k, x + k, y + radius, x, y + radius))} c "
            f"{nums((x - k, y + radius, x - radius, y + k, x - radius, y))} c "
            f"{nums((x - radius, y - k, x - k, y - radius, x, y - radius))} c "
            f"{nums((x + k, y - radius, x + radius, y - k, x + radius, y))} c {paint}"
        )

    def text(self, x, y, size, string, gray=0.15):
        """Text that reads upright in a coordinate system whose y axis points down."""
        escaped = string.replace("\\", r"\\").replace("(", r"\(").replace(")", r"\)")
        self.op(f"{num(gray)} g BT /F1 {num(size)} Tf 1 0 0 -1 {nums((x, y))} Tm ({escaped}) Tj ET")


def draw_sheet(canvas, page):
    """A plausible plan sheet, in sheet coordinates. Greys only, so targets stand out."""
    width, height = page.size()
    plan_right = width - 330
    canvas.rect(24, 24, width - 24, height - 24, width=2.5, gray=0.1)
    canvas.rect(width - 300, 24, width - 24, height - 24, width=1.5, gray=0.1)
    for y in (height - 420, height - 300, height - 180, height - 96):
        canvas.line((width - 300, y), (width - 24, y), gray=0.1)
    canvas.text(width - 284, height - 366, 15, "SAMPLE BUILDING")
    canvas.text(width - 284, height - 342, 11, "SYNTHETIC SHEET FOR SOFTWARE TESTS")
    canvas.text(width - 284, height - 246, 14, page.title)
    canvas.text(width - 284, height - 132, 10, 'SCALE: 1/8" = 1\'-0"')
    canvas.text(width - 284, height - 48, 42, page.sheet)

    columns = [150 + i * (plan_right - 230) / 5 for i in range(6)]
    rows = [170 + i * (height - 330) / 4 for i in range(5)]
    for number, x in enumerate(columns, start=1):
        canvas.line((x, 110), (x, height - 90), width=0.6, gray=0.7, dash="18 4 4 4")
        canvas.op("0.35 G 1 w [] 0 d")
        canvas.circle(x, 92, 18, "S")
        canvas.text(x - 4, 97, 14, str(number))
    for letter, y in zip("ABCDE", rows):
        canvas.line((82, y), (plan_right, y), width=0.6, gray=0.7, dash="18 4 4 4")
        canvas.op("0.35 G 1 w [] 0 d")
        canvas.circle(64, y, 18, "S")
        canvas.text(59, y + 5, 14, letter)

    canvas.rect(columns[0], rows[0], columns[-1], rows[-1], width=5, gray=0.25)
    canvas.line((columns[2], rows[0]), (columns[2], rows[2]), width=3, gray=0.4)
    canvas.line((columns[2], rows[2]), (columns[-1], rows[2]), width=3, gray=0.4)
    canvas.line((columns[0], rows[3]), (columns[3], rows[3]), width=3, gray=0.4)

    duct = (rows[1] + rows[2]) / 2
    for offset in (-14, 14):
        canvas.line((columns[0] + 190, duct + offset), (columns[4] + 60, duct + offset), gray=0.45)
    for column in columns[1:5]:
        x = column + 40
        for offset in (-8, 8):
            canvas.line((x + offset, duct + 14), (x + offset, duct + 150), gray=0.45)
        canvas.rect(x - 24, duct + 150, x + 24, duct + 198, gray=0.45)
        canvas.line((x - 24, duct + 150), (x + 24, duct + 198), gray=0.45)
        canvas.line((x + 24, duct + 150), (x - 24, duct + 198), gray=0.45)
    canvas.rect(columns[0] + 46, duct - 40, columns[0] + 190, duct + 40, width=2, gray=0.3)
    canvas.text(columns[0] + 90, duct + 5, 14, "AHU-1")
    canvas.line((columns[0] + 60, rows[3] + 60), (columns[4], rows[3] + 60), width=2, gray=0.5)
    canvas.text(columns[1] + 20, rows[3] + 52, 11, "4 IN. CHILLED WATER SUPPLY")


# Boxes, clouds and arrows, spread over the part of the sheet that exists in every case. T* are where
# the checks ask for new markups. N* carry markups that are already there.
TARGETS = {
    "T1": (212, 246), "T2": (388, 351),
    "T3": (742, 288), "T4": (1015, 262), "T5": (1076, 497), "T6": (709, 431),
    "T7": (263, 1093), "T8": (497, 871),
    "N1": (861, 935), "N2": (1132, 1018),
    "N3": (571, 1207), "N4": (806, 1183), "N5": (689, 1352),
    "N6": (1212, 338), "N7": (1391, 467),
}  # fmt: skip


def targets_for(case):
    """Shift each group of targets by a few points so that no two cases share positions."""
    source = random.Random(f"pdf-rotation/{case}")
    result = {}
    for group in (("T1", "T2"), ("T3", "T4", "T5", "T6"), ("T7", "T8"), ("N1", "N2"), ("N3", "N4", "N5"), ("N6", "N7")):
        dx, dy = source.randrange(-40, 41), source.randrange(-40, 41)
        for name in group:
            x, y = TARGETS[name]
            result[name] = (x + dx, y + dy)
    return result


def disc_color(name):
    index = list(TARGETS).index(name)
    return tuple(round(v * 255) for v in colorsys.hsv_to_rgb(index / len(TARGETS), 1, 0.85))


def bounds(points, padding=0):
    xs, ys = zip(*points)
    return (min(xs) - padding, min(ys) - padding, max(xs) + padding, max(ys) + padding)


def existing_annotations(pdf, page, targets, next_page):
    """Markups made earlier by another program, which nothing may disturb."""

    def appearance(rect, body):
        size = (rect[2] - rect[0], rect[3] - rect[1])
        entries = f"/Type /XObject /Subtype /Form /BBox [0 0 {nums(size)}] /Resources << >>"
        return pdf.stream(entries, body(size).encode("latin-1"))

    def frame(size):
        return f"0 0.45 0.2 RG 2 w {nums((1, 1, size[0] - 2, size[1] - 2))} re S"

    box = bounds([page.to_pdf(targets["N1"]), page.to_pdf(targets["N2"])])
    corners = [page.to_pdf(targets[name]) for name in ("N3", "N4", "N5")]
    around = bounds(corners, 9)
    ends = [page.to_pdf(targets[name]) for name in ("N6", "N7")]
    reach = bounds(ends, 9)
    note = bounds([page.to_pdf((1180, 1130)), page.to_pdf((1340, 1170))])
    pin = page.to_pdf((1240, 640))
    link = bounds([page.to_pdf((1200, 760)), page.to_pdf((1300, 790))])

    square = pdf.add(
        f"<< /Type /Annot /Subtype /Square /Rect [{nums(box)}] /C [0 0.45 0.2] /F 4 /NM (pm-1041) "
        f"/T (P. Morgan) /Contents (Coordinate with structural) /M (D:20260914101500Z) /CA 0.8 "
        f"/RC (<body><p>Coordinate with structural</p></body>) "
        f"/AP << /N {appearance(box, frame)} 0 R >> >>"
    )
    polygon = pdf.add(
        f"<< /Type /Annot /Subtype /Polygon /Rect [{nums(around)}] "
        f"/Vertices [{nums(v for corner in corners for v in corner)}] /C [0 0.45 0.2] /F 4 "
        f"/NM (pm-1042) /T (P. Morgan) /Contents (Access clearance) /M (D:20260914101622Z) "
        f"/AP << /N {appearance(around, frame)} 0 R >> >>"
    )
    arrow = pdf.add(
        f"<< /Type /Annot /Subtype /Line /Rect [{nums(reach)}] /L [{nums(v for end in ends for v in end)}] "
        f"/LE [/None /ClosedArrow] /C [0 0.45 0.2] /F 4 /NM (pm-1045) /T (P. Morgan) "
        f"/Contents (Offset around beam) /M (D:20260914102110Z) >>"
    )
    free_text = pdf.add(
        f"<< /Type /Annot /Subtype /FreeText /Rect [{nums(note)}] /DA (0 0.45 0.2 rg /Helv 12 Tf) "
        f"/F 4 /NM (pm-1043) /T (P. Morgan) /Contents (See RFI 14) /Rotate {page.shown_rotate} "
        f"/AP << /N {appearance(note, frame)} 0 R >> >>"
    )
    sticky, popup = pdf.add(), pdf.add()
    pdf.objects[sticky - 1] = (
        f"<< /Type /Annot /Subtype /Text /Rect [{nums((pin[0], pin[1], pin[0] + 20, pin[1] + 20))}] "
        f"/Name /Comment /F 28 /NM (pm-1044) /T (P. Morgan) /Contents (Verify in field) "
        f"/Popup {popup} 0 R >>"
    )
    pdf.objects[popup - 1] = (
        f"<< /Type /Annot /Subtype /Popup /Rect [{nums((pin[0] + 30, pin[1], pin[0] + 210, pin[1] + 90))}] "
        f"/Parent {sticky} 0 R /Open false >>"
    )
    jump = pdf.add(
        f"<< /Type /Annot /Subtype /Link /Rect [{nums(link)}] /Border [0 0 0] "
        f"/A << /S /GoTo /D [{next_page} 0 R /Fit] >> >>"
    )
    return [square, polygon, free_text, sticky, popup, jump, arrow]


def build(pages, inherited_rotate=None):
    """Return (PDF bytes, cases) for a list of pages."""
    pdf = Pdf()
    font = pdf.add("<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>")
    tree, catalog = pdf.add(), pdf.add()
    page_numbers = [pdf.add() for _ in pages]
    cases = {}
    for index, page in enumerate(pages):
        targets = targets_for(page.case or page.sheet)
        canvas = Canvas()
        canvas.op("q")
        canvas.op(f"{nums(page.matrix())} cm")
        draw_sheet(canvas, page)
        canvas.op("Q")
        if page.crop:  # plotter marks outside the visible area
            left, bottom, right, top = page.media
            canvas.rect(left + 6, bottom + 6, right - 6, top - 6, gray=0.6)
        if page.case:
            for name, point in targets.items():
                canvas.op(f"{nums(round(v / 255, 5) for v in disc_color(name))} rg")
                canvas.circle(*page.to_pdf(point), DISC_RADIUS, "f")
        contents = pdf.stream("", "\n".join(canvas.ops).encode("latin-1"))
        other = page_numbers[(index + 1) % len(pages)]
        annotations = existing_annotations(pdf, page, targets, other)

        entries = [f"/Type /Page /Parent {tree} 0 R /MediaBox [{nums(page.media)}]"]
        if page.crop:
            entries.append(f"/CropBox [{nums(page.crop)}]")
        if page.rotate is not None:
            entries.append(f"/Rotate {page.rotate}")
        entries.append(f"/Resources << /Font << /F1 {font} 0 R >> >> /Contents {contents} 0 R")
        entries.append(f"/Annots [{' '.join(f'{number} 0 R' for number in annotations)}]")
        pdf.objects[page_numbers[index] - 1] = f"<< {' '.join(entries)} >>"

        if page.case:
            cases[page.case] = {
                "page": index + 1,
                "size": page.size(),
                "targets": {
                    name: {
                        "sheet": point,
                        "pdf": page.to_pdf(point),
                        "color": disc_color(name),
                    }
                    for name, point in targets.items()
                },
            }
    kids = " ".join(f"{number} 0 R" for number in page_numbers)
    rotate = "" if inherited_rotate is None else f" /Rotate {inherited_rotate}"
    pdf.objects[tree - 1] = f"<< /Type /Pages /Count {len(pages)} /Kids [{kids}]{rotate} >>"
    pdf.objects[catalog - 1] = f"<< /Type /Catalog /Pages {tree} 0 R >>"
    return pdf.save(catalog), cases


LANDSCAPE = (0, 0, 2592, 1728)  # 36 x 24 inches as drawn
PORTRAIT = (0, 0, 1728, 2592)  # the same sheet as many CAD plotters store it
NOTES = Page(LANDSCAPE, sheet="M-001", title="GENERAL NOTES")

DRAWINGS = {
    "ordinary.pdf": ([Page(LANDSCAPE, case="ordinary"), NOTES], None),
    "rotated-90.pdf": ([Page(PORTRAIT, rotate=90, shown_rotate=90, case="rotated-90"), NOTES], None),
    "rotated-180.pdf": ([Page(LANDSCAPE, rotate=180, shown_rotate=180, case="rotated-180"), NOTES], None),
    "rotated-270.pdf": ([Page(PORTRAIT, rotate=270, shown_rotate=270, case="rotated-270"), NOTES], None),
    # /Rotate sits on the page tree. The second page overrides it.
    "inherited.pdf": (
        [
            Page(PORTRAIT, shown_rotate=90, case="inherited"),
            Page(LANDSCAPE, rotate=0, shown_rotate=0, case="overridden"),
        ],
        90,
    ),
    # Any multiple of 90 is a valid /Rotate.
    "other-multiples.pdf": (
        [
            Page(PORTRAIT, rotate=-90, shown_rotate=270, case="minus-90"),
            Page(PORTRAIT, rotate=450, shown_rotate=90, case="450"),
        ],
        None,
    ),
    "cropped.pdf": (
        [Page((0, 0, 2664, 1800), crop=(108, 54, 2628, 1746), case="cropped"), NOTES],
        None,
    ),
    "cropped-90.pdf": (
        [Page((0, 0, 1800, 2664), crop=(54, 36, 1746, 2556), rotate=90, shown_rotate=90, case="cropped-90"), NOTES],
        None,
    ),
    # Some CAD programs put the origin in the middle of the sheet.
    "centred-270.pdf": (
        [Page((-864, -1296, 864, 1296), rotate=270, shown_rotate=270, case="centred-270"), NOTES],
        None,
    ),
    # Viewers show no more than the media box, whatever the crop box says.
    "crop-beyond-media.pdf": (
        [Page((0, 0, 1728, 2592), crop=(-90, -54, 1692, 2520), rotate=90, shown_rotate=90, case="crop-beyond-media"), NOTES],
        None,
    ),
}  # fmt: skip

SAMPLES = {
    "A-101.pdf": ([Page(LANDSCAPE, sheet="A-101", title="LEVEL 1 FLOOR PLAN"), NOTES], None),
    "M-201.pdf": ([Page(PORTRAIT, rotate=90, shown_rotate=90), NOTES], None),
}


def main():
    cases = {}
    for name, (pages, inherited_rotate) in DRAWINGS.items():
        data, found = build(pages, inherited_rotate)
        (BENCHMARK / "checks" / "drawings" / name).write_bytes(data)
        cases.update({case: {"file": name, **details} for case, details in found.items()})
    text = json.dumps(cases, indent=1)
    (BENCHMARK / "checks" / "cases.json").write_bytes((text + "\n").encode("utf-8"))
    for name, (pages, inherited_rotate) in SAMPLES.items():
        (BENCHMARK / "fixture" / "samples" / name).write_bytes(build(pages, inherited_rotate)[0])


if __name__ == "__main__":
    main()
