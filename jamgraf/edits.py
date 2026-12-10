"""Pure text-edit planners.

Each planner takes the current text and returns a `(start, end, insert)` splice
(replace text[start:end] with `insert`) — or raises ValueError with an
actionable message. Both the live CRDT path (collab.apply_edit → surgical
delete+insert) and the headless DB fallback (string splice) use these, so their
behavior is identical.
"""
from __future__ import annotations

import re

_HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")


def _require_unique(text: str, needle: str) -> int:
    if not needle:
        raise ValueError("empty anchor text")
    idx = text.find(needle)
    if idx == -1:
        raise ValueError("text not found in the page")
    if text.find(needle, idx + len(needle)) != -1:
        raise ValueError("text is not unique — include more surrounding context")
    return idx


def plan_edit(text: str, old: str, new: str) -> tuple[int, int, str]:
    idx = _require_unique(text, old)
    return (idx, idx + len(old), new)


def plan_remove(text: str, snippet: str) -> tuple[int, int, str]:
    idx = _require_unique(text, snippet)
    return (idx, idx + len(snippet), "")


def plan_prepend(text: str, new: str) -> tuple[int, int, str]:
    return (0, 0, new if new.endswith("\n") else new + "\n")


def plan_insert(text: str, new: str, *, after: str | None = None,
                before: str | None = None, position: int | None = None
                ) -> tuple[int, int, str]:
    if position is not None:
        pos = max(0, min(int(position), len(text)))
    elif after is not None:
        pos = _require_unique(text, after) + len(after)
    elif before is not None:
        pos = _require_unique(text, before)
    else:
        pos = len(text)  # plain append
    return (pos, pos, new)


def section_span(text: str, heading: str) -> tuple[int, int] | None:
    """Char range covering a section: from its heading line through just before
    the next heading of the same-or-higher level (or end of doc). None if the
    heading isn't found exactly once."""
    lines = text.split("\n")
    hits = [(i, len(m.group(1))) for i, ln in enumerate(lines)
            if (m := _HEADING.match(ln)) and m.group(2).strip() == heading.strip()]
    if len(hits) != 1:
        return None
    start_line, level = hits[0]
    end_line = len(lines)
    for j in range(start_line + 1, len(lines)):
        m = _HEADING.match(lines[j])
        if m and len(m.group(1)) <= level:
            end_line = j
            break
    start = sum(len(lines[k]) + 1 for k in range(start_line))
    end = min(sum(len(lines[k]) + 1 for k in range(end_line)), len(text))
    return (start, end)


def plan_replace_section(text: str, heading: str, new_markdown: str
                         ) -> tuple[int, int, str]:
    span = section_span(text, heading)
    if span is None:
        raise ValueError("heading not found, or not unique, in the page")
    start, end = span
    body = new_markdown.rstrip("\n") + "\n"
    if end < len(text):
        body += "\n"  # keep a blank line before the following section
    return (start, end, body)


# --- table cells (the view-mode pencil; issue #78) ----------------------------
#
# A cell boundary is a pipe that is not escaped. `\|` is how GFM puts a pipe
# *inside* a cell -- it is the separator in `[[Bull Kade\|Sheriff "Bull" Kade]]`
# -- and splitting on it cut that link in two and shifted every later column,
# so editing one cell wrote into its neighbour. The rule is the one OUR
# renderer applies (markdown-it's escapedSplit): a pipe right after a backslash
# is escaped, whatever came before that backslash. GFM's parity rule would be
# more principled, but the editor has to agree with the page as it is drawn --
# disagreeing is exactly the wrong-column bug. `test_table_cell_edit` pins the
# two together.
_CELL_BOUNDARY = re.compile(r"(?<!\\)\|")


def table_rev(lines: list[str]) -> str:
    """A table's identity: a hash of its source. Stamped on the rendered table,
    so an edit can prove it is about the table the person was looking at."""
    import hashlib
    return hashlib.sha1("\n".join(lines).encode()).hexdigest()[:16]


def md_tables(markdown: str) -> list[dict]:
    """The top-level tables markdown-it itself finds: [{line, end, rows, rev}].

    Parsed, not pattern-matched, so a "table" inside a code fence is not one and
    the line numbers are the renderer's own. Only top-level tables: one inside a
    blockquote or list carries a prefix on every line that isn't cell content,
    so it is left uneditable rather than edited wrongly.
    """
    from . import render
    lines = markdown.split("\n")
    out, cur = [], None
    for tok in render._md.parse(markdown):
        if tok.type == "table_open":
            cur = ({"line": tok.map[0], "end": tok.map[1], "rows": []}
                   if tok.level == 0 and tok.map else None)
        elif tok.type == "tr_open" and cur is not None and tok.map:
            cur["rows"].append(tok.map[0])
        elif tok.type == "table_close":
            if cur is not None:
                cur["rev"] = table_rev(lines[cur["line"]:cur["end"]])
                out.append(cur)
            cur = None
    return out


_STALE = ("This table changed since the page was shown, so the cell can't be "
          "matched safely. Reload the page to edit it; nothing was saved.")


def _find_table(markdown: str, line: int, rev: str) -> dict:
    """The table the pencil was drawn on: by its line, or -- if rows were added
    above it since -- by its unchanged text, when exactly one table has it."""
    tables = md_tables(markdown)
    for t in tables:
        if t["line"] == line and t["rev"] == rev:
            return t
    same = [t for t in tables if t["rev"] == rev]
    if len(same) == 1:
        return same[0]
    raise ValueError(_STALE)


def _cell_spans(line: str) -> list[tuple[int, int]]:
    """(start, end) of each cell's raw text within its source line."""
    bounds = [m.start() for m in _CELL_BOUNDARY.finditer(line)]
    lead = len(line) - len(line.lstrip())
    edges = [lead - 1] if not (bounds and bounds[0] == lead) else []
    edges += bounds
    tail = len(line.rstrip())
    if not (bounds and bounds[-1] == tail - 1):
        edges.append(tail)
    return [(a + 1, b) for a, b in zip(edges, edges[1:])]


def _locate_cell(markdown: str, line: int, rev: str, row: int, col: int
                 ) -> tuple[list[str], int, tuple[int, int], dict]:
    lines = markdown.split("\n")
    table = _find_table(markdown, line, rev)
    if not (0 <= row < len(table["rows"])):
        raise ValueError("row out of range")
    li = table["rows"][row]
    spans = _cell_spans(lines[li])
    if not (0 <= col < len(spans)):
        raise ValueError("That cell has no text in the page source to edit "
                         "(the row is shorter than its header).")
    return lines, li, spans[col], table


def _cell_text(source: str) -> str:
    """A cell's markdown as a person types it: the pipe unescaped.

    `set_table_cell` escapes every pipe again on the way back, and every pipe in
    a cell's source is escaped (an unescaped one would be a boundary), so
    get -> set with nothing changed is a fixed point -- backslashes included."""
    return source.strip().replace("\\|", "|")


def _escape_cell(value: str) -> str:
    return value.replace("\n", " ").strip().replace("|", "\\|")


def get_table_cell(markdown: str, line: int, rev: str, row: int, col: int) -> str:
    """The markdown source of one cell, for an editor to start from.

    The inline editor used to start from the cell's *rendered text*, so saving
    replaced `**[[Bull Kade\\|Sheriff "Bull" Kade]]**` with the words a reader
    sees -- link and bold gone, and while labels were double-escaped at render,
    a literal `&quot;` written into the source (issue #78)."""
    lines, li, (a, b), _ = _locate_cell(markdown, line, rev, row, col)
    return _cell_text(lines[li][a:b])


def set_table_cell(markdown: str, line: int, rev: str, row: int, col: int,
                   value: str, expect: str) -> tuple[str, str]:
    """Replace one cell's text; returns (new markdown, the table's new rev).

    Only that cell's text changes: the rest of the row -- other cells, spacing,
    outer pipes or their absence -- is left byte for byte. ``expect`` is the
    cell as the editor was given it; if it differs now, the cell changed
    underneath the editor and the write is refused.

    A save that already landed (its response lost, the same request sent
    again) finds the table carrying exactly what it would write, under a rev
    that undoing it reproduces -- and succeeds as the no-op it is, rather than
    reporting a conflict about the person's own edit.
    """
    try:
        lines, li, (a, b), table = _locate_cell(markdown, line, rev, row, col)
    except ValueError:
        done = _already_applied(markdown, line, rev, row, col, value, expect)
        if done is None:
            raise
        return markdown, done
    if _cell_text(lines[li][a:b]) != expect:
        raise ValueError("This cell changed since you opened it. Reload the "
                         "page to see the current text; nothing was saved.")
    if _cell_text(lines[li][a:b]) == _cell_text(_escape_cell(value)):
        return markdown, table["rev"]
    lines[li] = _splice(lines[li], a, b, value)
    out = "\n".join(lines)
    moved = [t for t in md_tables(out) if t["line"] == table["line"]]
    return out, (moved[0]["rev"] if moved else "")


def _splice(line: str, a: int, b: int, value: str) -> str:
    """``line`` with the cell text at [a, b) replaced, its padding kept."""
    src = line[a:b]
    body = src.strip()
    if body:
        i = src.index(body)
        lead, trail = src[:i], src[i + len(body):]
    else:
        lead = " " if a > 0 else ""
        trail = " " if b < len(line) else ""
    return line[:a] + lead + _escape_cell(value) + trail + line[b:]


def _already_applied(markdown: str, line: int, rev: str, row: int, col: int,
                     value: str, expect: str) -> str | None:
    """The table's rev if this exact edit is already in the page, else None."""
    lines = markdown.split("\n")
    for t in md_tables(markdown):
        if t["line"] != line or not (0 <= row < len(t["rows"])):
            continue
        li = t["rows"][row]
        spans = _cell_spans(lines[li])
        if not (0 <= col < len(spans)):
            return None
        a, b = spans[col]
        if _cell_text(lines[li][a:b]) != _cell_text(_escape_cell(value)):
            return None
        undone = lines[:]
        undone[li] = _splice(lines[li], a, b, expect)
        if table_rev(undone[t["line"]:t["end"]]) == rev:
            return t["rev"]
    return None


def make_planner(b: dict):
    """Build a planner from a JSON op description (op + args). None if unknown."""
    op = b.get("op")
    if op == "edit":
        return lambda s: plan_edit(s, b["old"], b["new"])
    if op == "remove":
        return lambda s: plan_remove(s, b["text"])
    if op == "prepend":
        return lambda s: plan_prepend(s, b["text"])
    if op == "insert":
        return lambda s: plan_insert(s, b["text"], after=b.get("after"),
                                     before=b.get("before"), position=b.get("position"))
    if op == "replace_section":
        return lambda s: plan_replace_section(s, b["heading"], b["markdown"])
    return None


def apply_to_string(text: str, planner) -> str:
    """Apply a planner to a plain string (headless fallback)."""
    start, end, insert = planner(text)
    return text[:start] + insert + text[end:]
