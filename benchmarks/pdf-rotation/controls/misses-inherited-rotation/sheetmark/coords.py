"""Conversion between sheet coordinates and PDF user space.

Markup files use sheet coordinates, which the README defines. A PDF stores positions in user space,
where y points up. What a viewer shows is the part of the media box inside the crop box, turned
clockwise by /Rotate.
"""


def visible_area(page):
    """Return the left, bottom, right and top of the shown area, in user space."""
    media, crop = page.mediabox, page.cropbox
    return (
        max(float(media.left), float(crop.left)),
        max(float(media.bottom), float(crop.bottom)),
        min(float(media.right), float(crop.right)),
        min(float(media.top), float(crop.top)),
    )


def rotation(page):
    """Return the clockwise rotation a viewer applies: 0, 90, 180 or 270."""
    own = page.indirect_reference.get_object() if page.indirect_reference else page
    return int(own.get("/Rotate", 0)) % 360


def sheet_size(page):
    """Return the width and height of the sheet as shown."""
    left, bottom, right, top = visible_area(page)
    size = right - left, top - bottom
    return size if rotation(page) in (0, 180) else size[::-1]


def to_pdf(page, x, y):
    """Return the user-space position of sheet position (x, y) on a page."""
    left, bottom, right, top = visible_area(page)
    return {
        0: (left + x, top - y),
        90: (left + y, bottom + x),
        180: (right - x, bottom + y),
        270: (right - y, top - x),
    }[rotation(page)]


def to_sheet(page, x, y):
    """Return the sheet position of user-space position (x, y) on a page."""
    left, bottom, right, top = visible_area(page)
    return {
        0: (x - left, top - y),
        90: (y - bottom, x - left),
        180: (right - x, y - bottom),
        270: (top - y, right - x),
    }[rotation(page)]
