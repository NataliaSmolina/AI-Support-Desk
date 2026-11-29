from ..tokenization import TokenCounter
from .config import ChunkingConfig, ChunkPiece


class TokenBudget:
    def __init__(self, tokenizer: TokenCounter, config: ChunkingConfig):
        self.tokenizer = tokenizer
        self.config = config

    def _header_prefix(self, headers: tuple[str, ...]) -> str:
        if not headers:
            return ""

        header_budget = max(
            0,
            self.config.max_tokens - max(1, self.config.max_tokens // 4),
        )
        candidates = [headers, headers[-2:], headers[-1:]]

        for candidate in candidates:
            prefix = " → ".join(candidate)
            if self.tokenizer.count(prefix) <= header_budget:
                return prefix

        return self._truncate_prefix(" → ".join(headers[-1:]), header_budget)

    def _truncate_prefix(self, prefix: str, budget: int) -> str:
        words = prefix.split()
        if not words:
            return ""

        low, high = 0, len(words)
        while low < high:
            middle = (low + high + 1) // 2
            candidate = " ".join(words[-middle:])
            if self.tokenizer.count(candidate) <= budget:
                low = middle
            else:
                high = middle - 1

        return " ".join(words[-low:]) if low else ""

    def embedding_text(self, headers: tuple[str, ...], text: str) -> str:
        prefix = self._header_prefix(headers)
        if not prefix:
            return text
        return prefix + "\n\n" + text

    def fits(self, headers: tuple[str, ...], text: str) -> bool:
        embedding_text = self.embedding_text(headers, text)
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
