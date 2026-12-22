"""Adding markups to PDF files and listing the ones they contain."""

from pypdf import PdfReader, PdfWriter
from pypdf.generic import ArrayObject, FloatObject, NameObject

from .coords import to_pdf, to_sheet
from .markups import MarkupError, annotation, check_on_sheet


def add_markups(source, markups, target):
    """Write a copy of a PDF with markups added."""
    writer = PdfWriter(clone_from=PdfReader(source))
    for page in writer.pages:
        if page.rotation:
            for reference in page.get("/Annots") or []:
                item = reference.get_object()
                x0, y0, x1, y1 = (float(value) for value in item["/Rect"])
                height = float(page.mediabox.height)
                corners = (*to_pdf(page, x0, height - y0), *to_pdf(page, x1, height - y1))
                item[NameObject("/Rect")] = ArrayObject(FloatObject(value) for value in corners)
    for number, markup in enumerate(markups, start=1):
        if markup.page > len(writer.pages):
            raise MarkupError(
                f"markup {number}: there is no page {markup.page}, "
                f"the file has {len(writer.pages)}"
            )
        page = writer.pages[markup.page - 1]
        check_on_sheet(page, number, markup)
        writer.add_annotation(page, annotation(page, number, markup))
    with open(target, "wb") as file:
        writer.write(file)


def list_markups(source):
    """Return the markups in a PDF, in the form used by markup files."""
    result = []
    for number, page in enumerate(PdfReader(source).pages, start=1):
        for reference in page.get("/Annots") or []:
            item = reference.get_object()
            kind = item.get("/Subtype")
            if kind == "/Square":
                x0, y0, x1, y1 = (float(value) for value in item["/Rect"])
                xs, ys = zip(to_sheet(page, x0, y0), to_sheet(page, x1, y1))
                markup = {"type": "box", "at": _rounded(min(xs), min(ys), max(xs), max(ys))}
            elif kind == "/Polygon":
                values = [float(value) for value in item["/Vertices"]]
                corners = zip(values[0::2], values[1::2])
                markup = {"type": "cloud", "points": [_rounded(*to_sheet(page, x, y)) for x, y in corners]}
            elif kind == "/Line":
                x0, y0, x1, y1 = (float(value) for value in item["/L"])
                markup = {
                    "type": "arrow",
                    "from": _rounded(*to_sheet(page, x0, y0)),
                    "to": _rounded(*to_sheet(page, x1, y1)),
                }
            else:
                continue
            result.append(
                {
                    "page": number,
                    **markup,
                    "text": str(item.get("/Contents", "")),
                    "author": str(item.get("/T", "")),
                }
            )
    return result


def _rounded(*values):
    return [round(value, 2) for value in values]
