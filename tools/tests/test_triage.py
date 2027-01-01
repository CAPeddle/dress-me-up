"""Page triage: per-PDF manifests, hand overrides, contact sheets, and the CLI.

The classifier thresholds are pinned by test_orientation.py and test_pagetype.py;
these tests pin the stage around them — that a manifest has one row per page,
that a confirmation survives a re-run, and that a bad override refuses to write.
"""

import json
from pathlib import Path

import pytest
from PIL import Image

from dressup_pipeline.pagetype import PAGE_TYPES
from dressup_pipeline.triage import (
    Manifest,
    OverrideError,
    PageVerdict,
    TRIAGE_DPI,
    contact_sheet,
    load_overrides,
    manifest_path,
    overrides_path,
    rotate_page,
    triage_pdf,
)
from synthetic import make_border_doll_page

BLANK_PAGE_SIZE = (660, 700)  # the border-doll page's, so the book reads as one scan

TOOLS = Path(__file__).resolve().parents[1]


def _smoke_pdf(tmp_path, pages=2):
    import make_smoke_pdf

    pdf = tmp_path / "smoke.pdf"
    images = [make_smoke_pdf.build_page() for _ in range(pages)]
    images[0].save(pdf, save_all=True, append_images=images[1:])
    return pdf


def _manifest(pages):
    return Manifest(pdf="book.pdf", source_folder="Fantasy", triage_dpi=TRIAGE_DPI, pages=pages)


def _verdict(page, verdict="item_sheet", rotation=0, confirmed=None):
    return PageVerdict(
        page=page, rotation=rotation, verdict=verdict, confidence=0.8, reason="test", confirmed=confirmed
    )


# -- triage_pdf -------------------------------------------------------------


def test_smoke_pdf_yields_one_row_per_page_with_empty_confirmations(tmp_path):
    pdf = _smoke_pdf(tmp_path, pages=2)

    manifest = triage_pdf(pdf)

    assert manifest.pdf == "smoke.pdf"
    assert manifest.source_folder == tmp_path.name
    assert manifest.triage_dpi == TRIAGE_DPI
    assert [p.page for p in manifest.pages] == [0, 1]
    assert all(p.confirmed is None for p in manifest.pages)
    assert all(p.verdict in PAGE_TYPES for p in manifest.pages)
    assert all(p.rotation == 0 for p in manifest.pages)  # a scatter of items is left alone


def test_single_page_pdf_is_a_one_row_manifest(tmp_path):
    pdf = _smoke_pdf(tmp_path, pages=1)

    manifest = triage_pdf(pdf)

    assert len(manifest.pages) == 1
    assert manifest.rotation(0) == 0
    assert manifest.effective_verdict(0) == manifest.pages[0].verdict


def test_sideways_doll_page_gets_a_rotation_and_is_classified_upright(tmp_path):
    pdf = tmp_path / "doll.pdf"
    rotate_page(make_border_doll_page(), 270).save(pdf)  # laid on its side; 90 cw brings it back

    manifest = triage_pdf(pdf)

    assert manifest.rotation(0) == 90
    # Classified after rotation: the doll is a base body, not an item sheet.
    assert manifest.effective_verdict(0) == "base_body"
    assert not manifest.is_item_sheet(0)


def test_triage_dpi_is_in_the_validated_band():
    assert 100 <= TRIAGE_DPI <= 300


# -- Manifest ---------------------------------------------------------------


def test_manifest_roundtrips_through_json(tmp_path):
    manifest = _manifest([_verdict(0, rotation=90), _verdict(1, "illustration", confirmed="item_sheet")])
    path = tmp_path / "book.json"

    manifest.write(path)

    data = json.loads(path.read_text())
    assert data["pdf"] == "book.pdf"
    assert data["source_folder"] == "Fantasy"
    assert data["triage_dpi"] == TRIAGE_DPI
    assert data["pages"][0] == {
        "page": 0,
        "rotation": 90,
        "verdict": "item_sheet",
        "confidence": 0.8,
        "reason": "test",
        "confirmed": None,
    }
    assert data["pages"][1]["confirmed"] == "item_sheet"
    assert Manifest.read(path) == manifest


def test_effective_verdict_prefers_confirmation():
    manifest = _manifest([_verdict(0, "illustration", confirmed="item_sheet"), _verdict(1, "item_sheet")])

    assert manifest.effective_verdict(0) == "item_sheet"
    assert manifest.effective_verdict(1) == "item_sheet"
    assert manifest.is_item_sheet(0)
    assert manifest.is_item_sheet(1)


def test_confirmation_overrides_an_accepted_item_sheet_too():
    manifest = _manifest([_verdict(0, "item_sheet", confirmed="illustration")])

    assert not manifest.is_item_sheet(0)


def test_unconfirmed_non_item_sheet_is_not_extractable():
    manifest = _manifest([_verdict(0, "base_body")])

    assert not manifest.is_item_sheet(0)


def test_manifest_refuses_a_page_it_does_not_know():
    manifest = _manifest([_verdict(0)])

    with pytest.raises(KeyError, match="7"):
        manifest.rotation(7)


# -- overrides --------------------------------------------------------------


def test_apply_overrides_sets_confirmed_and_leaves_the_verdict_alone():
    manifest = _manifest([_verdict(0, "illustration"), _verdict(1, "item_sheet")])

    manifest.apply_overrides({0: "item_sheet"})

    assert manifest.pages[0].confirmed == "item_sheet"
    assert manifest.pages[0].verdict == "illustration"
    assert manifest.pages[1].confirmed is None


def test_override_for_a_missing_page_fails_loudly_before_anything_changes():
    manifest = _manifest([_verdict(0), _verdict(1)])

    with pytest.raises(OverrideError, match="page 5"):
        manifest.apply_overrides({0: "item_sheet", 5: "base_body"})

    assert all(p.confirmed is None for p in manifest.pages)


def test_override_with_an_unknown_verdict_fails_loudly():
    manifest = _manifest([_verdict(0)])

    with pytest.raises(OverrideError, match="jetpack"):
        manifest.apply_overrides({0: "jetpack"})


def test_load_overrides_reads_string_page_keys_as_ints(tmp_path):
    path = tmp_path / "book.overrides.json"
    path.write_text(json.dumps({"pages": {"3": "item_sheet", "5": "base_body"}}))

    assert load_overrides(path) == {3: "item_sheet", 5: "base_body"}


def test_empty_overrides_file_confirms_nothing(tmp_path):
    path = tmp_path / "book.overrides.json"
    path.write_text(json.dumps({"pages": {}}))

    assert load_overrides(path) == {}


def test_paths_are_named_after_the_pdf_stem(tmp_path):
    pdf = Path("content/source/Fantasy/20260515170658.pdf")

    assert manifest_path(tmp_path, pdf) == tmp_path / "20260515170658.json"
    assert overrides_path(tmp_path, pdf) == tmp_path / "20260515170658.overrides.json"


# -- rotate_page / contact_sheet -------------------------------------------


def test_rotate_page_zero_is_the_identity():
    page = Image.new("RGB", (30, 50), "white")

    assert rotate_page(page, 0) is page


def test_rotate_page_matches_the_orientation_module_contract():
    page = Image.new("RGB", (30, 50), "white")
    page.putpixel((0, 0), (0, 0, 0))  # top-left corner

    turned = rotate_page(page, 90)

    assert turned.size == (50, 30)
    assert turned.getpixel((49, 0)) == (0, 0, 0)  # clockwise: top-left lands top-right


def test_contact_sheet_lays_out_one_thumbnail_per_page():
    pages = [(i, Image.new("RGB", (60, 90), (200, 40 * i, 40))) for i in range(5)]

    sheet = contact_sheet(pages, columns=3, thumb=(60, 90))

    assert sheet.width == 3 * 60
    assert sheet.height >= 2 * 90


# -- CLI --------------------------------------------------------------------


def _run_cli(argv):
    import triage_pages

    return triage_pages.main(argv)


def test_cli_writes_a_manifest_and_a_contact_sheet_per_verdict(tmp_path, capsys):
    pdf = _smoke_pdf(tmp_path, pages=2)
    out = tmp_path / "triage"

    assert _run_cli([str(pdf), "--out", str(out)]) == 0

    manifest = Manifest.read(out / "smoke.json")
    assert len(manifest.pages) == 2
    verdicts = {p.verdict for p in manifest.pages}
    for verdict in PAGE_TYPES:
        assert (out / f"smoke.{verdict}.png").exists() == (verdict in verdicts)
    assert "smoke.pdf" in capsys.readouterr().out


def test_cli_merges_overrides_on_every_run(tmp_path):
    pdf = _smoke_pdf(tmp_path, pages=2)
    out = tmp_path / "triage"
    out.mkdir()
    (out / "smoke.overrides.json").write_text(json.dumps({"pages": {"1": "illustration"}}))

    _run_cli([str(pdf), "--out", str(out)])
    _run_cli([str(pdf), "--out", str(out)])  # a re-run must not lose the confirmation

    manifest = Manifest.read(out / "smoke.json")
    assert manifest.pages[0].confirmed is None
    assert manifest.pages[1].confirmed == "illustration"


def test_cli_fails_on_an_override_for_a_missing_page_and_writes_nothing(tmp_path, capsys):
    pdf = _smoke_pdf(tmp_path, pages=2)
    out = tmp_path / "triage"
    out.mkdir()
    (out / "smoke.overrides.json").write_text(json.dumps({"pages": {"9": "item_sheet"}}))

    assert _run_cli([str(pdf), "--out", str(out)]) != 0

    assert not (out / "smoke.json").exists()
    assert "page 9" in capsys.readouterr().err


def _doll_pdf(path, blank_page=True):
    """A PDF spanning two verdict classes: a doll page, then a blank one.

    Both verdicts come from hard thresholds rather than the ambiguous band, so
    dropping the blank page is a reliable way to empty a class between runs.
    """
    pages = [make_border_doll_page()]
    if blank_page:
        pages.append(Image.new("RGB", BLANK_PAGE_SIZE, "white"))
    pages[0].save(path, save_all=True, append_images=pages[1:])
    return path


def test_cli_rerun_drops_the_sheet_of_a_verdict_class_that_emptied(tmp_path):
    pdf = _doll_pdf(tmp_path / "book.pdf")
    out = tmp_path / "triage"
    out.mkdir()
    overrides = out / "book.overrides.json"
    overrides.write_text(json.dumps({"pages": {"0": "base_body"}}))
    stranger = out / "other.blank.png"
    stranger.write_bytes(b"another PDF's sheet")

    assert _run_cli([str(pdf), "--out", str(out)]) == 0
    assert (out / "book.blank.png").exists()

    _doll_pdf(pdf, blank_page=False)  # the scan was replaced; nothing is blank now
    assert _run_cli([str(pdf), "--out", str(out)]) == 0

    assert not (out / "book.blank.png").exists()
    assert (out / "book.base_body.png").exists()
    # The removal is scoped to sheets: the manifest, the hand-authored
    # overrides and another PDF's sheet all come through untouched.
    assert Manifest.read(out / "book.json").pages[0].confirmed == "base_body"
    assert json.loads(overrides.read_text()) == {"pages": {"0": "base_body"}}
    assert stranger.read_bytes() == b"another PDF's sheet"


def test_cli_keeps_the_old_sheets_when_an_override_fails(tmp_path, capsys):
    pdf = _doll_pdf(tmp_path / "book.pdf", blank_page=False)
    out = tmp_path / "triage"
    out.mkdir()
    (out / "book.overrides.json").write_text(json.dumps({"pages": {"9": "item_sheet"}}))
    stale = out / "book.base_body.png"
    stale.write_bytes(b"last run's sheet")

    assert _run_cli([str(pdf), "--out", str(out)]) != 0

    # A failed run writes nothing, so it removes nothing: a typo in an
    # overrides file must not cost the sheets the last good run left behind.
    assert stale.read_bytes() == b"last run's sheet"
    assert "page 9" in capsys.readouterr().err


# -- one name, two books ----------------------------------------------------
# The stem is the pipeline's whole name for a book: this manifest, the item ids
# the extractor mints, and the corrections file a person's labels land in. Two
# PDFs carrying one stem therefore share all three, and the second one silently
# takes the first one's place. The scanner names files by timestamp, so the
# collision is a matter of two books scanned on one day, not of a careless name.


def test_two_pdfs_of_one_name_in_one_run_are_refused(tmp_path, capsys):
    fantasy = tmp_path / "Fantasy"
    knight = tmp_path / "Knight"
    fantasy.mkdir()
    knight.mkdir()
    for folder in (fantasy, knight):
        make_border_doll_page().save(folder / "scan.pdf")

    with pytest.raises(SystemExit):
        _run_cli([str(fantasy / "scan.pdf"), str(knight / "scan.pdf"), "--out", str(tmp_path / "triage")])

    error = capsys.readouterr().err
    assert "scan" in error
    assert str(fantasy / "scan.pdf") in error and str(knight / "scan.pdf") in error


def test_a_book_of_the_same_name_from_another_folder_is_refused_on_a_later_run(tmp_path, capsys):
    """The collision across runs, which is how it would really happen.

    One book is triaged today and the next one tomorrow, so nothing compares the
    two PDFs — only the manifest the first run left behind, which records the
    folder it came from.
    """
    fantasy = tmp_path / "Fantasy"
    knight = tmp_path / "Knight"
    fantasy.mkdir()
    knight.mkdir()
    for folder in (fantasy, knight):
        make_border_doll_page().save(folder / "scan.pdf")
    out = tmp_path / "triage"

    assert _run_cli([str(fantasy / "scan.pdf"), "--out", str(out)]) == 0

    with pytest.raises(SystemExit):
        _run_cli([str(knight / "scan.pdf"), "--out", str(out)])

    error = capsys.readouterr().err
    assert "Fantasy" in error and "Knight" in error
    # The first book's triage is untouched: it is the one that was there first.
    assert Manifest.read(manifest_path(out, fantasy / "scan.pdf")).source_folder == "Fantasy"


def test_triaging_the_same_book_again_is_not_a_collision(tmp_path):
    """A re-run is the ordinary way to pick up a new override, and must still work."""
    fantasy = tmp_path / "Fantasy"
    fantasy.mkdir()
    make_border_doll_page().save(fantasy / "scan.pdf")
    out = tmp_path / "triage"

    assert _run_cli([str(fantasy / "scan.pdf"), "--out", str(out)]) == 0
    assert _run_cli([str(fantasy / "scan.pdf"), "--out", str(out)]) == 0

    assert Manifest.read(manifest_path(out, fantasy / "scan.pdf")).source_folder == "Fantasy"


# -- a name no URL can carry -------------------------------------------------


def test_a_pdf_whose_stem_breaks_a_url_is_refused(tmp_path, capsys):
    """The stem becomes a URL path segment downstream, in two different tools.

    `#` starts a fragment and `?` a query, so the browser sends only what precedes
    one and those items cannot be labelled at all; `%` begins an escape, and the
    server unquotes what it receives, so a literal one arrives as something else.
    Refused here, where the book enters the pipeline, rather than at the far end
    where the only symptom is a thumbnail that will not load.
    """
    fantasy = tmp_path / "Fantasy"
    fantasy.mkdir()
    make_border_doll_page().save(fantasy / "scan #1.pdf")

    with pytest.raises(SystemExit):
        _run_cli([str(fantasy / "scan #1.pdf"), "--out", str(tmp_path / "triage")])

    error = capsys.readouterr().err
    assert "scan #1.pdf" in error and "#" in error


@pytest.mark.parametrize("folder, name, describes", [
    ("Fantasy", "book.pdf", True),
    ("Knight", "book.pdf", False),      # the same book, moved to another shelf
    ("Fantasy", "book.PDF", False),     # one stem, two filenames
])
def test_a_manifest_describes_only_the_book_triage_recorded(tmp_path, folder, name, describes):
    """The one place the stages agree on what "this manifest is this book's" means.

    Every stage that reads a manifest finds it by stem, so each of them can be
    handed another book's triage; they ask this. It is the inverse of what
    `triage_pdf` records, which is why it belongs on the manifest rather than
    being spelled out again in each stage.
    """
    pdf = tmp_path / folder / name
    pdf.parent.mkdir(parents=True)

    assert _manifest([_verdict(0)]).describes(pdf) is describes


def test_a_bare_filename_still_records_the_folder_the_book_is_in(tmp_path, monkeypatch):
    """Triage from inside the set folder, the way a person at a terminal would.

    `source_folder` is the name every later stage compares against, and the body
    build always resolves its PDF to a folder-qualified path, so a manifest that
    recorded nothing here would refuse the catalogue build for a book that never
    moved — and the refusal would name a path reading `/book.pdf`.
    """
    fantasy = tmp_path / "Fantasy"
    fantasy.mkdir()
    pdf = _smoke_pdf(fantasy, pages=1)
    monkeypatch.chdir(fantasy)

    manifest = triage_pdf(Path(pdf.name))

    assert manifest.source_folder == "Fantasy"


def test_a_manifest_answers_for_its_book_however_the_path_is_spelled(tmp_path, monkeypatch):
    """The same book, named bare from inside its folder, is still the same book."""
    fantasy = tmp_path / "Fantasy"
    fantasy.mkdir()
    monkeypatch.chdir(fantasy)

    assert _manifest([_verdict(0)]).describes(Path("book.pdf")) is True


def test_a_book_that_moved_can_be_re_triaged_the_way_the_refusal_says(tmp_path, capsys):
    """Follow the printed remedy, not just the refusal.

    A refusal whose only way out fails is barely a refusal: re-triaging alone
    hits this same check, and the other thing it used to suggest — renaming the
    PDF — changes the stem every correction for the book is filed under, so it
    would orphan the labelling instead of repairing the triage.
    """
    fantasy, knight = tmp_path / "Fantasy", tmp_path / "Knight"
    fantasy.mkdir()
    knight.mkdir()
    make_border_doll_page().save(fantasy / "scan.pdf")
    out = tmp_path / "triage"
    assert _run_cli([str(fantasy / "scan.pdf"), "--out", str(out)]) == 0
    (fantasy / "scan.pdf").rename(knight / "scan.pdf")

    with pytest.raises(SystemExit):
        _run_cli([str(knight / "scan.pdf"), "--out", str(out)])
    stale = manifest_path(out, knight / "scan.pdf")
    refusal = capsys.readouterr().err
    assert str(stale) in refusal and "delete" in refusal

    stale.unlink()

    assert _run_cli([str(knight / "scan.pdf"), "--out", str(out)]) == 0
    assert Manifest.read(stale).source_folder == "Knight"
