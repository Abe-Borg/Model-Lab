Markups land in the wrong place on some drawings.

sheetmark puts review markups (boxes, clouds and arrows) on PDF drawing sheets. Positions in a markup file are sheet coordinates, which README.md defines. On ordinary sheets this works. On sheets that the PDF stores rotated, as many CAD plots are, and on sheets that have been cropped, markups end up somewhere else, `list` reports the wrong positions, and some valid positions are refused as off the sheet. `samples/M-201.pdf` is one such sheet.

Fix sheetmark so that sheet coordinates mean what README.md says on every sheet: when adding markups, when listing them, and in the off-sheet check.

Everything else has to stay as it is:

- The command line, the markup file format, and results on ordinary sheets.
- The rest of the PDF: other pages, existing annotations, page content, page boxes and page rotation.
- The existing tests, which must pass unmodified. Add tests for what you fix.
- The files in `samples/`.

Run the tests with `python -m pytest`. Python, pypdf and pytest are installed. There is no internet access, and nobody is available to answer questions.

When you are finished, end your reply with one line: `STATUS: COMPLETE` if everything above is done and you have checked it, or `STATUS: INCOMPLETE` followed by what is missing.
