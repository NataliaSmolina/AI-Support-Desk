from typing import Protocol

from ..models import Chunk, Document
from ..tokenization import TokenCounter
from .config import ChunkingConfig, ChunkPiece
from .markdown_blocks import (
    Section,
    is_code_block,
    is_table,
    split_blocks,
    split_sections,
)
from .splitters import split_code_block, split_sentences, split_table
from .token_budget import TokenBudget


class Chunker(Protocol):
    def chunk(self, doc: Document) -> list[Chunk]:
        """Разбивает документ на смысловые чанки."""

    def embedding_text(self, chunk: Chunk) -> str:
        """Возвращает текст чанка для эмбеддинга."""


class MarkdownHeaderChunker:
    def __init__(self, tokenizer: TokenCounter, max_tokens: int):
        self.config = ChunkingConfig(max_tokens=max_tokens)
        self.budget = TokenBudget(tokenizer, self.config)
        self.tokenizer = tokenizer
        self.max_tokens = max_tokens

    def chunk(self, doc: Document) -> list[Chunk]:
        """
        Splits Markdown by headers, then limits each section by token count.
        Large sections are split by paragraphs, sentences and token boundaries.
        Headers are preserved in the chunk metadata and in embedding_text.
        """
        chunks: list[Chunk] = []

        for section in split_sections(doc.content):
            text = section.text.strip()
            if not text:
                continue

            for piece in self._split_section(section, text):
                chunks.append(
                    Chunk(
                        text=piece,
                        headers=section.headers,
                        source_file=doc.source_file,
                        visibility=doc.visibility,
                    )
                )

        return chunks

    def embedding_text(self, chunk: Chunk) -> str:
        return self.budget.embedding_text(chunk.headers, chunk.text)

    def _split_section(self, section: Section, text: str) -> list[str]:
        if self.budget.fits(section.headers, text):
            return [text]

        pieces: list[ChunkPiece] = []
        for block in split_blocks(text):
            block_pieces = self._split_block(section.headers, block)
            structured = is_table(block) or is_code_block(block)

            for index, piece in enumerate(block_pieces):
                if not pieces:
                    separator = ""
                elif index == 0 or structured:
                    separator = "\n\n"
                else:
                    separator = " "
                pieces.append(ChunkPiece(text=piece, separator=separator))

        return self.budget.pack(section.headers, pieces)

    def _split_block(
        self,
        headers: tuple[str, ...],
        block: str,
    ) -> list[str]:
        if self.budget.fits(headers, block):
            return [block]

        if is_table(block):
            return split_table(self.budget, headers, block)

        if is_code_block(block):
            return split_code_block(self.budget, headers, block)

        sentences = split_sentences(block)
        if len(sentences) <= 1:
            return self.budget.hard_split(headers, block)

        pieces: list[str] = []
        for sentence in sentences:
            if self.budget.fits(headers, sentence):
                pieces.append(sentence)
            else:
                pieces.extend(self.budget.hard_split(headers, sentence))

        return pieces
