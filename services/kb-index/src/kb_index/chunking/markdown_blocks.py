import re
from dataclasses import dataclass


HEADER_REGEX = re.compile(r'^(#{1,6})\s+(.*)$')


@dataclass(frozen=True)
class Section:
    headers: tuple[str, ...]
    text: str


def is_fence(line: str) -> bool:
    return line.strip().startswith("```")


def is_code_block(block: str) -> bool:
    return block.lstrip().startswith("```")


def is_table(block: str) -> bool:
    lines = [line for line in block.splitlines() if line.strip()]
    return (
        len(lines) >= 2
        and all(line.lstrip().startswith("|") for line in lines)
    )


def split_sections(content: str) -> list[Section]:
    """Делит Markdown на разделы по заголовкам, не трогая fenced blocks."""
    sections: list[Section] = []
    current_headers: dict[int, str] = {}
    current_text_lines: list[str] = []
    in_code_block = False

    def flush_section() -> None:
        text = "\n".join(current_text_lines).strip()
        if text:
            hierarchy = tuple(
                current_headers[level]
                for level in sorted(current_headers)
            )
            sections.append(Section(headers=hierarchy, text=text))
        current_text_lines.clear()

    for line in content.split("\n"):
        if is_fence(line):
            in_code_block = not in_code_block
            current_text_lines.append(line)
            continue

        if in_code_block:
            current_text_lines.append(line)
            continue

        match = HEADER_REGEX.match(line.strip())
        if match:
            flush_section()

            level = len(match.group(1))
            title = match.group(2).strip()

            for key in [key for key in current_headers if key >= level]:
                del current_headers[key]

            current_headers[level] = title
        else:
            current_text_lines.append(line)

    flush_section()
    return sections


def split_blocks(text: str) -> list[str]:
    """Делит текст на абзацы, не разрывая fenced code blocks."""
    blocks: list[str] = []
    current_lines: list[str] = []
    in_code_block = False

    for line in text.split("\n"):
        if is_fence(line):
            in_code_block = not in_code_block
            current_lines.append(line)
            continue

        if not in_code_block and not line.strip():
            if current_lines:
                blocks.append("\n".join(current_lines).strip())
                current_lines.clear()
        else:
            current_lines.append(line)

    if current_lines:
        blocks.append("\n".join(current_lines).strip())

    return [block for block in blocks if block]
