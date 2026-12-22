"""Markups: reading markup files and building annotations."""

import json
from dataclasses import dataclass

from pypdf.generic import (
    ArrayObject,
    DictionaryObject,
    FloatObject,
    NameObject,
    NumberObject,
    TextStringObject,
)

from .coords import to_pdf

PRINT_FLAG = 4
LINE_WIDTH = 2
# Room around clouds and arrows so that viewers do not clip scallops and arrowheads.
PADDING = 12


class MarkupError(ValueError):
    """A markup file, or a markup in it, cannot be used."""


@dataclass(frozen=True)
class Markup:
    page: int
    type: str
    points: tuple
    text: str = ""
    author: str = ""
    color: str = "#ff0000"


def load(path):
    """Read a markup file."""
    try:
        with open(path, encoding="utf-8") as file:
            items = json.load(file)
    except (OSError, ValueError) as error:
        raise MarkupError(f"cannot read {path}: {error}") from error
    if not isinstance(items, list):
        raise MarkupError(f"{path} must contain a list of markups")
    return [_parse(number, item) for number, item in enumerate(items, start=1)]


def _parse(number, item):
    if not isinstance(item, dict):
        raise MarkupError(f"markup {number} must be an object")
    kind = item.get("type")
    if kind == "box":
        at = item.get("at")
        if not isinstance(at, list) or len(at) != 4:
            raise MarkupError(f"markup {number}: 'at' must be [left, top, right, bottom]")
        points = [at[:2], at[2:]]
    elif kind == "cloud":
        points = item.get("points")
        if not isinstance(points, list) or len(points) < 3:
            raise MarkupError(f"markup {number}: 'points' must have three or more corners")
    elif kind == "arrow":
        points = [item.get("from"), item.get("to")]
    else:
        raise MarkupError(f"markup {number}: unknown type {kind!r}")

    page = item.get("page")
    if not isinstance(page, int) or isinstance(page, bool) or page < 1:
        raise MarkupError(f"markup {number}: 'page' must be a page number from 1")
    color = str(item.get("color", "#ff0000"))
    _rgb(number, color)
    return Markup(
        page=page,
        type=kind,
        points=tuple(_point(number, point) for point in points),
        text=str(item.get("text", "")),
        author=str(item.get("author", "")),
        color=color,
    )


def _point(number, value):
    if (
        not isinstance(value, list)
        or len(value) != 2
        or not all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in value)
    ):
        raise MarkupError(f"markup {number}: a position must be [x, y]")
    return float(value[0]), float(value[1])


def _rgb(number, color):
    try:
        if len(color) != 7 or color[0] != "#":
            raise ValueError
        return [int(color[i : i + 2], 16) / 255 for i in (1, 3, 5)]
    except ValueError:
        raise MarkupError(f"markup {number}: color must look like '#ff0000'") from None


def check_on_sheet(page, number, markup):
    """Raise MarkupError if any position of the markup is off the sheet."""
    width, height = float(page.mediabox.width), float(page.mediabox.height)
    for x, y in markup.points:
        if not (0 <= x <= width and 0 <= y <= height):
            raise MarkupError(
                f"markup {number}: ({x:g}, {y:g}) is off the sheet, "
                f"which is {width:g} x {height:g} points"
            )


def annotation(page, number, markup):
    """Build the PDF annotation for a markup on a page."""
    points = [to_pdf(page, x, y) for x, y in markup.points]
    result = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Annot"),
            NameObject("/NM"): TextStringObject(f"sheetmark-{number}"),
            NameObject("/F"): NumberObject(PRINT_FLAG),
            NameObject("/C"): _numbers(_rgb(number, markup.color)),
            NameObject("/BS"): DictionaryObject({NameObject("/W"): NumberObject(LINE_WIDTH)}),
            NameObject("/Contents"): TextStringObject(markup.text),
            NameObject("/T"): TextStringObject(markup.author),
        }
    )
    if markup.type == "box":
        result[NameObject("/Subtype")] = NameObject("/Square")
        result[NameObject("/Rect")] = _bounds(points, 0)
    elif markup.type == "cloud":
        result[NameObject("/Subtype")] = NameObject("/Polygon")
        result[NameObject("/Vertices")] = _numbers(v for point in points for v in point)
        result[NameObject("/Rect")] = _bounds(points, PADDING)
        result[NameObject("/BE")] = DictionaryObject(
            {NameObject("/S"): NameObject("/C"), NameObject("/I"): NumberObject(1)}
        )
    else:
        result[NameObject("/Subtype")] = NameObject("/Line")
        result[NameObject("/L")] = _numbers(v for point in points for v in point)
        result[NameObject("/Rect")] = _bounds(points, PADDING)
        result[NameObject("/LE")] = ArrayObject([NameObject("/None"), NameObject("/OpenArrow")])
    return result


def _bounds(points, padding):
    xs, ys = zip(*points)
    return _numbers(
        [min(xs) - padding, min(ys) - padding, max(xs) + padding, max(ys) + padding]
    )


def _numbers(values):
    return ArrayObject(FloatObject(round(value, 3)) for value in values)
