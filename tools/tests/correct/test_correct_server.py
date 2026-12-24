"""`tools/correct_server.py`: read the corpus, write nothing but corrections.

The write endpoint is where this server deliberately leaves `web/serve.py`'s
posture behind, so it is pinned hardest: a filing has to survive to disk, a second
batch must not erase the first (nor a concurrent one), and a batch with one bad
record must not land half of itself. Everything else here is that read-only
posture copied across — one explicit loopback address, one policy on every
response, and no filesystem path ever built out of something a client sent.
"""

from __future__ import annotations

import http.client
import io
import json
import os
import socket
import threading
import time

import pytest
from PIL import Image

from dressup_pipeline.corrections import REJECTION_KINDS, read_corrections
from dressup_pipeline.models import CATEGORIES

from tests.correct.conftest import make_cutout, snapshot


def write_client(corpus):
    """The page U5 will fill: `tools/correct/index.html` plus its js and css."""
    (corpus.client / "js").mkdir(parents=True, exist_ok=True)
    (corpus.client / "css").mkdir(parents=True, exist_ok=True)
    (corpus.client / "index.html").write_text("<!doctype html><title>wall</title>\n", encoding="utf-8")
    (corpus.client / "js" / "wall.js").write_text("export const wall = 1;\n", encoding="utf-8")
    (corpus.client / "css" / "wall.css").write_text(".tile { }\n", encoding="utf-8")


def manifest_item(manifest, item_id):
    return next(record for record in manifest["items"] if record["item_id"] == item_id)


# ------------------------------------------------------------ the write endpoint

def test_a_filing_lands_in_the_correction_file(running, corpus):
    status, _, payload = running.post_json(
        "/api/corrections",
        {"filings": [{"item_id": "scan-a-p000-i000", "category": "shoes"}]},
    )

    assert status == 200, payload
    assert payload["failed"] == []
    assert [entry["source_pdf"] for entry in payload["written"]] == ["scan-a"]

    on_disk = read_corrections(corpus.corrections_file("scan-a"))
    assert len(on_disk) == 1
    correction = next(iter(on_disk.values()))
    assert correction.category == "shoes"
    assert correction.source_pdf == "scan-a"
    # The geometry is the server's own, taken off the sidecar: the client sent none.
    sidecar = corpus.items["scan-a-p000-i000"]
    assert correction.bbox.as_tuple() == sidecar.bbox.as_tuple()
    assert (correction.page, correction.page_width, correction.page_height, correction.dpi) == (
        sidecar.page, sidecar.page_width, sidecar.page_height, sidecar.dpi
    )


# A scanner app's own naming: a timestamp, whose time carries dots. `Path.stem`
# truncates it to `2026-09-28 14.08`, and a corrections file whose own name
# disagrees with the records inside it is refused record by record on the way back
# in, so a sitting's labelling was gone from the moment it was written (cb00d53).
# Every other fixture stem here is dot-free, and `CorpusItem.stem` derives the
# stem itself, so this is the call site the bug shipped behind rather than the
# function the unit tests pin.
DOTTED_STEM = "2026-09-28 14.08.32"


def test_a_dotted_pdf_stem_files_under_its_whole_name(corpus, server_factory):
    corpus.add("dotted-p000-i000", stem=DOTTED_STEM, bbox=(300, 500, 140, 180), category="hat")
    running = server_factory(corpus)

    status, _, payload = running.post_json(
        "/api/corrections",
        {"filings": [{"item_id": "dotted-p000-i000", "category": "shoes"}]},
    )

    assert status == 200, payload
    assert payload["failed"] == []
    assert [entry["source_pdf"] for entry in payload["written"]] == [DOTTED_STEM]

    assert not (corpus.corrections / "2026-09-28 14.08.corrections.json").exists()
    on_disk = read_corrections(corpus.corrections_file(DOTTED_STEM))
    assert [correction.category for correction in on_disk.values()] == ["shoes"]
    assert next(iter(on_disk.values())).source_pdf == DOTTED_STEM

    # And the server finds it again: the manifest re-derives the stem to locate the
    # file, so a filing written under a truncated name reads back as never filed.
    manifest = running.get_json("/api/corpus")
    assert manifest_item(manifest, "dotted-p000-i000")["filed"] == {
        "category": "shoes", "rejection": None,
    }


def test_a_write_touches_the_one_correction_file_and_nothing_else(running, corpus):
    before = snapshot(corpus.root)

    status, _, _ = running.post_json(
        "/api/corrections",
        {"filings": [{"item_id": "scan-a-p000-i001", "rejection": "bad_crop"}]},
    )
    assert status == 200

    after = snapshot(corpus.root)
    changed = {path for path in before.keys() | after.keys() if before.get(path) != after.get(path)}
    assert changed == {corpus.corrections_file("scan-a")}


def test_a_rejection_records_its_kind(running, corpus):
    running.post_json(
        "/api/corrections",
        {"filings": [{"item_id": "scan-a-p001-i000", "rejection": "not_an_item"}]},
    )
    correction = next(iter(read_corrections(corpus.corrections_file("scan-a")).values()))
    assert correction.rejected and correction.rejection == "not_an_item"
    assert correction.effective_category is None


def test_a_second_batch_keeps_the_first_batch(running, corpus):
    running.post_json(
        "/api/corrections", {"filings": [{"item_id": "scan-a-p000-i000", "category": "hat"}]}
    )
    status, _, payload = running.post_json(
        "/api/corrections", {"filings": [{"item_id": "scan-a-p000-i001", "category": "top"}]}
    )

    assert status == 200
    assert payload["written"] == [{"source_pdf": "scan-a", "filed": 1, "unfiled": 0, "total": 2}]

    filed = {
        correction.bbox.as_tuple(): correction.category
        for correction in read_corrections(corpus.corrections_file("scan-a")).values()
    }
    assert filed == {(120, 240, 160, 200): "hat", (400, 240, 180, 320): "top"}


def test_refiling_an_item_replaces_its_verdict_without_duplicating_it(running, corpus):
    running.post_json(
        "/api/corrections", {"filings": [{"item_id": "scan-a-p000-i000", "category": "hat"}]}
    )
    running.post_json(
        "/api/corrections", {"filings": [{"item_id": "scan-a-p000-i000", "category": "hair"}]}
    )

    # read_corrections refuses a file holding one item twice, so a duplicate would
    # fail here rather than quietly double-count the wall's progress.
    on_disk = read_corrections(corpus.corrections_file("scan-a"))
    assert [correction.category for correction in on_disk.values()] == ["hair"]


def test_a_selection_spanning_two_pdfs_is_written_per_pdf(running, corpus):
    status, _, payload = running.post_json(
        "/api/corrections",
        {
            "filings": [
                {"item_id": "scan-a-p000-i000", "category": "hat"},
                {"item_id": "scan-b-p000-i000", "category": "wings"},
                {"item_id": "scan-a-p000-i001", "category": "top"},
            ]
        },
    )

    assert status == 200
    assert payload["written"] == [
        {"source_pdf": "scan-a", "filed": 2, "unfiled": 0, "total": 2},
        {"source_pdf": "scan-b", "filed": 1, "unfiled": 0, "total": 1},
    ]
    assert len(read_corrections(corpus.corrections_file("scan-a"))) == 2
    assert len(read_corrections(corpus.corrections_file("scan-b"))) == 1


def test_a_failing_pdf_names_itself_and_the_others_are_still_written(running, corpus):
    # A corrections file that cannot be read is the realistic failure: a hand edit
    # that broke the JSON. The other book's filings must not be held hostage by it.
    corpus.corrections_file("scan-b").write_text("{ not json", encoding="utf-8")

    status, _, payload = running.post_json(
        "/api/corrections",
        {
            "filings": [
                {"item_id": "scan-a-p000-i000", "category": "hat"},
                {"item_id": "scan-b-p000-i000", "category": "wings"},
            ]
        },
    )

    assert status == 500
    assert [entry["source_pdf"] for entry in payload["written"]] == ["scan-a"]
    assert [entry["source_pdf"] for entry in payload["failed"]] == ["scan-b"]
    assert len(read_corrections(corpus.corrections_file("scan-a"))) == 1


def test_two_batches_for_one_pdf_at_once_keep_both(running, corpus, correct, monkeypatch):
    """Two filings in flight for one book must not erase one another.

    Each request is its own thread, so an unsynchronised read-merge-write would let
    both load the same file and the later write would drop the earlier batch. The
    write is slowed here so the interleaving is certain rather than lucky.
    """
    real_write = correct.write_corrections
    calls = []

    def slow_write(path, corrections):
        calls.append(path)
        time.sleep(0.2)
        real_write(path, corrections)

    monkeypatch.setattr(correct, "write_corrections", slow_write)

    def post(item_id, category):
        running.post_json(
            "/api/corrections", {"filings": [{"item_id": item_id, "category": category}]}
        )

    threads = [
        threading.Thread(target=post, args=("scan-a-p000-i000", "hat")),
        threading.Thread(target=post, args=("scan-a-p000-i001", "top")),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert len(calls) == 2
    filed = {
        correction.bbox.as_tuple(): correction.category
        for correction in read_corrections(corpus.corrections_file("scan-a")).values()
    }
    assert filed == {(120, 240, 160, 200): "hat", (400, 240, 180, 320): "top"}


def test_the_written_file_carries_no_path_and_no_address(running, corpus):
    running.post_json(
        "/api/corrections", {"filings": [{"item_id": "scan-a-p000-i000", "category": "hat"}]}
    )
    text = corpus.corrections_file("scan-a").read_text(encoding="utf-8")
    assert str(corpus.root) not in text
    assert running.host not in text
    assert "http" not in text and ".png" not in text


# ------------------------------------------------------------ refusing a write

@pytest.mark.parametrize("filings, reason", [
    ([{"item_id": "scan-a-p000-i000", "category": "trousers"}], "category"),
    ([{"item_id": "scan-a-p000-i000", "rejection": "ugly"}], "rejection"),
    ([{"item_id": "scan-a-p000-i000", "category": "hat", "rejection": "bad_crop"}], "both"),
    ([{"item_id": "scan-a-p000-i000"}], "neither"),
    ([{"item_id": "nobody-p000-i000", "category": "hat"}], "unknown item"),
    ([{"category": "hat"}], "no item"),
    (["scan-a-p000-i000"], "not an object"),
    ([], "empty"),
])
def test_a_bad_filing_refuses_the_whole_batch(running, corpus, filings, reason):
    # One keystroke files a whole selection, so half of it landing would leave the
    # person no way to tell which half.
    batch = [{"item_id": "scan-a-p000-i001", "category": "top"}, *filings] if filings else filings

    status, headers, payload = running.post_json("/api/corrections", {"filings": batch})

    assert status == 400, reason
    assert "error" in payload
    assert headers["Content-Type"].startswith("application/json")
    assert not corpus.corrections_file("scan-a").exists()


def test_an_invalid_category_leaves_an_existing_file_untouched(running, corpus):
    running.post_json(
        "/api/corrections", {"filings": [{"item_id": "scan-a-p000-i000", "category": "hat"}]}
    )
    before = corpus.corrections_file("scan-a").read_bytes()

    status, _, _ = running.post_json(
        "/api/corrections", {"filings": [{"item_id": "scan-a-p000-i001", "category": "cloak"}]}
    )

    assert status == 400
    assert corpus.corrections_file("scan-a").read_bytes() == before


@pytest.mark.parametrize("body", [b"", b"not json", b"[]", b'{"filings": 3}', b'"filings"'])
def test_a_malformed_body_is_refused_in_json(running, corpus, body):
    status, headers, payload = running.request(
        "POST", "/api/corrections", body=body,
        headers={"Content-Type": "application/json", "Content-Length": str(len(body))},
    )
    assert status == 400
    assert headers["Content-Type"].startswith("application/json")
    assert "error" in json.loads(payload)
    assert not corpus.corrections_file("scan-a").exists()


def test_a_post_that_announces_no_length_is_refused(running):
    # Raw, because `http.client` always sends a Content-Length: a request without
    # one has a body the server cannot know the end of, so it reads none of it.
    sock = socket.create_connection((running.host, running.port), timeout=5)
    try:
        sock.sendall(
            b"POST /api/corrections HTTP/1.1\r\nHost: localhost\r\n"
            b"Content-Type: application/json\r\n\r\n"
        )
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = sock.recv(4096)
            if not chunk:
                break
            head += chunk
    finally:
        sock.close()
    assert b"411" in head.split(b"\r\n")[0]


def test_an_oversized_body_is_refused_before_it_is_read(running, correct):
    # The length is believed, not the body: the cap has to hold without the server
    # first reading a megabyte of it.
    oversized = correct.MAX_BODY + 1
    status, _, body = running.request(
        "POST", "/api/corrections", body=b"{}",
        headers={"Content-Length": str(oversized)},
    )
    assert status == 413
    assert str(correct.MAX_BODY) in json.loads(body)["error"]


def test_a_post_anywhere_else_is_refused(running, corpus):
    status, _, payload = running.post_json("/api/anything", {"filings": []})
    assert status == 404
    assert "error" in payload
    assert not list(corpus.corrections.iterdir())


@pytest.mark.parametrize("method", ["PUT", "DELETE", "PATCH", "OPTIONS"])
def test_unused_methods_are_refused(running, method):
    status, headers, _ = running.request(method, "/api/corrections")
    assert status == 405
    assert headers["Allow"] == "GET, HEAD, POST"


# ------------------------------------------------- refusing another page's request

FILING = {"filings": [{"item_id": "scan-a-p000-i000", "category": "hat"}]}


def post_raw(running, headers, payload=FILING, path="/api/corrections"):
    """A POST with headers spelled by hand, so a browser's can be imitated."""
    return running.request("POST", path, body=json.dumps(payload).encode("utf-8"), headers=headers)


def test_a_post_naming_another_host_is_refused(running, corpus):
    """DNS rebinding: a name the browser already trusts, pointed at this machine.

    The packet arrives on loopback either way, so the socket cannot tell that
    request from the wall's — the name the browser asked for is the only thing
    that can.
    """
    status, _, _ = post_raw(running, {"Host": "attacker.tld", "Content-Type": "application/json"})

    assert status == 400
    assert not corpus.corrections_file("scan-a").exists()


def test_a_read_naming_another_host_is_refused_too(running):
    # The guard is on every route, not on the write: a rebound read of the corpus
    # is how an attacker learns which item ids to file against.
    status, _, _ = running.request("GET", "/api/corpus", headers={"Host": "attacker.tld"})

    assert status == 400


def test_a_post_with_no_host_at_all_is_refused(running, corpus):
    """HTTP/1.1 requires a Host and every browser sends one, so its absence is
    not the wall; an unnamed request is one the rebinding guard cannot clear."""
    conn = http.client.HTTPConnection(running.host, running.port, timeout=5)
    try:
        body = json.dumps(FILING).encode("utf-8")
        conn.putrequest("POST", "/api/corrections", skip_host=True, skip_accept_encoding=True)
        conn.putheader("Content-Type", "application/json")
        conn.putheader("Content-Length", str(len(body)))
        conn.endheaders(body)
        status = conn.getresponse().status
    finally:
        conn.close()

    assert status == 400
    assert not corpus.corrections_file("scan-a").exists()


def test_a_post_from_another_page_s_origin_is_refused(running, corpus):
    # A page in another tab can reach this port; what it cannot do is claim to be
    # this one.
    status, _, _ = post_raw(running, {
        "Content-Type": "application/json",
        "Origin": "http://attacker.tld",
    })

    assert status == 400
    assert not corpus.corrections_file("scan-a").exists()


@pytest.mark.parametrize("content_type", ["text/plain", "application/x-www-form-urlencoded", None])
def test_a_post_that_is_not_json_is_refused(running, corpus, content_type):
    """The content type is what forces a cross-site write into a preflight.

    A form post carries one of the safelisted types and needs no permission to
    leave the other page; OPTIONS is answered 405, so a preflight never clears.
    """
    status, _, _ = post_raw(running, {} if content_type is None else {"Content-Type": content_type})

    assert status == 400
    assert not corpus.corrections_file("scan-a").exists()


@pytest.mark.parametrize("origin", [None, "own"])
def test_the_wall_s_own_filing_still_lands(running, corpus, origin):
    """Both of the client's write paths, as the browser spells them.

    `sendBeacon` posts a Blob typed `application/json` and `fetch` sets the
    header; a same-origin POST carries an Origin either way, so the guard has to
    let its own through.
    """
    headers = {"Host": f"{running.host}:{running.port}", "Content-Type": "application/json"}
    if origin == "own":
        headers["Origin"] = f"http://{running.host}:{running.port}"

    status, _, _ = post_raw(running, headers)

    assert status == 200
    assert len(read_corrections(corpus.corrections_file("scan-a"))) == 1


def test_localhost_is_the_same_machine_as_the_address_it_bound(running, corpus):
    # The person may open either spelling, and neither is a rebinding.
    status, _, _ = post_raw(running, {
        "Host": f"localhost:{running.port}",
        "Content-Type": "application/json",
        "Origin": f"http://localhost:{running.port}",
    })

    assert status == 200
    assert len(read_corrections(corpus.corrections_file("scan-a"))) == 1


# ------------------------------------------------------------ the manifest

def test_the_manifest_describes_the_whole_corpus(running, corpus):
    manifest = running.get_json("/api/corpus")

    assert manifest["count"] == 4
    assert len(manifest["items"]) == 4
    # Read at runtime, never copied: `companion` joined CATEGORIES after this tool
    # was planned and the wall has to offer it without a second edit.
    assert manifest["categories"] == list(CATEGORIES)
    assert "companion" in manifest["categories"]
    assert manifest["rejections"] == list(REJECTION_KINDS)

    record = manifest_item(manifest, "scan-a-p001-i000")
    assert record["source_pdf"] == "scan-a"
    assert record["page"] == 1
    assert record["bbox"] == {"x": 90, "y": 1100, "w": 110, "h": 170}
    assert (record["page_width"], record["page_height"], record["dpi"]) == (2480, 3507, 300)
    assert record["suggestion"] is None          # the classifier had no guess
    assert record["accepted"] is False           # and QA rejected it: still on the wall
    assert record["notes"] == ["small (110x170)"]
    assert record["thumb"].startswith("/thumb/scan-a-p001-i000?v=")
    assert record["source"] == "/item/scan-a-p001-i000"
    assert record["filed"] is None


def test_the_manifest_carries_no_image_data(running):
    body = running.request("GET", "/api/corpus")[2]
    assert b"data:image" not in body and b"base64" not in body
    # The whole corpus in one response (KTD8), so it has to stay small.
    assert len(body) < 4096


def test_the_manifest_orders_items_by_the_classifier_s_guess(running):
    manifest = running.get_json("/api/corpus")
    suggestions = [record["suggestion"] for record in manifest["items"]]
    # Alike guesses adjacent (R4), and the unguessed items last, where the work is
    # most obviously unstarted.
    assert suggestions == ["hat", "top", "wings", None]


def test_the_manifest_reports_what_has_already_been_filed(running, corpus):
    running.post_json(
        "/api/corrections",
        {
            "filings": [
                {"item_id": "scan-a-p000-i000", "category": "hair"},
                {"item_id": "scan-a-p001-i000", "rejection": "multi_item"},
            ]
        },
    )
    manifest = running.get_json("/api/corpus")

    assert manifest_item(manifest, "scan-a-p000-i000")["filed"] == {
        "category": "hair", "rejection": None
    }
    assert manifest_item(manifest, "scan-a-p001-i000")["filed"] == {
        "category": None, "rejection": "multi_item"
    }
    assert manifest_item(manifest, "scan-b-p000-i000")["filed"] is None


def test_a_broken_corrections_file_is_reported_rather_than_ignored(running, corpus):
    corpus.corrections_file("scan-a").write_text('{"corrections": [{"page": 0}]}', encoding="utf-8")
    status, headers, body = running.request("GET", "/api/corpus")
    assert status == 500
    assert headers["Content-Type"].startswith("application/json")
    assert "error" in json.loads(body)


# ------------------------------------------------------------ images

def test_a_thumbnail_is_derived_cached_and_reused(running, corpus, correct, monkeypatch):
    record = manifest_item(running.get_json("/api/corpus"), "scan-a-p000-i001")

    status, headers, body = running.request("GET", record["thumb"])
    assert status == 200
    assert headers["Content-Type"] == "image/png"
    # The URL carries a key derived from the cutout, so the answer cannot go stale.
    assert "immutable" in headers["Cache-Control"]

    with Image.open(io.BytesIO(body)) as thumb:
        assert max(thumb.size) <= correct.THUMB_EDGE
        assert thumb.mode == "RGBA"          # a cutout's transparent margin survives

    cached = sorted(path.name for path in corpus.thumbs.iterdir())
    assert len(cached) == 1 and cached[0].endswith(".png")   # nothing half-written left behind

    # Derived once: a second ask must come off the cache, not out of Pillow again.
    monkeypatch.setattr(correct, "render_thumb", lambda *a, **kw: pytest.fail("re-derived"))
    assert running.request("GET", record["thumb"])[2] == body


def test_a_thumbnails_long_cache_does_not_outlive_its_response(running):
    """One handler serves every request on a kept-alive connection, so the
    thumbnail's day-long cache must not be inherited by the manifest behind it."""
    thumb = manifest_item(running.get_json("/api/corpus"), "scan-a-p000-i000")["thumb"]
    conn = http.client.HTTPConnection(running.host, running.port, timeout=5)
    try:
        conn.request("GET", thumb, headers={"Connection": "keep-alive"})
        first = conn.getresponse()
        first.read()
        assert "immutable" in first.getheader("Cache-Control")

        conn.request("GET", "/api/corpus", headers={"Connection": "keep-alive"})
        second = conn.getresponse()
        second.read()
        assert second.getheader("Cache-Control") == "no-cache"
    finally:
        conn.close()


def test_a_small_item_is_not_enlarged_into_its_thumbnail(running, corpus):
    # KTD7's reason for serving the original on request: a fixed thumbnail size
    # would defeat judging a small item, and stretching one would lie about it.
    record = manifest_item(running.get_json("/api/corpus"), "scan-a-p001-i000")
    body = running.request("GET", record["thumb"])[2]
    with Image.open(io.BytesIO(body)) as thumb:
        assert thumb.size == (110, 170)


def test_a_changed_cutout_changes_its_thumbnail_key(running, corpus):
    first = manifest_item(running.get_json("/api/corpus"), "scan-a-p000-i000")["thumb"]
    path = corpus.cutout("scan-a-p000-i000")
    make_cutout(160, 200, margin=40).save(path)
    os.utime(path, (1, 1))

    second = manifest_item(running.get_json("/api/corpus"), "scan-a-p000-i000")["thumb"]
    assert first != second
    assert running.request("GET", first)[0] == 200 and running.request("GET", second)[0] == 200


def test_the_thumbnail_cache_lives_outside_the_tracked_tree(correct):
    # `content/` is ignored; a cache under `tools/` would be committed image data.
    assert correct.DEFAULT_THUMBS.parent.name == "content"
    assert correct.TOOLS_DIR not in correct.DEFAULT_THUMBS.parents


def test_an_item_serves_its_original_cutout(running, corpus):
    status, headers, body = running.request("GET", "/item/scan-a-p000-i001")
    assert status == 200
    assert headers["Content-Type"] == "image/png"
    assert body == corpus.cutout("scan-a-p000-i001").read_bytes()


@pytest.mark.parametrize("route", ["/item/", "/thumb/"])
@pytest.mark.parametrize("suffix", [
    "nobody-p000-i000",
    "",
    "../../../etc/passwd",
    "%2e%2e%2f%2e%2e%2fetc%2fpasswd",
    "scan-a-p000-i000/../scan-b-p000-i000",
    "scan-a-p000-i000.png",
])
def test_an_unknown_item_never_becomes_a_filesystem_path(running, corpus, route, suffix):
    status, _, body = running.request("GET", route + suffix)
    assert status == 404
    assert b"root:" not in body
    # Nothing was derived, so the cache directory was never even made.
    assert not corpus.thumbs.exists()


@pytest.mark.parametrize("route", ["/item/", "/thumb/"])
def test_a_cutout_that_escapes_the_corpus_is_refused(corpus, server_factory, route):
    """A sidecar's `image` is data off the disk, and a symlink out of the corpus is
    the one way it can name a file the corpus does not hold."""
    outside = corpus.root / "outside.png"
    make_cutout(40, 40).save(outside)
    secret = outside.read_bytes()
    folder = corpus.sidecars / "scan-a"
    (folder / "escape.png").symlink_to(outside)
    corpus.add("scan-a-p002-i000", stem="scan-a", page=2, image="escape.png", write_image=False)

    running = server_factory(corpus)
    status, _, body = running.request("GET", route + "scan-a-p002-i000")

    assert status == 404
    assert body != secret


def test_a_traversing_image_field_is_refused(corpus, server_factory):
    # `sidecars/scan-a/../../outside.png` is a real file just outside the corpus,
    # so the refusal is containment and not merely a missing file.
    outside = corpus.root / "outside.png"
    make_cutout(40, 40).save(outside)
    corpus.add("scan-a-p003-i000", stem="scan-a", page=3, image="../../outside.png", write_image=False)

    running = server_factory(corpus)
    status, _, body = running.request("GET", "/item/scan-a-p003-i000")
    assert status == 404
    assert body != outside.read_bytes()


# ------------------------------------------------------------ the client's files

def test_the_page_and_its_assets_are_served(corpus, server_factory):
    write_client(corpus)
    running = server_factory(corpus)

    status, headers, body = running.request("GET", "/")
    assert status == 200
    assert headers["Content-Type"].startswith("text/html")
    assert b"<!doctype html>" in body
    assert running.request("GET", "/js/wall.js")[1]["Content-Type"].startswith("text/javascript")
    assert running.request("GET", "/css/wall.css")[1]["Content-Type"].startswith("text/css")


def test_the_api_answers_before_the_page_exists(running, corpus):
    """U5 has not written the wall yet; the corpus and its images still serve."""
    assert not corpus.client.exists()
    status, headers, body = running.request("GET", "/")
    assert status == 404
    assert headers["Content-Type"].startswith("text/plain")
    assert running.request("GET", "/api/corpus")[0] == 200


@pytest.mark.parametrize("path", [
    "/../../../../etc/passwd",
    "/%2e%2e%2f%2e%2e%2fetc%2fpasswd",
    "/serve.py",
    "/js/../../../correct_server.py",
])
def test_a_path_out_of_the_client_directory_is_refused(corpus, server_factory, path):
    write_client(corpus)
    running = server_factory(corpus)
    status, _, body = running.request("GET", path)
    assert status == 404
    assert b"root:" not in body and b"CORRECT_PORT" not in body


def test_head_answers_without_a_body(corpus, server_factory):
    write_client(corpus)
    running = server_factory(corpus)
    for path in ("/", "/api/corpus", "/item/scan-a-p000-i000"):
        status, headers, body = running.request("HEAD", path)
        assert status == 200 and body == b""
        assert int(headers["Content-Length"]) > 0


# ------------------------------------------------------------ posture

def test_every_response_carries_the_content_policy(corpus, server_factory, correct):
    write_client(corpus)
    running = server_factory(corpus)
    thumb = manifest_item(running.get_json("/api/corpus"), "scan-a-p000-i000")["thumb"]

    exchanges = [
        running.request("GET", "/"),
        running.request("GET", "/api/corpus"),
        running.request("GET", thumb),
        running.request("GET", "/item/scan-a-p000-i000"),
        running.request("GET", "/nope.html"),
        running.request("PUT", "/api/corrections"),
        running.post_json("/api/corrections", {"filings": [{"item_id": "scan-b-p000-i000", "category": "wings"}]}),
        running.post_json("/api/corrections", {"filings": [{"item_id": "scan-b-p000-i000", "category": "nope"}]}),
    ]

    assert [status for status, _, _ in exchanges] == [200, 200, 200, 200, 404, 405, 200, 400]
    for status, headers, _ in exchanges:
        assert headers["Content-Security-Policy"] == correct.CONTENT_SECURITY_POLICY, status
        assert headers["X-Content-Type-Options"] == "nosniff", status


def test_nothing_is_written_to_the_terminal_while_serving(capfd, corpus, server_factory):
    write_client(corpus)
    running = server_factory(corpus)
    thumb = manifest_item(running.get_json("/api/corpus"), "scan-a-p000-i000")["thumb"]

    running.request("GET", "/")
    running.request("GET", thumb)
    running.request("GET", "/nope")
    running.request("GET", "/item/nobody")
    running.request("PUT", "/api/corrections")
    running.request("POST", "/api/corrections", body=b"not json",
                    headers={"Content-Length": "8"})
    running.post_json("/api/corrections", {"filings": [{"item_id": "scan-a-p000-i000", "category": "hat"}]})
    running.stop()

    captured = capfd.readouterr()
    assert (captured.out, captured.err) == ("", "")


# The first four are caught by name; the rest spell the same two wildcard
# addresses in ways no literal set can enumerate, so only the address the socket
# actually bound can refuse them. The last two are the IPv4-mapped spelling,
# which Linux binds to every IPv4 interface while `ipaddress` does not call it
# unspecified, so the post-bind check has to normalise before it judges.
@pytest.mark.parametrize("host", [
    "0.0.0.0", "::", "*", "", "0", "0.0", "00.0.0.0", "::0", "0:0:0:0:0:0:0:0",
    "::ffff:0.0.0.0", "::ffff:0:0",
])
def test_wildcard_host_is_refused(correct, corpus, monkeypatch, capsys, host):
    monkeypatch.setattr(correct, "CORRECT_PORT", 0)  # never touch the tool's own port
    created = []
    real_make_server = correct.make_server

    def spy(host, port, **roots):
        server = real_make_server(host, port, **roots)
        server.serve_forever = lambda *a, **kw: pytest.fail(
            f"started serving on the wildcard address {server.server_address}"
        )
        created.append(server)
        return server

    monkeypatch.setattr(correct, "make_server", spy)

    code = correct.main([
        "--host", host,
        "--sidecars", str(corpus.sidecars),
        "--corrections", str(corpus.corrections),
        "--thumbs", str(corpus.thumbs),
        "--client", str(corpus.client),
    ])
    err = capsys.readouterr().err

    assert code == 2
    assert repr(host) in err
    assert "refusing" in err.lower()
    # A wildcard reports itself as one rather than as merely not loopback, so the
    # message names the thing the person typed wrong.
    assert "wildcard" in err.lower()
    # Whatever was bound to find out is closed again: nothing is left listening.
    assert all(server.socket.fileno() == -1 for server in created)


# RFC 5737 TEST-NET-1, reserved for documentation: it is nobody's home network, so
# no tracked file here points at a real machine. Never bound either — the test
# below binds loopback and only reports this as the address the kernel gave back.
DOCUMENTATION_ADDRESS = "192.0.2.10"


def test_a_non_loopback_host_is_refused(correct, corpus, monkeypatch, capsys):
    """A wildcard is not the only way past "this machine only".

    An address on the home network is neither a wildcard nor loopback, and binding
    it would hand the unauthenticated write endpoint to every device in the house
    while both stderr messages still called this a tool for this desk.
    """
    monkeypatch.setattr(correct, "CORRECT_PORT", 0)
    created = []
    real_make_server = correct.make_server

    def spy(host, port, **roots):
        # Bound on loopback whatever was asked for. What is under test is what
        # `main` does with the address the kernel reports back, and finding that
        # out must not put this endpoint on a real network even once.
        server = real_make_server("127.0.0.1", port, **roots)
        server.server_address = (host, server.server_address[1])
        server.serve_forever = lambda *a, **kw: pytest.fail(
            f"started serving on the non-loopback address {server.server_address}"
        )
        created.append(server)
        return server

    monkeypatch.setattr(correct, "make_server", spy)

    code = correct.main([
        "--host", DOCUMENTATION_ADDRESS,
        "--sidecars", str(corpus.sidecars),
        "--corrections", str(corpus.corrections),
        "--thumbs", str(corpus.thumbs),
        "--client", str(corpus.client),
    ])
    err = capsys.readouterr().err

    assert code == 2
    assert DOCUMENTATION_ADDRESS in err
    assert "loopback" in err.lower()
    # Refused after the bind, so the socket it bound to find out has to be gone.
    assert all(server.socket.fileno() == -1 for server in created)


@pytest.mark.parametrize("host", ["127.0.0.1", "::1", "::ffff:127.0.0.1"])
def test_either_spelling_of_loopback_still_starts(correct, corpus, monkeypatch, capsys, host):
    """All three are this machine and only this machine, so all three start."""
    monkeypatch.setattr(correct, "CORRECT_PORT", 0)
    bound = []
    real_make_server = correct.make_server

    def spy(host, port, **roots):
        server = real_make_server(host, port, **roots)
        server.serve_forever = lambda *a, **kw: None
        bound.append(server)
        return server

    monkeypatch.setattr(correct, "make_server", spy)

    code = correct.main([
        "--host", host,
        "--sidecars", str(corpus.sidecars),
        "--corrections", str(corpus.corrections),
        "--thumbs", str(corpus.thumbs),
        "--client", str(corpus.client),
    ])

    assert code == 0, capsys.readouterr().err
    assert bound[0].server_address[0] == host


def test_a_mapped_address_is_judged_as_the_address_it_maps_to(correct):
    """Pinned as a unit, because `ipaddress` alone answers this differently per version.

    `ip_address("::ffff:127.0.0.1").is_loopback` is False on CPython 3.12 and True
    on 3.14, and `tools/pyproject.toml` allows anything from 3.10 up. The one guard
    between this write endpoint and the home network must not change its verdict
    with the interpreter, so both predicates resolve the mapped form to the IPv4
    address the kernel will actually bind and judge that.
    """
    assert correct.is_loopback_bind("::ffff:127.0.0.1") is True
    assert correct.is_wildcard_bind("::ffff:0.0.0.0") is True
    # The mapping is not a blanket pass: a mapped home-network address is still
    # neither loopback nor a wildcard.
    assert correct.is_loopback_bind(f"::ffff:{DOCUMENTATION_ADDRESS}") is False
    assert correct.is_wildcard_bind(f"::ffff:{DOCUMENTATION_ADDRESS}") is False


def test_the_host_defaults_to_loopback(correct, corpus, monkeypatch, capsys):
    """Unlike `web/serve.py`, which requires the flag: that one serves the tablet
    across the house and this one serves this desk (R16)."""
    monkeypatch.setattr(correct, "CORRECT_PORT", 0)
    bound = []
    real_make_server = correct.make_server

    def spy(host, port, **roots):
        server = real_make_server(host, port, **roots)
        server.serve_forever = lambda *a, **kw: None
        bound.append(server)
        return server

    monkeypatch.setattr(correct, "make_server", spy)

    code = correct.main([
        "--sidecars", str(corpus.sidecars),
        "--corrections", str(corpus.corrections),
        "--thumbs", str(corpus.thumbs),
        "--client", str(corpus.client),
    ])

    assert code == 0
    assert bound[0].server_address[0] == "127.0.0.1"
    out = capsys.readouterr().out
    assert "127.0.0.1" in out
    # The page is not written yet, and the person should hear that rather than
    # meet a 404 with no explanation.
    assert "index.html" in out


def test_the_tool_does_not_share_the_web_version_s_port(correct, serve):
    # 8777 is shared so the web version and the collector cannot co-run (KTD6);
    # this tool has to work while the tablet is being served.
    assert correct.CORRECT_PORT != serve.SHARED_PORT
    flags = {opt for action in correct.build_parser()._actions for opt in action.option_strings}
    assert "--port" not in flags
    assert correct.WILDCARD_HOSTS == serve.WILDCARD_HOSTS


def test_a_held_port_refuses_to_bind(correct, corpus, running):
    with pytest.raises(OSError):
        correct.make_server(
            "127.0.0.1", running.port,
            client_dir=corpus.client, sidecars_dir=corpus.sidecars,
            corrections_dir=corpus.corrections, thumbs_dir=corpus.thumbs,
        )


def test_a_missing_corpus_is_refused(correct, corpus, capsys, tmp_path):
    code = correct.main([
        "--host", "127.0.0.1",
        "--sidecars", str(tmp_path / "nope"),
        "--corrections", str(corpus.corrections),
    ])
    assert code == 2
    assert "refusing to start" in capsys.readouterr().err


def test_a_repeated_item_id_is_refused_before_anything_binds(correct, corpus):
    """The client names an item by its id, so two items answering to one id would
    serve one and file the verdict against whichever won."""
    corpus.add("scan-a-p000-i000", stem="scan-b", page=0, bbox=(5, 5, 60, 60))

    with pytest.raises(correct.CorpusError) as caught:
        correct.make_server(
            "127.0.0.1", 0,
            client_dir=corpus.client, sidecars_dir=corpus.sidecars,
            corrections_dir=corpus.corrections, thumbs_dir=corpus.thumbs,
        )
    assert "scan-a-p000-i000" in str(caught.value)


# ------------------------------------------------- unfiling, so undo can reach disk

def test_an_unfile_removes_that_record_and_leaves_the_rest(running, corpus):
    """Undo has to reach disk, because a filed item leaves the wall immediately.

    A run filed by one mis-key can be dozens of items, and the batch flushes on a
    short interval, so by the time somebody reaches for undo the records are
    usually already written. Without this the only recovery is editing the file.
    """
    running.post_json("/api/corrections", {"filings": [
        {"item_id": "scan-a-p000-i000", "category": "hat"},
        {"item_id": "scan-a-p000-i001", "category": "top"},
    ]})

    status, _, payload = running.post_json(
        "/api/corrections", {"filings": [{"item_id": "scan-a-p000-i000", "unfile": True}]}
    )

    assert status == 200, payload
    assert payload["failed"] == []
    assert payload["written"] == [{"source_pdf": "scan-a", "filed": 0, "unfiled": 1, "total": 1}]
    on_disk = read_corrections(corpus.corrections_file("scan-a"))
    assert [c.category for c in on_disk.values()] == ["top"]


def test_an_unfiled_item_is_on_the_wall_again(running, corpus):
    """The manifest is what the wall reads, so undo is only real if `filed` clears."""
    running.post_json("/api/corrections", {"filings": [
        {"item_id": "scan-a-p000-i000", "category": "hat"}]})
    filed = {i["item_id"]: i["filed"] for i in running.get_json("/api/corpus")["items"]}
    assert filed["scan-a-p000-i000"] == {"category": "hat", "rejection": None}

    running.post_json("/api/corrections", {"filings": [
        {"item_id": "scan-a-p000-i000", "unfile": True}]})

    after = {i["item_id"]: i["filed"] for i in running.get_json("/api/corpus")["items"]}
    assert after["scan-a-p000-i000"] is None


def test_unfiling_something_never_filed_is_not_an_error(running, corpus):
    """Undo of a filing the server never received is the state the caller wanted."""
    status, _, payload = running.post_json(
        "/api/corrections", {"filings": [{"item_id": "scan-b-p000-i000", "unfile": True}]}
    )

    assert status == 200, payload
    assert payload["failed"] == []
    assert read_corrections(corpus.corrections_file("scan-b")) == {}


def test_an_unfile_carrying_a_verdict_is_refused_whole(running, corpus):
    """Filing and unfiling one item in one breath is a client bug, not a merge."""
    running.post_json("/api/corrections", {"filings": [
        {"item_id": "scan-a-p000-i000", "category": "hat"}]})
    before = corpus.corrections_file("scan-a").read_bytes()

    status, _, payload = running.post_json("/api/corrections", {"filings": [
        {"item_id": "scan-a-p000-i001", "category": "top"},
        {"item_id": "scan-a-p000-i000", "unfile": True, "category": "shoes"},
    ]})

    assert status == 400
    assert "scan-a-p000-i000" in payload["error"]
    assert corpus.corrections_file("scan-a").read_bytes() == before


def test_an_unfile_spanning_two_pdfs_touches_only_those_files(running, corpus):
    """Undo of a run crosses books the same way filing it did."""
    running.post_json("/api/corrections", {"filings": [
        {"item_id": "scan-a-p000-i000", "category": "hat"},
        {"item_id": "scan-b-p000-i000", "category": "wings"},
    ]})
    before = snapshot(corpus.sidecars, corpus.corrections, corpus.thumbs)

    status, _, payload = running.post_json("/api/corrections", {"filings": [
        {"item_id": "scan-a-p000-i000", "unfile": True},
        {"item_id": "scan-b-p000-i000", "unfile": True},
    ]})

    assert status == 200, payload
    assert [entry["source_pdf"] for entry in payload["written"]] == ["scan-a", "scan-b"]
    after = snapshot(corpus.sidecars, corpus.corrections, corpus.thumbs)
    changed = {path for path in set(before) | set(after) if before.get(path) != after.get(path)}
    assert changed == {corpus.corrections_file("scan-a"), corpus.corrections_file("scan-b")}
    assert read_corrections(corpus.corrections_file("scan-a")) == {}


def test_filing_and_unfiling_one_item_in_one_batch_is_refused(running, corpus):
    """Two entries, opposite intents, one item: which one won is not for us to guess.

    Withdrawals are applied before filings, so resolving it silently would keep
    the filing and quietly drop the undo — the one outcome nobody asked for. The
    wall keys its open batch by item, so this only arrives from a client bug.
    """
    running.post_json("/api/corrections", {"filings": [
        {"item_id": "scan-a-p000-i001", "category": "top"}]})
    before = corpus.corrections_file("scan-a").read_bytes()

    status, _, payload = running.post_json("/api/corrections", {"filings": [
        {"item_id": "scan-a-p000-i000", "category": "hat"},
        {"item_id": "scan-a-p000-i000", "unfile": True},
    ]})

    assert status == 400
    assert "scan-a-p000-i000" in payload["error"]
    assert corpus.corrections_file("scan-a").read_bytes() == before


def test_filing_one_item_twice_in_one_batch_is_refused(running, corpus):
    """Two categories for one item is the same ambiguity wearing different clothes.

    Merging is last-wins, so honouring it would drop a verdict somebody asked for
    just as explicitly as the one that landed.
    """
    status, _, payload = running.post_json("/api/corrections", {"filings": [
        {"item_id": "scan-a-p000-i000", "category": "hat"},
        {"item_id": "scan-a-p000-i000", "category": "shoes"},
    ]})

    assert status == 400
    assert "scan-a-p000-i000" in payload["error"]
    assert read_corrections(corpus.corrections_file("scan-a")) == {}


# ------------------------------------- ordering two writes for one item by revision

# The wall's `pagehide` write cannot wait behind the queue it serializes everything
# else through — a document being torn down is no place to hold a promise — so it
# goes out as a beacon and can overtake a batch still in flight. When both name one
# item, the merge is last-wins, and the person's last action would be kept or lost
# depending on which request the server happened to handle second. So the client
# stamps every filing with its page's session and a per-item revision, and the order
# the file ends up in is decided by those rather than by arrival.

SESSION = "page-7f3c"


def filed_categories(corpus, stem):
    return [c.category for c in read_corrections(corpus.corrections_file(stem)).values()]


def test_an_older_revision_does_not_replace_a_verdict_already_written(running, corpus):
    """The race itself: the newer verdict lands first, the older one arrives after.

    That is exactly the shape a beacon overtaking an in-flight batch produces, and
    the newer verdict is the one the person last chose.
    """
    page = running.generation()
    status, _, payload = running.post_json("/api/corrections", {"session": SESSION, "generation": page, "filings": [
        {"item_id": "scan-a-p000-i000", "category": "shoes", "revision": 2}]})
    assert status == 200, payload

    status, _, payload = running.post_json("/api/corrections", {"session": SESSION, "generation": page, "filings": [
        {"item_id": "scan-a-p000-i000", "category": "hat", "revision": 1}]})

    # Not an error: the verdict the person chose last is on disk, which is what
    # they asked for, and the answer keeps the shape the client reverts from.
    assert status == 200, payload
    assert payload["failed"] == []
    assert filed_categories(corpus, "scan-a") == ["shoes"]


def test_a_newer_revision_still_replaces_the_verdict_before_it(running, corpus):
    """The ordinary case, which the gate must not get in the way of: re-filing works."""
    page = running.generation()
    running.post_json("/api/corrections", {"session": SESSION, "generation": page, "filings": [
        {"item_id": "scan-a-p000-i000", "category": "hat", "revision": 1}]})
    running.post_json("/api/corrections", {"session": SESSION, "generation": page, "filings": [
        {"item_id": "scan-a-p000-i000", "category": "shoes", "revision": 2}]})

    assert filed_categories(corpus, "scan-a") == ["shoes"]


def test_an_older_revision_is_dropped_without_taking_the_batch_with_it(running, corpus):
    """One stale record in a batch is not a bad batch: the rest is still a judgement."""
    page = running.generation()
    running.post_json("/api/corrections", {"session": SESSION, "generation": page, "filings": [
        {"item_id": "scan-a-p000-i000", "category": "shoes", "revision": 4}]})

    status, _, payload = running.post_json("/api/corrections", {"session": SESSION, "generation": page, "filings": [
        {"item_id": "scan-a-p000-i000", "category": "hat", "revision": 3},
        {"item_id": "scan-a-p000-i001", "category": "top", "revision": 1},
    ]})

    assert status == 200, payload
    filed = {
        c.bbox.as_tuple(): c.category
        for c in read_corrections(corpus.corrections_file("scan-a")).values()
    }
    assert filed == {(120, 240, 160, 200): "shoes", (400, 240, 180, 320): "top"}


def test_a_withdrawal_is_not_undone_by_the_filing_it_overtook(running, corpus):
    """The undo half of the race: a filing arriving after its own undo must not re-file.

    Undo flushes at once, but the batch it withdraws can still be in flight, so the
    withdrawal is the one that leaves by beacon and arrives first.
    """
    page = running.generation()
    status, _, payload = running.post_json("/api/corrections", {"session": SESSION, "generation": page, "filings": [
        {"item_id": "scan-a-p000-i000", "unfile": True, "revision": 2}]})
    assert status == 200, payload

    status, _, payload = running.post_json("/api/corrections", {"session": SESSION, "generation": page, "filings": [
        {"item_id": "scan-a-p000-i000", "category": "hat", "revision": 1}]})

    assert status == 200, payload
    assert read_corrections(corpus.corrections_file("scan-a")) == {}


def test_an_undo_after_a_filing_still_withdraws_it(running, corpus):
    """And the ordinary order of those two, which must keep working."""
    page = running.generation()
    running.post_json("/api/corrections", {"session": SESSION, "generation": page, "filings": [
        {"item_id": "scan-a-p000-i000", "category": "hat", "revision": 1}]})
    running.post_json("/api/corrections", {"session": SESSION, "generation": page, "filings": [
        {"item_id": "scan-a-p000-i000", "unfile": True, "revision": 2}]})

    assert read_corrections(corpus.corrections_file("scan-a")) == {}


def test_a_batch_naming_no_session_is_held_to_no_order(running, corpus):
    """A client that claims no session is not in this race — `curl` at this desk.

    Nothing orders its writes, so ordering them by a number it never sent would
    drop filings for no reason anybody could see.
    """
    page = running.generation()
    running.post_json("/api/corrections", {"session": SESSION, "generation": page, "filings": [
        {"item_id": "scan-a-p000-i000", "category": "shoes", "revision": 9}]})

    status, _, payload = running.post_json("/api/corrections", {"filings": [
        {"item_id": "scan-a-p000-i000", "category": "hat"}]})

    assert status == 200, payload
    assert filed_categories(corpus, "scan-a") == ["hat"]


def test_a_revision_that_failed_to_land_does_not_hold_back_an_older_one(running, corpus):
    """Only a write that reached disk closes the door on an older revision.

    A refused write is reverted on the page, back to whatever an earlier revision
    put there — and that verdict has to be writable, or the page would be left
    disagreeing with the file for the rest of the sitting.
    """
    page = running.generation()
    # The realistic failure: a hand edit that broke the JSON mid-sitting.
    corpus.corrections_file("scan-a").write_text("{ not json", encoding="utf-8")
    status, _, payload = running.post_json("/api/corrections", {"session": SESSION, "generation": page, "filings": [
        {"item_id": "scan-a-p000-i000", "category": "shoes", "revision": 2}]})
    assert status == 500
    assert [entry["source_pdf"] for entry in payload["failed"]] == ["scan-a"]

    corpus.corrections_file("scan-a").unlink()
    status, _, payload = running.post_json("/api/corrections", {"session": SESSION, "generation": page, "filings": [
        {"item_id": "scan-a-p000-i000", "category": "hat", "revision": 1}]})

    assert status == 200, payload
    assert filed_categories(corpus, "scan-a") == ["hat"]


@pytest.mark.parametrize("payload, reason", [
    ({"session": "", "generation": 1, "filings": [{"item_id": "scan-a-p000-i000", "category": "hat", "revision": 1}]},
     "an empty session names no page"),
    ({"session": 7, "generation": 1, "filings": [{"item_id": "scan-a-p000-i000", "category": "hat", "revision": 1}]},
     "a session is a name, not a number"),
    ({"session": SESSION, "generation": 1, "filings": [{"item_id": "scan-a-p000-i000", "category": "hat"}]},
     "a session with no revision cannot be ordered"),
    ({"session": SESSION, "generation": 1, "filings": [{"item_id": "scan-a-p000-i000", "category": "hat", "revision": "2"}]},
     "a revision is a count, not a string"),
    ({"session": SESSION, "generation": 1, "filings": [{"item_id": "scan-a-p000-i000", "category": "hat", "revision": True}]},
     "`true` is an int to Python and is not a revision"),
    ({"session": SESSION, "generation": 1, "filings": [{"item_id": "scan-a-p000-i000", "category": "hat", "revision": -1}]},
     "a negative revision counts nothing"),
    ({"filings": [{"item_id": "scan-a-p000-i000", "category": "hat", "revision": 1}]},
     "a revision with no session is a stamp nothing can be compared to"),
])
def test_a_half_given_stamp_refuses_the_whole_batch(running, corpus, payload, reason):
    """Ordering is either claimed properly or not claimed at all.

    Accepting a stamp that cannot be compared would leave the client believing its
    writes were ordered while they landed by arrival, which is the defect this
    whole mechanism exists to remove.
    """
    status, headers, body = running.post_json("/api/corrections", payload)

    assert status == 400, reason
    assert "error" in body
    assert headers["Content-Type"].startswith("application/json")
    assert not corpus.corrections_file("scan-a").exists()


# ------------------------------------------------ ordering across page loads
# The revisions above order one page's writes against each other. They cannot
# order two page loads: the counter restarts at 1 every reload, so a beacon the
# old page sent on its way out carries numbers the new page has not reached yet
# and would win on arrival. What separates the two is a generation the server
# hands out with the corpus — one per load, rising — and a filing is newer than
# what is on disk only if its (generation, revision) is.


def test_a_beacon_from_the_page_before_a_reload_does_not_overwrite_the_new_one(running, corpus):
    """The hole the per-session comparison left: an old load's delayed write.

    The person files an item, reloads, files it differently, and the first page's
    `pagehide` beacon only now arrives — carrying a revision far above anything the
    new page has counted to. Arrival order says it wins; the generation says it is
    a page that has since gone away.
    """
    page, after_reload = running.generation(), running.generation()
    status, _, payload = running.post_json("/api/corrections", {
        "session": "page-after-reload", "generation": after_reload, "filings": [
            {"item_id": "scan-a-p000-i000", "category": "shoes", "revision": 1}]})
    assert status == 200, payload

    status, _, payload = running.post_json("/api/corrections", {
        "session": SESSION, "generation": page, "filings": [
            {"item_id": "scan-a-p000-i000", "category": "hat", "revision": 9}]})

    assert status == 200, payload
    assert payload["failed"] == []
    assert filed_categories(corpus, "scan-a") == ["shoes"]


def test_a_filing_after_a_reload_still_replaces_the_sitting_before_it(running, corpus):
    """The regression the generation could introduce, pinned: a reload must still file.

    The counter restarting at 1 is why sessions were compared at all, and the
    generation has to carry that: the new page's first filing beats the old page's
    ninth because the load is later, not because the number is bigger.
    """
    page, after_reload = running.generation(), running.generation()
    running.post_json("/api/corrections", {"session": SESSION, "generation": page, "filings": [
        {"item_id": "scan-a-p000-i000", "category": "shoes", "revision": 9}]})

    status, _, payload = running.post_json("/api/corrections", {
        "session": "page-after-reload", "generation": after_reload, "filings": [
            {"item_id": "scan-a-p000-i000", "category": "hat", "revision": 1}]})

    assert status == 200, payload
    assert filed_categories(corpus, "scan-a") == ["hat"]


def test_a_filing_left_out_of_the_file_is_named_so_the_page_can_take_it_back(running, corpus):
    """A write the order refused is reported, because the page is still showing it.

    Within one load this is the person's own older verdict and the page has moved
    past it already. Across two loads it is another page's verdict that won, and
    this page is displaying one that never reached disk — so the server names what
    it left out either way and lets the page decide whether it still matters.
    """
    page, after_reload = running.generation(), running.generation()
    running.post_json("/api/corrections", {"session": "page-after-reload", "generation": after_reload, "filings": [
        {"item_id": "scan-a-p000-i000", "category": "shoes", "revision": 1}]})

    status, _, payload = running.post_json("/api/corrections", {
        "session": SESSION, "generation": page, "filings": [
            {"item_id": "scan-a-p000-i000", "category": "hat", "revision": 9},
            {"item_id": "scan-a-p000-i001", "category": "top", "revision": 1},
        ]})

    assert status == 200, payload
    assert payload["failed"] == []
    assert payload["superseded"] == ["scan-a-p000-i000"]
    assert sorted(filed_categories(corpus, "scan-a")) == ["shoes", "top"]


def test_a_withdrawal_the_order_refused_is_named_too(running, corpus):
    """Undo takes the same route, so a refused one has to come back the same way."""
    page, after_reload = running.generation(), running.generation()
    running.post_json("/api/corrections", {"session": "page-after-reload", "generation": after_reload, "filings": [
        {"item_id": "scan-a-p000-i000", "category": "shoes", "revision": 1}]})

    status, _, payload = running.post_json("/api/corrections", {
        "session": SESSION, "generation": page, "filings": [
            {"item_id": "scan-a-p000-i000", "unfile": True, "revision": 9}]})

    assert status == 200, payload
    assert payload["superseded"] == ["scan-a-p000-i000"]
    assert filed_categories(corpus, "scan-a") == ["shoes"]


def test_a_batch_that_lands_whole_names_nothing_superseded(running, corpus):
    """The ordinary answer keeps its shape: nothing left out, nothing to take back."""
    page = running.generation()
    status, _, payload = running.post_json("/api/corrections", {
        "session": SESSION, "generation": page, "filings": [
            {"item_id": "scan-a-p000-i000", "category": "hat", "revision": 1}]})

    assert status == 200, payload
    assert payload["superseded"] == []


def test_the_corpus_hands_each_page_load_a_rising_generation(running):
    """Two loads, two generations, and the later one is higher — that is the whole order."""
    first = running.get_json("/api/corpus")["generation"]
    second = running.get_json("/api/corpus")["generation"]

    assert isinstance(first, int)
    assert second > first


def test_a_generation_outlives_a_restart_so_a_page_older_than_it_cannot_win(corpus, server_factory):
    """A counter starting at 1 again would hand an old page's beacon the higher number.

    The page can outlive the process — the server is restarted at this desk between
    sittings — so the generation is seeded from the clock rather than from zero, and
    a fresh process issues numbers above every one it issued before.
    """
    before = server_factory(corpus).get_json("/api/corpus")["generation"]

    after = server_factory(corpus).get_json("/api/corpus")["generation"]

    assert after > before


def test_a_page_s_own_generation_is_what_it_files_with(running, corpus):
    """The number the corpus handed out is the number that orders that page's writes."""
    generation = running.get_json("/api/corpus")["generation"]

    status, _, payload = running.post_json("/api/corrections", {
        "session": SESSION, "generation": generation, "filings": [
            {"item_id": "scan-a-p000-i000", "category": "shoes", "revision": 1}]})

    assert status == 200, payload
    assert filed_categories(corpus, "scan-a") == ["shoes"]


@pytest.mark.parametrize("payload, reason", [
    ({"session": SESSION, "filings": [{"item_id": "scan-a-p000-i000", "category": "hat", "revision": 1}]},
     "a session with no generation cannot be ordered against another load"),
    ({"generation": 1, "filings": [{"item_id": "scan-a-p000-i000", "category": "hat"}]},
     "a generation with no session is half a stamp"),
    ({"session": SESSION, "generation": "1",
      "filings": [{"item_id": "scan-a-p000-i000", "category": "hat", "revision": 1}]},
     "a generation is a number, not a string"),
    ({"session": SESSION, "generation": True,
      "filings": [{"item_id": "scan-a-p000-i000", "category": "hat", "revision": 1}]},
     "`true` is an int to Python and is not a generation"),
    ({"session": SESSION, "generation": -1,
      "filings": [{"item_id": "scan-a-p000-i000", "category": "hat", "revision": 1}]},
     "a negative generation orders nothing"),
])
def test_a_half_given_generation_refuses_the_whole_batch(running, corpus, payload, reason):
    """Same rule as the revision: a stamp is claimed properly or not claimed at all."""
    status, headers, body = running.post_json("/api/corrections", payload)

    assert status == 400, reason
    assert "error" in body
    assert not corpus.corrections_file("scan-a").exists()


def test_one_stem_from_two_source_folders_is_refused_before_anything_binds(corpus, correct):
    """Two books of one name would file their labels into one corrections file.

    The correction key is the source PDF's stem plus geometry, so items from two
    different books share a key whenever their cutouts landed in the same place on
    the page — and two scans of one physical page do exactly that. Refused where
    the corpus is read, which is before the wall can take a single keystroke.
    """
    corpus.add("scan-a-p000-i002", stem="scan-a", source_folder="Knight", bbox=(900, 900, 120, 120))

    with pytest.raises(correct.CorpusError) as caught:
        correct.load_corpus(corpus.sidecars)

    assert "scan-a" in str(caught.value)
    assert "Fantasy" in str(caught.value) and "Knight" in str(caught.value)


def test_a_stem_that_breaks_a_url_is_refused_before_anything_binds(corpus, correct):
    """The backstop for a corpus extracted before the pipeline refused such a name.

    Every item of that book is unreachable: the wall asks for `/thumb/<item_id>`,
    and a `#` in the stem means the browser sends only what precedes it. Refusing
    the corpus is louder than serving a wall whose tiles will not load, and the
    person can rename the PDF and re-extract.
    """
    corpus.add("Fantasy #1-p000-i000", stem="Fantasy #1", bbox=(900, 900, 120, 120))

    with pytest.raises(correct.CorpusError) as caught:
        correct.load_corpus(corpus.sidecars)

    assert "Fantasy #1" in str(caught.value) and "#" in str(caught.value)


# ------------------------------------------------ ordering across a restart
# The generation orders page loads within one run of the server. It cannot, on its
# own, order them across a restart: the stamps live in memory, so a fresh process
# has no record of what the last one wrote and the first write for an item is
# allowed whatever it carries. The order therefore starts with a floor — the
# number the counter was seeded with — and refuses anything issued before this
# process began.


def test_a_beacon_from_before_a_restart_does_not_overwrite_what_is_on_disk(corpus, server_factory):
    """The hole the in-memory stamps leave: a restart between the two writes.

    Two pages are open. The newer one files, and that verdict reaches disk. The
    server is then stopped and started — an ordinary thing at this desk, between
    sittings — and only now does the older page's `pagehide` beacon arrive. The
    fresh process has no stamp for that item, so arrival order would let a page
    that has long gone away replace the verdict a later one wrote.
    """
    first = server_factory(corpus)
    stale = first.generation()  # the load that will still be open after the restart
    newer = first.generation()  # the load that files

    status, _, payload = first.post_json("/api/corrections", {
        "session": "page-still-open", "generation": newer, "filings": [
            {"item_id": "scan-a-p000-i000", "category": "shoes", "revision": 1}]})
    assert status == 200, payload
    assert filed_categories(corpus, "scan-a") == ["shoes"]
    first.stop()

    second = server_factory(corpus)
    status, _, payload = second.post_json("/api/corrections", {
        "session": SESSION, "generation": stale, "filings": [
            {"item_id": "scan-a-p000-i000", "category": "hat", "revision": 9}]})

    assert status == 200, payload
    assert payload["failed"] == []
    # The verdict on disk first: that is the loss, and the report below is only how
    # the page carrying the refused one gets to hear about it.
    assert filed_categories(corpus, "scan-a") == ["shoes"]
    assert payload["superseded"] == ["scan-a-p000-i000"]


def test_a_page_loaded_after_a_restart_can_still_file_over_what_is_on_disk(corpus, server_factory):
    """The regression a floor could introduce, pinned: the new page must still win.

    Refusing everything issued before this process began is only right if a load
    issued after it is still free to change what the last run wrote. Otherwise the
    floor would make every already-filed item unlabellable until the file was
    edited by hand.
    """
    first = server_factory(corpus)
    first.post_json("/api/corrections", {
        "session": "page-before-restart", "generation": first.generation(), "filings": [
            {"item_id": "scan-a-p000-i000", "category": "shoes", "revision": 1}]})
    assert filed_categories(corpus, "scan-a") == ["shoes"]
    first.stop()

    second = server_factory(corpus)
    status, _, payload = second.post_json("/api/corrections", {
        "session": "page-after-restart", "generation": second.generation(), "filings": [
            {"item_id": "scan-a-p000-i000", "category": "hat", "revision": 1}]})

    assert status == 200, payload
    assert payload["superseded"] == []
    assert filed_categories(corpus, "scan-a") == ["hat"]


def test_an_unstamped_write_is_still_written_after_a_restart(corpus, server_factory):
    """`curl` at this desk names no session, so it is in no race and no floor binds it."""
    first = server_factory(corpus)
    first.post_json("/api/corrections", {
        "session": "page-before-restart", "generation": first.generation(), "filings": [
            {"item_id": "scan-a-p000-i000", "category": "shoes", "revision": 1}]})
    first.stop()

    second = server_factory(corpus)
    status, _, payload = second.post_json("/api/corrections", {"filings": [
        {"item_id": "scan-a-p000-i000", "category": "hat"}]})

    assert status == 200, payload
    assert filed_categories(corpus, "scan-a") == ["hat"]
