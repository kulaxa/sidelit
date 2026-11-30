"""A workspace's notes: plain Markdown, kept with the workspace in layout.json (so they come back
with it from History), written in the sidebar's notes window (notes_ui.py).

Nothing here imports GTK: what a card says about its notes, ticking a to-do, carrying a list on
to the next line, and which parts of a line the window styles, for either toolkit.
"""
from __future__ import annotations

import re

# "- [ ] text" / "* [x] text", indented or not: (indent and bullet, the mark, the text)
TODO = re.compile(r"^(\s*[-*+]\s+)\[([ xX])\](\s?)(.*)$")
BULLET = re.compile(r"^(\s*)([-*+]|\d+[.)])(\s+)(.*)$")
HEADING = re.compile(r"^(#{1,6})\s+\S")
INLINE = [("bold", re.compile(r"\*\*(?=\S)(.+?)(?<=\S)\*\*|__(?=\S)(.+?)(?<=\S)__")),
          ("italic", re.compile(r"(?<![*\w])\*(?=[^\s*])([^*]+?)(?<=\S)\*(?!\*)|(?<![_\w])_(?=\S)([^_]+?)(?<=\S)_(?![_\w])")),
          ("code", re.compile(r"`[^`]+`")),
          ("link", re.compile(r"https?://\S+"))]


def todos(text: str) -> tuple[int, int]:
    """(open, done) to-dos in `text`."""
    marks = [m.group(2) for m in map(TODO.match, (text or "").splitlines()) if m]
    return sum(1 for x in marks if x == " "), sum(1 for x in marks if x != " ")


def plain(line: str) -> str:
    """A line without its Markdown marks, for a one-line summary."""
    line = line.strip()
    line = re.sub(r"^#{1,6}\s+", "", line)
    line = re.sub(r"^([-*+]|\d+[.)])\s+(\[[ xX]\]\s*)?", "", line)
    return re.sub(r"\*\*|__|`", "", line).strip()


def title(text: str) -> str:
    """The notes' title: their first line, a heading or plain text ("TODO 30.11"); none when
    they start with a list."""
    first = next((x for x in (text or "").splitlines() if x.strip()), "")
    return "" if not first or TODO.match(first) or BULLET.match(first) else plain(first)


def summary(text: str) -> tuple[str, str, str]:
    """What a card shows of its notes: (their title, the line under it, the tooltip). The line
    is the first open to-do and how many more there are; with none open, the first line after
    the title (the title alone when that is all). ("", "", "") for none."""
    lines = (text or "").splitlines()
    if not any(line.strip() for line in lines):
        return "", "", ""
    head = title(text)
    left, done = todos(text)
    if left:
        first = next(plain(m.group(4)) for m in map(TODO.match, lines) if m and m.group(2) == " ")
        line = f"{first or 'to-do'}" + (f"  +{left - 1}" if left > 1 else "")
        tip = f"{left} to do, {done} done" if done else f"{left} to do"
    else:
        rest = [plain(x) for x in lines if plain(x)][1 if head else 0:]
        line = rest[0] if rest else ("" if head else "Notes")
        tip = f"all {done} done" if done else ""
    return head, line, "Notes" + (f": {tip}" if tip else "") + " · click to open"


def toggle(line: str) -> str | None:
    """`line` with its to-do ticked or unticked; None if it is not a to-do."""
    m = TODO.match(line)
    if not m:
        return None
    return f"{m.group(1)}[{' ' if m.group(2) != ' ' else 'x'}]{m.group(3) or ' '}{m.group(4)}"


def box_span(line: str) -> tuple[int, int] | None:
    """Where a to-do's "[ ]" is in `line` (start, end), to tick it by clicking there."""
    m = TODO.match(line)
    return (len(m.group(1)), len(m.group(1)) + 3) if m else None


def continuation(line: str) -> tuple[str, bool] | None:
    """Enter at the end of a list line: (what the next line starts with, whether `line` was
    an empty item, which ends the list instead). None for a line that is not in a list."""
    m = TODO.match(line)
    if m:
        return f"{m.group(1)}[ ] ", not m.group(4).strip()
    m = BULLET.match(line)
    if m:
        bullet = m.group(2)
        if bullet[0].isdigit():
            bullet = f"{int(bullet[:-1]) + 1}{bullet[-1]}"
        return f"{m.group(1)}{bullet}{m.group(3)}", not m.group(4).strip()
    if re.match(r"^\s*([-*+]|\d+[.)])\s*$", line):  # ("- " with nothing after it)
        return "", True
    return None


def spans(line: str) -> list[tuple[int, int, str]]:
    """The parts of a line the notes window styles: (start, end, tag), offsets in characters.
    Tags: h1…h3 (a heading, from its '#'), bullet, box, done (a ticked to-do's text), bold,
    italic, code, link."""
    out = []
    m = HEADING.match(line)
    if m:
        return [(0, len(line), f"h{min(len(m.group(1)), 3)}")]
    m = TODO.match(line)
    if m:
        start = len(m.group(1))
        out.append((start, start + 3, "box"))
        if m.group(2) != " ":
            out.append((start + 3, len(line), "done"))
    else:
        b = BULLET.match(line)
        if b:
            out.append((len(b.group(1)), len(b.group(1)) + len(b.group(2)), "bullet"))
    for tag, rx in INLINE:
        out.extend((x.start(), x.end(), tag) for x in rx.finditer(line))
    return out
