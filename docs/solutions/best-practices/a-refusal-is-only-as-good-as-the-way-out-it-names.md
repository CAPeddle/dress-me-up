---
title: A refusal is only as good as the way out it names
date: 2026-12-24
category: best-practices
module: content_pipeline
problem_type: best_practice
component: tooling
severity: high
resolution_type: code_fix
applies_when:
  - Adding a guard that refuses a corpus, a file, or a name rather than processing it
  - Writing an error message that tells the operator which command to run next
  - Testing a refusal with pytest.raises or an exit-code assertion
  - Reviewing a stage that reads an artifact another stage wrote
symptoms:
  - A refusal named a command that exits non-zero for the same reason the refusal fired
  - The only remaining remedy the tooling suggested would have orphaned every human label for the book
  - The test asserted the refusal and the command name in the message, and stopped there
related_components:
  - testing_framework
  - documentation
tags:
  - guards
  - error-messages
  - recovery-path
  - dead-end
  - content-pipeline
  - triage
  - testing
---

# A refusal is only as good as the way out it names

## Context

Three stages of this pipeline read a book's triage manifest, and `manifest_path`
in `dressup_pipeline/triage.py` finds it by the PDF's stem. A book that moved
between set folders therefore still answers to the manifest written for it
before the move — and following that manifest would turn and crop a page by a
verdict passed on a different scan. `build_bodies` had no check for this, so
PR #2 added one: it compares the two names triage recorded and refuses, naming
the command to put it right.

Moving a book between set folders is not an unusual accident. It is the ordinary
way a book's group is assigned, because `HeuristicClassifier._group` takes the
group from the containing folder.

The refusal was right. The way out it named was not: running
`tools/triage_pages.py` for that book hits triage's own check on the same stale
manifest and exits 2, naming a second book that does not exist. The only other
remedy the tooling offered was the one triage printed — rename the PDF — and the
stem is what every correction is keyed by (`pdf_stem` in
`dressup_pipeline/corrections.py`), so taking that advice would have orphaned the
book's entire labelling to repair its triage.

The test did not catch it. It asserted that the refusal fired, that the message
named both folders, and that it named `triage_pages.py`. Every one of those
assertions passed against a message whose instruction could not be carried out.

## Guidance

When a refusal tells someone what to do next, write a test that does it and
asserts it worked. Not that the message names the command — that the command
succeeds.

```python
# Asserts the refusal, and nothing about the recovery.
with pytest.raises(BodyError, match="triage_pages.py"):
    build_bodies(...)

# Follows the printed remedy to the end.
with pytest.raises(SystemExit):
    _run_cli([str(moved_pdf), "--out", str(out)])
stale = manifest_path(out, moved_pdf)
refusal = capsys.readouterr().err
assert str(stale) in refusal and "delete" in refusal

stale.unlink()                                             # do what it said

assert _run_cli([str(moved_pdf), "--out", str(out)]) == 0  # and it works
assert Manifest.read(stale).source_folder == "Knight"
```

`test_a_book_that_moved_can_be_re_triaged_the_way_the_refusal_says` in
`tools/tests/test_triage.py` is that test. It fails against the old message and
passes against the new one, which was verified by stashing the fix and watching
it go red.

Two things make a printed remedy likely to be a dead end, and both are worth
checking by hand before trusting one:

- **The remedy runs a stage that has its own guard on the same state.** A stale
  artifact that one stage refuses to read is usually one another stage refuses to
  overwrite. Ask what the remedy's first check will see.
- **The remedy renames or deletes something an identity is keyed by.** Here the
  stem keys the manifest, every item id, and the corrections file, so "rename the
  PDF" is never a repair — it is a second, quieter loss.

## Why This Matters

A guard that refuses and then strands the person is worse than useful: the
refusal is loud and correct, the operator believes the message, runs what it
says, gets a second refusal that names a book that does not exist, and is left to
guess. The guess most likely to look reasonable — rename the file, the thing both
messages kept suggesting — is the one that destroys the hand-filed labels the
whole tool exists to collect. The guard was added to prevent silent corruption of
one Base Body, and its dead end pointed at losing a book's whole labelling.

This also shows what a refusal test is for. Asserting `pytest.raises` proves the
code *declined*. It proves nothing about whether declining left a usable state,
and the assertion that looks most like coverage — matching the command name in
the message — is exactly the assertion a broken remedy satisfies.

## When to Apply

Any time a message tells a person what to run, delete, rename, or re-run:
`parser.error`, a raised pipeline error whose text names a command, a CLI usage
hint, or a README recovery step. It applies most sharply where the stages share
state keyed by a name, which in this pipeline is every stage, since the stem is a
book's only name.

It does not apply to a refusal that names no remedy. A guard may legitimately
just say no — but then say so plainly rather than naming a command that cannot
help.

## Examples

Reproduced end to end, before and after:

```
$ triage_pages.py source/Fantasy/book.pdf --out triage        # rc 0
$ mv source/Fantasy/book.pdf source/Knight/book.pdf
$ triage_pages.py source/Knight/book.pdf --out triage         # the printed remedy
error: triage/book.json already describes Fantasy/book.pdf, not Knight/book.pdf:
       two books of one name cannot both be triaged here; rename one of them
                                                              # rc 2 — dead end

# after: every one of the three messages names a remedy that works
$ rm triage/book.json && triage_pages.py source/Knight/book.pdf --out triage
                                                              # rc 0
```

The fix changed only the messages in `dressup_pipeline/bodies.py`,
`triage_pages.py` and `extract_pdf.py` — each now names deleting the stale
manifest, and distinguishes one book that moved from two books of one name,
which the old wording asserted without knowing. On branch
`feat/playable-web-version`, not yet pushed to PR #2 as of this writing.

## Related

- [Thresholds tuned on one source fail on the next](thresholds-tuned-on-one-source-fail-on-the-next.md) — the same habit in a different place: a number was trusted because it had been measured, not because it had been measured against the case that would break it.
