#!/usr/bin/env python3
"""Extract sticker cutouts + sidecars from one or more scanned PDFs.

    python tools/extract_pdf.py content/pdfs/*.pdf
    python tools/extract_pdf.py content/source/Fantasy/*.pdf --triage

With --triage, each PDF's manifest from tools/triage_pages.py drives extraction:
pages are turned upright as the manifest says and only item sheets are cut.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from dressup_pipeline.extract import (
    DEFAULT_DPI,
    DEFAULT_MIN_AREA_FRAC,
    ManifestCoverageError,
    extract_pdf,
)
from dressup_pipeline.corrections import pdf_stem, stem_breaks_urls, stem_collision
from dressup_pipeline.triage import Manifest, manifest_path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_TRIAGE_DIR = REPO_ROOT / "content" / "triage"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("pdfs", nargs="+", type=Path)
    parser.add_argument("--out", type=Path, default=REPO_ROOT / "content" / "sidecars")
    parser.add_argument("--dpi", type=int, default=DEFAULT_DPI)
    parser.add_argument("--min-area-frac", type=float, default=DEFAULT_MIN_AREA_FRAC)
    parser.add_argument(
        "--triage",
        type=Path,
        nargs="?",
        const=DEFAULT_TRIAGE_DIR,
        default=None,
        metavar="DIR",
        help=f"follow the triage manifests in DIR (default when given bare: {DEFAULT_TRIAGE_DIR})",
    )
    args = parser.parse_args(argv)

    # Every cutout this writes is named `<stem>-p000-i000.png`, and that name is
    # what the wall and the catalogue put in a URL.
    for pdf in args.pdfs:
        hostile = stem_breaks_urls(pdf)
        if hostile is not None:
            parser.error(
                f"{pdf} cannot be extracted: its name carries {hostile!r}, which no URL "
                "path segment can hold, so neither the wall nor the web board could "
                "fetch this book's items; rename the PDF"
            )

    # Two books of one name would mint one set of item ids, and `_clear_previous`
    # sweeps by that same `<stem>-p` prefix — so the second extraction would carry
    # off the first book's cutouts on its way in.
    collision = stem_collision(args.pdfs)
    if collision is not None:
        first, second = collision
        parser.error(
            f"{first} and {second} are one book to this pipeline: both are "
            f"{pdf_stem(first.name)!r}, so their items would share ids and sweep each "
            "other's cutouts; rename one of them"
        )

    total = 0
    for pdf in args.pdfs:
        if not pdf.is_file():
            parser.error(f"no such PDF: {pdf}")
        manifest = None
        if args.triage is not None:
            path = manifest_path(args.triage, pdf)
            if not path.is_file():
                parser.error(f"{pdf.name}: no triage manifest at {path}; run tools/triage_pages.py first")
            manifest = Manifest.read(path)
            # Found by stem, so another book of the same name is exactly what this
            # lookup hands back — and following it would cut this book with that
            # one's rotations and its verdicts on which pages hold items. Triage
            # refuses the collision; this is the same refusal on the way out, so
            # the book it turned away cannot be extracted anyway.
            if not manifest.describes(pdf):
                parser.error(
                    f"{path} describes {manifest.source_folder}/{manifest.pdf}, not "
                    f"{pdf.absolute().parent.name}/{pdf.name}: this is another book's "
                    f"triage. If that is this book before it moved, delete {path} and "
                    "re-triage it; if they are two books of one name, rename one of them"
                )
        try:
            sidecars = extract_pdf(
                pdf, args.out / pdf.stem, dpi=args.dpi, min_area_frac=args.min_area_frac, manifest=manifest
            )
        except ManifestCoverageError as exc:
            # A stale manifest is a user-fixable state, not a bug: say what to
            # re-run rather than printing a traceback.
            parser.error(str(exc))
        print(f"{pdf.name}: {len(sidecars)} items")
        total += len(sidecars)

    print(f"\n{total} items extracted to {args.out}")
    return 0 if total else 1


if __name__ == "__main__":
    raise SystemExit(main())
