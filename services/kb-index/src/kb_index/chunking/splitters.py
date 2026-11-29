import re

from .token_budget import TokenBudget

SENTENCE_SPLIT = re.compile(r'(?<=[.!?…])\s+')


def split_sentences(text: str) -> list[str]:
    return [
        sentence.strip()
        for sentence in SENTENCE_SPLIT.split(text)
        if sentence.strip()
    ]


def split_table(
    budget: TokenBudget,
    headers: tuple[str, ...],
    block: str,
) -> list[str]:
    lines = block.splitlines()
    header_lines = lines[:2]
    rows = lines[2:]

    header_text = "\n".join(header_lines)
    if not budget.fits(headers, header_text):
        return budget.hard_split(headers, block)

    chunks: list[str] = []
    current = list(header_lines)

    for row in rows:
        candidate = "\n".join(current + [row])
        if budget.fits(headers, candidate):
            current.append(row)
            continue

        if len(current) > len(header_lines):
            chunks.append("\n".join(current))

        row_with_header = "\n".join(header_lines + [row])
        if budget.fits(headers, row_with_header):
            current = list(header_lines) + [row]
        else:
            chunks.extend(budget.hard_split(headers, row_with_header))
            current = list(header_lines)

    if len(current) > len(header_lines):
        chunks.append("\n".join(current))

    return chunks or [block]


def split_code_block(
    budget: TokenBudget,
    headers: tuple[str, ...],
    block: str,
) -> list[str]:
    lines = block.splitlines()
    opening = lines[0]
    closing = (
        lines[-1]
        if len(lines) > 1 and lines[-1].strip().startswith("```")
        else None
    )
    body = lines[1:-1] if closing else lines[1:]

    chunks: list[str] = []
    current = [opening]

    for line in body:
        candidate_lines = current + [line]
        if closing:
            candidate_lines.append(closing)

        if budget.fits(headers, "\n".join(candidate_lines)):
            current.append(line)
            continue

        if len(current) > 1:
            chunk_lines = current + ([closing] if closing else [])
            chunks.append("\n".join(chunk_lines))

        current = [opening]
        single_line = [opening, line]
        if closing:
            single_line.append(closing)

        if budget.fits(headers, "\n".join(single_line)):
            current.append(line)
        else:
            # Очень длинная строка кода: сохраняем fences, но режем строку.
            chunks.extend(
                budget.hard_split(headers, "\n".join(single_line))
            )
            current = [opening]

    if len(current) > 1:
        chunk_lines = current + ([closing] if closing else [])
        chunks.append("\n".join(chunk_lines))

    return chunks or budget.hard_split(headers, block)
