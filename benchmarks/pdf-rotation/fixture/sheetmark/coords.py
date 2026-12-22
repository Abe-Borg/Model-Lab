"""Conversion from sheet coordinates to PDF user space.

Markup files use sheet coordinates, which the README defines. A PDF stores positions in user space,
where y points up.
"""


def to_pdf(page, x, y):
    """Return the user-space position of sheet position (x, y) on a page."""
    return float(x), float(page.mediabox.height) - float(y)
