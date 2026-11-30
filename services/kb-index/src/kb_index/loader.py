from pathlib import Path
from typing import Protocol

from .models import Document


VISIBILITY_MARKER = ".visibility"
DEFAULT_VISIBILITY = "internal"


class Loader(Protocol):
    def source(self) -> str:
        """Возвращает человекочитаемое описание источника документов."""

    def load(self) -> list[Document]:
        """Загружает документы из источника."""


class LocalDirectoryLoader:
    def __init__(self, directory: str):
        self._directory = Path(directory)
        if not self._directory.exists() or not self._directory.is_dir():
            raise ValueError(f"Directory not found: {directory}")
        self._visibility_cache: dict[Path, str] = {}

    def source(self) -> str:
        return str(self._directory)

    def load(self) -> list[Document]:
        """Читает Markdown и сохраняет путь относительно корня KB."""
        documents = []
        for file_path in self._directory.rglob("*.md"):
            with open(file_path, 'r', encoding='utf-8') as f:
                content = f.read()
            source_file = file_path.relative_to(self._directory).as_posix()
            visibility = self._resolve_visibility(file_path.parent)
            documents.append(
                Document(
                    source_file=source_file,
                    content=content,
                    visibility=visibility,
                )
            )
        return documents

    def _resolve_visibility(self, directory: Path) -> str:
        if directory in self._visibility_cache:
            return self._visibility_cache[directory]

        current = directory
        while True:
            marker = current / VISIBILITY_MARKER
            if marker.is_file():
                visibility = self._read_visibility(marker)
                self._visibility_cache[directory] = visibility
                return visibility

            if current == self._directory:
                break
            if current == current.parent:
                break
            current = current.parent

        self._visibility_cache[directory] = DEFAULT_VISIBILITY
        return DEFAULT_VISIBILITY

    @staticmethod
    def _read_visibility(marker: Path) -> str:
        value = marker.read_text(encoding="utf-8").strip().casefold()
        if not value:
            raise ValueError(f"Пустой маркер visibility: {marker}")
        if "\n" in value or "\r" in value:
            raise ValueError(f"Маркер visibility должен быть одной строкой: {marker}")
        if len(value) > 64:
            raise ValueError(f"Слишком длинное значение visibility: {marker}")
        return value
