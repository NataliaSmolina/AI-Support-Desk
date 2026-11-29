from dataclasses import dataclass


@dataclass(frozen=True)
class ChunkingConfig:
    max_tokens: int

    def __post_init__(self) -> None:
        if self.max_tokens < 1:
            raise ValueError("max_tokens must be positive")


@dataclass(frozen=True)
class ChunkPiece:
    text: str
    separator: str
