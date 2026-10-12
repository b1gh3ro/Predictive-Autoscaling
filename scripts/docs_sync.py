"""Keep docs/walkthrough/ in step with the code after you edit a file.

What it does, for every "## `path`" section of every walkthrough page:
  1. Matches each chunk's code block, line by line, against the source file.
  2. Where everything matches, rewrites the `### Lines A–B` heading numbers
     (they shift whenever lines are added or removed above them).
  3. Where a code block no longer matches the file, it changes nothing in
     that section and prints the first line that differs. Then you update
     that code block and its explanation by hand, and run it again.

Usage:  uv run python scripts/docs_sync.py [PAGE ...]   (then: uv run pytest -q tests/test_docs_walkthrough.py)
        PAGE = page file names (e.g. 03-cli-and-cluster.md) to limit it to those pages,
        so several people (or agents) can each keep their own pages in sync at once.
"""

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs" / "walkthrough"
SECTION = re.compile(r"^## `([^`]+)`\s*$", re.MULTILINE)
CHUNK = re.compile(r"^### Lines? (\d+)(?:[–-](\d+))?(\b.*)$", re.MULTILINE)   # "Lines A–B" or "Line A"
ANY_HEADING = re.compile(r"^### ", re.MULTILINE)
CODE = re.compile(r"^```[^\n]*\n(.*?)^```\s*$", re.MULTILINE | re.DOTALL)


def sync_section(rel: str, text: str) -> tuple[str, str | None]:
    """Return (section text with corrected headings, problem message or None)."""
    if not (ROOT / rel).exists():
        return text, f"{rel}: the walkthrough has a section for this file, but the file doesn't exist (renamed or deleted?)"
    source = (ROOT / rel).read_text().splitlines()
    pos = 0            # index into `source` where the next chunk's code must start matching
    out, last = [], 0
    for h in CHUNK.finditer(text):
        nxt = ANY_HEADING.search(text, h.end())   # a chunk ends at the next ### heading of any kind
        body_end = nxt.start() if nxt else len(text)
        shown = [ln.rstrip() for blk in CODE.findall(text[h.end():body_end]) for ln in blk.splitlines() if ln.strip()]
        first = None
        for want in shown:
            while pos < len(source) and not source[pos].strip():
                pos += 1   # skip blank source lines: blank lines are ignored everywhere
            if pos >= len(source) or source[pos].rstrip() != want:
                got = source[pos].rstrip() if pos < len(source) else "<end of file>"
                return text, f"{rel}, chunk '{h.group(0)}': docs show {want!r}, code has {got!r} (line {pos + 1})"
            first = pos if first is None else first
            pos += 1
        if first is None:
            continue   # chunk without code: leave its heading alone
        out.append(text[last:h.start()])
        numbers = f"Line {first + 1}" if first + 1 == pos else f"Lines {first + 1}–{pos}"
        out.append(f"### {numbers}{h.group(3)}")
        last = h.end()
    out.append(text[last:])
    rest = [n + 1 for n in range(pos, len(source)) if source[n].strip()]
    if rest:
        return text, f"{rel}: lines {rest[0]}–{rest[-1]} at the end of the file are not in the walkthrough yet"
    return "".join(out), None


def main(pages: list[str]) -> int:
    problems = []
    for md in sorted(DOCS.glob("*.md")):
        if pages and md.name not in pages:
            continue
        text = md.read_text()
        heads = list(SECTION.finditer(text))
        parts, last = [], 0
        for i, h in enumerate(heads):
            end = heads[i + 1].start() if i + 1 < len(heads) else len(text)
            new, problem = sync_section(h.group(1), text[h.end():end])
            parts += [text[last:h.end()], new]
            last = end
            if problem:
                problems.append(problem)
        parts.append(text[last:])
        new_text = "".join(parts)
        if new_text != text:
            md.write_text(new_text)
            print(f"renumbered headings in {md.relative_to(ROOT)}")
    for p in problems:
        print("UPDATE BY HAND:", p)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
