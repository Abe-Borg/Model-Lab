"""Command line."""

import argparse
import json
import os
import sys

from pypdf.errors import PyPdfError

from .document import add_markups, list_markups
from .markups import MarkupError, load


def main(argv=None):
    parser = argparse.ArgumentParser(prog="sheetmark", description="Review markups on PDF sheets")
    commands = parser.add_subparsers(dest="command", required=True)

    add = commands.add_parser("add", help="write a copy of a PDF with markups added")
    add.add_argument("pdf")
    add.add_argument("markups", help="markup file (JSON)")
    add.add_argument("-o", "--output", required=True, help="PDF to write")

    show = commands.add_parser("list", help="print the markups in a PDF as JSON")
    show.add_argument("pdf")

    args = parser.parse_args(argv)
    try:
        if args.command == "add":
            if os.path.exists(args.output) and os.path.samefile(args.pdf, args.output):
                raise MarkupError("the output must not be the input file")
            add_markups(args.pdf, load(args.markups), args.output)
        else:
            print(json.dumps(list_markups(args.pdf), indent=2))
    except (MarkupError, PyPdfError, OSError) as error:
        print(f"sheetmark: error: {error}", file=sys.stderr)
        return 2
    return 0
