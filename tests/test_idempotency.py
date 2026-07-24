"""The run-twice test — the guarantee the whole system rests on. See
PROMPTS.md P9 and CLAUDE.md §1 (four independent layers of dedup).

test_push_twice_creates_no_duplicates hits the real Readwise and Anthropic
APIs (proving "push twice creates nothing new" requires actually pushing
twice against live state) and costs a few cents each run — deliberate,
per PROMPTS.md: verify this now with five highlights, not in November with
forty thousand. The other two tests are pure/local and free: they isolate
the actual determinism guarantee (book_uid and the chunker are stable
across independent runs; highlight_url is a pure hash function) without
depending on the model selecting the same passages twice, which it is not
guaranteed to do.
"""

import shutil
from pathlib import Path

from distiller.chunk import parse
from distiller.config import load as load_config
from distiller.db import connect
from distiller.push import book_uid, highlight_url, push_chapter

TEST_EPUB = (
    "/Users/polymath/Downloads/A Terrible Thing to Waste_ Environmental Racism and "
    "Its Assault on the American Mind by Harriet A. Washington EPUB/"
    "A Terrible Thing to Waste by Harriet A. Washington.epub"
)
TEST_CHAPTER = 3


def test_push_twice_creates_no_duplicates():
    config = load_config()
    conn = connect(Path(config.paths.state) / "queue.db")

    push_chapter(TEST_EPUB, TEST_CHAPTER, config=config)
    rows_after_first = list(
        conn.execute(
            "select highlight_url, readwise_id from passages where chapter_idx = ?",
            (TEST_CHAPTER,),
        )
    )

    push_chapter(TEST_EPUB, TEST_CHAPTER, config=config)
    rows_after_second = list(
        conn.execute(
            "select highlight_url, readwise_id from passages where chapter_idx = ?",
            (TEST_CHAPTER,),
        )
    )

    assert len(rows_after_second) == len(rows_after_first)
    ids_first = {r["highlight_url"]: r["readwise_id"] for r in rows_after_first}
    ids_second = {r["highlight_url"]: r["readwise_id"] for r in rows_after_second}
    assert ids_first == ids_second  # no new readwise_ids appeared


def test_chunk_is_deterministic_across_separate_parses():
    """A prerequisite for highlight_url determinism: two independent parses
    of the same file must produce identical paragraph text and locations,
    or the hash of "the same" passage would silently drift."""
    book1 = parse(TEST_EPUB)
    book2 = parse(TEST_EPUB)
    ch1, ch2 = book1.chapters[TEST_CHAPTER], book2.chapters[TEST_CHAPTER]

    assert [p.text for p in ch1.paragraphs] == [p.text for p in ch2.paragraphs]
    assert [p.para_idx for p in ch1.paragraphs] == [p.para_idx for p in ch2.paragraphs]
    assert book_uid(TEST_EPUB) == book_uid(TEST_EPUB)


def test_highlight_url_is_a_pure_function_of_uid_and_text():
    uid1 = book_uid(TEST_EPUB)
    uid2 = book_uid(TEST_EPUB)
    text = "Arbitrary fixed text used only to check hash purity, not sourced from any chapter."
    assert highlight_url(uid1, text) == highlight_url(uid2, text)


def test_book_uid_stable_across_renamed_file(tmp_path):
    copy_path = tmp_path / "renamed-copy.epub"
    shutil.copyfile(TEST_EPUB, copy_path)
    assert book_uid(TEST_EPUB) == book_uid(copy_path)
