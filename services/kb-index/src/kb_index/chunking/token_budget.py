from ..models import Chunk
from ..tokenization import TokenCounter
from .config import ChunkingConfig, ChunkPiece


class TokenBudget:
    def __init__(self, tokenizer: TokenCounter, config: ChunkingConfig):
        self.tokenizer = tokenizer
        self.config = config

    def fits(self, headers: tuple[str, ...], text: str) -> bool:
        embedding_text = Chunk(text=text, headers=headers).embedding_text
        return self.tokenizer.count(embedding_text) <= self.config.max_tokens

    def pack(
        self,
        headers: tuple[str, ...],
        pieces: list[ChunkPiece],
    ) -> list[str]:
        chunks: list[str] = []
        current = ""

        for piece in pieces:
            if not current:
                current = piece.text
                continue

            candidate = current + piece.separator + piece.text
            if self.fits(headers, candidate):
                current = candidate
            else:
                chunks.append(current)
                current = piece.text

        if current:
            chunks.append(current)

        return chunks

    def hard_split(self, headers: tuple[str, ...], text: str) -> list[str]:
        """Режет текст по максимальному префиксу, помещающемуся в лимит."""
        pieces: list[str] = []
        remaining = text.strip()

        while remaining:
            if self.fits(headers, remaining):
                pieces.append(remaining)
                break

            low, high = 0, len(remaining)
            while low < high:
                middle = (low + high + 1) // 2
                if self.fits(headers, remaining[:middle]):
                    low = middle
                else:
                    high = middle - 1

            if low <= 0:
                raise ValueError(
                    "Заголовки и служебные токены не помещаются в max_tokens"
                )

            cut = low
            whitespace = remaining.rfind(" ", 0, cut + 1)
            if whitespace > 0 and whitespace >= cut // 2:
                cut = whitespace

            piece = remaining[:cut].strip()
            if not piece:
                piece = remaining[:cut]

            pieces.append(piece)
            remaining = remaining[cut:].strip()

        return pieces
