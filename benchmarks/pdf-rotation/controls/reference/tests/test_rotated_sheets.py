import pytest
from pypdf import PageObject
from pypdf.generic import NameObject, NumberObject, RectangleObject

from sheetmark.coords import sheet_size, to_pdf, to_sheet


def sheet(rotate, crop=(54, 36, 1746, 2556)):
    page = PageObject.create_blank_page(width=1800, height=2664)
    page[NameObject("/Rotate")] = NumberObject(rotate)
    page.cropbox = RectangleObject(crop)
    return page


@pytest.mark.parametrize(
    "rotate, size, corner",
    [
        (0, (1692, 2520), (54, 2556)),
        (90, (2520, 1692), (54, 36)),
        (180, (1692, 2520), (1746, 36)),
        (270, (2520, 1692), (1746, 2556)),
        (-90, (2520, 1692), (1746, 2556)),
        (450, (2520, 1692), (54, 36)),
    ],
)
def test_rotation(rotate, size, corner):
    page = sheet(rotate)
    assert sheet_size(page) == size
    assert to_pdf(page, 0, 0) == corner
    assert to_sheet(page, *to_pdf(page, 300, 700)) == (300, 700)


def test_crop_box_is_limited_to_the_media_box():
    assert sheet_size(sheet(0, crop=(-90, -54, 1692, 2520))) == (1692, 2520)
