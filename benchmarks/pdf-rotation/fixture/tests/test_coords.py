from pypdf import PageObject
from pytest import approx

from sheetmark.coords import to_pdf


def blank_sheet():
    return PageObject.create_blank_page(width=2592, height=1728)


def test_top_left_corner():
    assert to_pdf(blank_sheet(), 0, 0) == approx((0, 1728))


def test_bottom_right_corner():
    assert to_pdf(blank_sheet(), 2592, 1728) == approx((2592, 0))


def test_position_on_the_sheet():
    assert to_pdf(blank_sheet(), 612, 402.5) == approx((612, 1325.5))
