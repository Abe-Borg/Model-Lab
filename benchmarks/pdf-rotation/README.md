# pdf-rotation

The task: `sheetmark`, a small command line program, puts review markups on PDF drawing sheets. On sheets that
the PDF stores rotated or cropped, they land in the wrong place. The agent has to make positions mean what the
project's README says they mean, without changing anything else.

It is a typical small fix, and it is easy to get partly right. The project is invented and holds no real
drawings.

## Why it can tell good work from bad

- The project includes only one affected sheet, turned by 90 degrees. A fix that is only tried on that sheet
  misses the other cases.
- A PDF viewer applies the page's rotation and shows only the part inside the crop box. So the right answer
  depends on both, on where the page's origin is, and on settings that a page can inherit from the document.
- The same positions are used in three places: adding markups, listing them, and refusing those off the sheet.
- There are tempting shortcuts that break something else, such as rewriting the page so that it is no longer
  rotated, or removing the check that gets in the way.

## The checks

There are 11 checks of the requested outcome and 5 for regressions, listed with their points in
[benchmark.toml](benchmark.toml). They run `sheetmark` on drawings that the agent has not seen and compare the
positions in the resulting PDF with the known ones, to within half a point (1/144 inch).

One check is not required for a pass. A crop box that reaches beyond the page is limited to the page by viewers,
but neither the task nor the project's README mentions that. The check shows who thought of it.

## How the expected positions are known to be right

[authoring/make_drawings.py](authoring/make_drawings.py) starts from the positions and draws the targets so that
a viewer must show them there. The tests of this repository then render every drawing with PDFium, the engine
that Chrome uses, and look for the coloured targets in the picture. PDFium shares no code with `sheetmark`, the
checks or pypdf.

## The known solutions

[controls/controls.toml](controls/controls.toml) lists the unchanged project, a correct fix and 14 faulty ones,
with the checks that each must fail. `python -m modellab check` runs them all.

## Changing the benchmark

Raise `version` in `benchmark.toml`, then run these from the repository's folder:

```
python benchmarks/pdf-rotation/authoring/make_drawings.py
python -m modellab freeze benchmarks/pdf-rotation
python -m modellab check experiments/low-vs-medium.toml
```

The first is only needed if the drawings change.
