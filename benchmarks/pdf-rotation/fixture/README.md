# sheetmark

Puts review markups on PDF drawing sheets, and reads them back.

```
python -m sheetmark add M-101.pdf markups.json -o M-101-reviewed.pdf
python -m sheetmark list M-101-reviewed.pdf
```

`add` writes a new PDF and never changes the input file. `list` prints the markups of a PDF as JSON,
in the same form as a markup file.

## Markup files

A markup file is a JSON list:

```json
[
  {"page": 1, "type": "box", "at": [400, 300, 520, 360], "text": "Confirm size", "author": "RV"},
  {"page": 1, "type": "cloud", "points": [[700, 500], [900, 500], [860, 640]], "text": "Revised"},
  {"page": 2, "type": "arrow", "from": [300, 300], "to": [420, 380], "text": "Reroute here"}
]
```

| Type    | Position                                   | Written to the PDF as                          |
|---------|--------------------------------------------|------------------------------------------------|
| `box`   | `at`: left, top, right, bottom             | `/Square` annotation; `/Rect` is the box       |
| `cloud` | `points`: three or more corners, in order  | `/Polygon` annotation; corners in `/Vertices`  |
| `arrow` | `from` and `to`; the arrowhead is at `to`  | `/Line` annotation; both ends in `/L`          |

`page` counts from 1. `text`, `author` and `color` (`"#rrggbb"`, red by default) are optional.

`list` reports every `/Square`, `/Polygon` and `/Line` annotation in the file, whichever program made
it. It skips other kinds.

## Sheet coordinates

All positions are sheet coordinates: points (1/72 inch) from the top-left corner of the sheet as a PDF
viewer shows it, x to the right and y down. A 36 x 24 inch sheet is 2592 wide and 1728 high.

A markup with a position off the sheet is an error.

## Errors

A bad markup file, a page that does not exist or a position off the sheet stops the command with exit
code 2 and a message on standard error. No output file is written.

## Tests

```
python -m pytest
```
