from kb_index.models import Chunk
from kb_index.pipeline import dedupe_chunks


def make_chunk(text: str) -> Chunk:
    return Chunk(
        text=text,
        headers=("Refunds",),
        source_file="policies/returns.md",
    )


def test_dedupe_chunks_removes_identical_content_hash():
    first = make_chunk("Same text")
    second = make_chunk("Same text")
    distinct = make_chunk("Other text")

    unique, removed = dedupe_chunks([first, second, distinct])

    assert unique == [first, distinct]
    assert removed == 1
    assert len({chunk.content_hash for chunk in unique}) == len(unique)


def test_dedupe_chunks_keeps_empty_list():
    unique, removed = dedupe_chunks([])

    assert unique == []
    assert removed == 0
