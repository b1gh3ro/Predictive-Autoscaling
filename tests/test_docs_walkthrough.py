"""The walkthrough in docs/walkthrough/ must cover every line of code, in order.

Each source file has a section in some docs/walkthrough/*.md, headed exactly
`## path/to/file` (path in backticks). Inside that section, the code blocks,
read top to bottom and ignoring blank lines, must reproduce the file's
non-blank lines exactly. So no line can be skipped, reordered or paraphrased.

When you change code, this test fails until the walkthrough is updated, which
keeps the documentation from silently going stale.
"""

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs" / "walkthrough"

# Every file that holds code or configuration we wrote.
DOCUMENTED = sorted(
    [p for p in (ROOT / "src").rglob("*.py") if p.stat().st_size > 0]
    + list((ROOT / "scripts").rglob("*.py"))
    + list((ROOT / "tests").glob("*.py"))
    + [ROOT / "configs" / "base.yaml", ROOT / "pyproject.toml"]
)

_SECTION = re.compile(r"^## `([^`]+)`\s*$", re.MULTILINE)
_CODE = re.compile(r"^```[^\n]*\n(.*?)^```\s*$", re.MULTILINE | re.DOTALL)


def _sections() -> dict[str, str]:
    """{relative path: markdown text of its section} across all walkthrough files."""
    out: dict[str, str] = {}
    for md in sorted(DOCS.glob("*.md")):
        text = md.read_text()
        heads = list(_SECTION.finditer(text))
        for i, h in enumerate(heads):
            end = heads[i + 1].start() if i + 1 < len(heads) else len(text)
            assert h.group(1) not in out, f"{h.group(1)} documented twice"
            out[h.group(1)] = text[h.end():end]
    return out


def _nonblank(lines) -> list[str]:
    return [line.rstrip() for line in lines if line.strip()]


@pytest.mark.parametrize("path", DOCUMENTED, ids=lambda p: str(p.relative_to(ROOT)))
def test_every_line_is_walked_through(path):
    rel = str(path.relative_to(ROOT))
    sections = _sections()
    assert rel in sections, f"no section '## `{rel}`' in docs/walkthrough/*.md"
    documented = _nonblank(line for block in _CODE.findall(sections[rel]) for line in block.splitlines())
    source = _nonblank(path.read_text().splitlines())
    # strict=False: stop at the shorter list; a length mismatch is reported just below.
    for i, (want, got) in enumerate(zip(source, documented, strict=False)):
        assert want == got, f"{rel}: walkthrough differs at non-blank line {i + 1}:\n  code: {want!r}\n  docs: {got!r}"
    assert len(documented) == len(source), (
        f"{rel}: code has {len(source)} non-blank lines, walkthrough shows {len(documented)}")


# "### Lines A–B: title" or "### Line A: title", then the chunk body up to the next ### heading.
_CHUNK = re.compile(r"^### Lines? (\d+)(?:[–-](\d+))?\b.*?\n(.*?)(?=^### |\Z)", re.MULTILINE | re.DOTALL)


@pytest.mark.parametrize("path", DOCUMENTED, ids=lambda p: str(p.relative_to(ROOT)))
def test_line_numbers_in_headings_are_right(path):
    """Each '### Lines A–B' (or '### Line A') heading must label exactly the code shown under it,
    so the numbers can be used to find the lines in an editor."""
    rel = str(path.relative_to(ROOT))
    source = path.read_text().splitlines()
    sections = _sections()
    assert rel in sections, f"no section '## `{rel}`' in docs/walkthrough/*.md"
    for m in _CHUNK.finditer(sections[rel]):
        a = int(m.group(1))
        b = int(m.group(2) or a)
        shown = _nonblank(line for block in _CODE.findall(m.group(3)) for line in block.splitlines())
        assert shown == _nonblank(source[a - 1:b]), f"{rel}: heading 'Lines {a}–{b}' doesn't match its code block"
