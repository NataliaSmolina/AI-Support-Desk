import pytest
from kb_index.loader import LocalDirectoryLoader
from kb_index.models import Document


def test_load_reads_markdown_files_recursively(tmp_path):
    (tmp_path / "a.md").write_text("# A\ntext a", encoding="utf-8")
    nested = tmp_path / "nested"
    nested.mkdir()
    (nested / "b.md").write_text("# B\ntext b", encoding="utf-8")
    (tmp_path / "ignored.txt").write_text("not markdown", encoding="utf-8")

    documents = LocalDirectoryLoader(str(tmp_path)).load()

    assert len(documents) == 2
    assert all(isinstance(doc, Document) for doc in documents)
    assert {doc.content for doc in documents} == {"# A\ntext a", "# B\ntext b"}
    assert {doc.source_file for doc in documents} == {"a.md", "nested/b.md"}
    assert {doc.visibility for doc in documents} == {"internal"}


def test_visibility_is_inherited_and_overridden(tmp_path):
    (tmp_path / ".visibility").write_text("internal", encoding="utf-8")
    faq = tmp_path / "faq"
    faq.mkdir()
    (faq / ".visibility").write_text("Public", encoding="utf-8")
    (faq / "a.md").write_text("# A", encoding="utf-8")

    nested = faq / "internal"
    nested.mkdir()
    (nested / ".visibility").write_text("Internal", encoding="utf-8")
    (nested / "b.md").write_text("# B", encoding="utf-8")

    documents = LocalDirectoryLoader(str(tmp_path)).load()
    visibility = {doc.source_file: doc.visibility for doc in documents}

    assert visibility == {
        "faq/a.md": "public",
        "faq/internal/b.md": "internal",
    }


def test_empty_visibility_marker_is_rejected(tmp_path):
    (tmp_path / ".visibility").write_text("  ", encoding="utf-8")
    (tmp_path / "a.md").write_text("# A", encoding="utf-8")

    with pytest.raises(ValueError, match="Пустой маркер visibility"):
        LocalDirectoryLoader(str(tmp_path)).load()


def test_multiline_visibility_marker_is_rejected(tmp_path):
    (tmp_path / ".visibility").write_text("public\ninternal", encoding="utf-8")
    (tmp_path / "a.md").write_text("# A", encoding="utf-8")

    with pytest.raises(ValueError, match="одной строкой"):
        LocalDirectoryLoader(str(tmp_path)).load()


def test_source_file_does_not_depend_on_absolute_or_relative_root(tmp_path, monkeypatch):
    root = tmp_path / "kb"
    nested = root / "policies"
    nested.mkdir(parents=True)
    (nested / "returns.md").write_text("# Returns\ntext", encoding="utf-8")

    absolute = LocalDirectoryLoader(str(root)).load()[0].source_file

    monkeypatch.chdir(tmp_path)
    relative = LocalDirectoryLoader("kb").load()[0].source_file

    assert absolute == relative == "policies/returns.md"


def test_init_raises_for_missing_directory(tmp_path):
    with pytest.raises(ValueError, match="Directory not found"):
        LocalDirectoryLoader(str(tmp_path / "does_not_exist"))


def test_source_returns_directory_path(tmp_path):
    assert LocalDirectoryLoader(str(tmp_path)).source() == str(tmp_path)