"""The inline table-cell editor must not rewrite what it didn't touch (issue #78).

Two bugs wrote into the stored markdown, and the issue's row hits both:

* the editor started from the cell's *rendered text*, so saving it -- even
  unchanged -- replaced a wikilink and its formatting with the words on screen
  (and, while labels were double-escaped at render, with a literal `&quot;`);
* the row was split on every pipe, including the escaped `\\|` GFM uses for a
  pipe *inside* a cell, so editing any cell of the row cut the link in two and
  wrote into the wrong column.

A cell is identified by its table's source line and a hash of the table's
text, both stamped on the rendered table, so a pencil can only ever edit the
table it sits on -- or refuse.
"""
import json
import pathlib
import re
import shutil
import subprocess

import pytest
from fastapi.testclient import TestClient

from jamgraf import edits, rag, render, store
from jamgraf.api import app

ROW = '| XXX | **[[Bull Kade\\|Sheriff "Bull" Kade]]**, 45 | chief | *The First Blood* |'
MD = "### Bandits (8)\n\n| Id | Who | Role | Book |\n|---|---|---|---|\n" + ROW + "\n"
CELL = '**[[Bull Kade|Sheriff "Bull" Kade]]**, 45'


def _t(md):
    [t] = edits.md_tables(md)
    return t["line"], t["rev"]


def _get(md, row, col):
    return edits.get_table_cell(md, *_t(md), row, col)


def _set(md, row, col, value, old=None):
    old = _get(md, row, col) if old is None else old
    return edits.set_table_cell(md, *_t(md), row, col, value, old)[0]


# --- the markdown side --------------------------------------------------------

def test_an_escaped_pipe_is_not_a_cell_boundary():
    out = _set(MD, 1, 2, "boss")
    assert ROW.replace("| chief |", "| boss |") in out, "edit landed in the wrong column"


def test_the_editor_is_handed_markdown_not_rendered_text():
    assert _get(MD, 1, 1) == CELL


ODD = ("| a | b | c |\n|---|---|---|\n"
       "foo   |  a\\\\|b  | c\n"          # no outer pipes, odd spacing, `\\|`
       "|x|y\\||z|\n")                     # no padding, a cell ending in `\|`


@pytest.mark.parametrize("md", [MD, ODD])
def test_opening_and_saving_any_cell_unchanged_changes_nothing(md):
    t = edits.md_tables(md)[0]
    for row in range(len(t["rows"])):
        for col in range(3):
            assert _set(md, row, col, _get(md, row, col)) == md, (row, col)


def test_editing_one_cell_leaves_the_rest_of_its_row_byte_for_byte():
    out = _set(ODD, 1, 2, "C")
    assert out.split("\n")[2] == "foo   |  a\\\\|b  | C"
    out = _set(ODD, 2, 0, "X")
    assert out.split("\n")[3] == "|X|y\\||z|"


def test_backslashes_before_a_pipe_survive_a_round_trip():
    assert _get(ODD, 1, 1) == "a\\|b"
    assert _set(ODD, 1, 1, "a\\|b!").split("\n")[2] == "foo   |  a\\\\|b!  | c"


def test_a_typed_pipe_is_escaped():
    assert "| [[A\\|b]] |" in _set(MD, 1, 2, "[[A|b]]")


@pytest.mark.parametrize("row", [
    "| x \\\\| y | z |",       # the backslash before the pipe is itself escaped
    "| a\\|b | c |",
    "| a | b \\|",
    "a | b",
])
def test_the_editor_splits_rows_exactly_as_the_page_draws_them(row):
    """Our renderer's rule, not GFM's parity rule: an editor that splits a row
    differently from the page edits a different cell than the one shown."""
    md = "| h1 | h2 |\n|---|---|\n" + row + "\n"
    drawn = render._md.render(md).split("<tbody>")[1].count("<td")
    t = edits.md_tables(md)[0]
    assert len(edits._cell_spans(md.split("\n")[t["rows"][1]])) == drawn


def test_a_cell_that_changed_underneath_the_editor_is_refused():
    with pytest.raises(ValueError, match="changed since you opened it"):
        _set(MD, 1, 2, "boss", old="captain")


def test_a_table_that_changed_shape_is_refused_even_if_the_cell_matches():
    """A row added above: the cell now at (1, 2) may well read "chief" too."""
    line, rev = _t(MD)
    grown = MD.replace("|---|---|---|---|\n", "|---|---|---|---|\n| new | x | chief | y |\n")
    with pytest.raises(ValueError, match="table changed"):
        edits.set_table_cell(grown, line, rev, 1, 2, "boss", "chief")
    with pytest.raises(ValueError, match="table changed"):
        edits.get_table_cell(grown, line, rev, 1, 2)


def test_a_table_moved_by_text_above_it_is_still_found():
    line, rev = _t(MD)
    moved = "a new paragraph\n\n" + MD
    out, _ = edits.set_table_cell(moved, line, rev, 1, 2, "boss", "chief")
    assert "| boss |" in out and out.startswith("a new paragraph")


def test_two_identical_tables_and_a_move_is_too_ambiguous():
    line, rev = _t(MD)
    twice = "moved\n\n" + MD + "\n" + MD
    with pytest.raises(ValueError, match="table changed"):
        edits.set_table_cell(twice, line, rev, 1, 2, "boss", "chief")


def test_a_save_that_already_landed_succeeds_again_as_a_no_op():
    line, rev = _t(MD)
    once, new_rev = edits.set_table_cell(MD, line, rev, 1, 2, "boss", "chief")
    again, again_rev = edits.set_table_cell(once, line, rev, 1, 2, "boss", "chief")
    assert again == once and again_rev == new_rev


def test_tables_in_code_or_quotes_are_not_editable():
    md = "```\n| a | b |\n|---|---|\n```\n\n> | q | w |\n> |---|---|\n> | 1 | 2 |\n"
    assert edits.md_tables(md) == []


def test_a_cell_renders_without_a_paragraph_wrapper():
    html = render.render_inline(CELL)
    assert not html.startswith("<p>")
    assert 'href="/wiki/bull-kade"' in html and "&quot;Bull&quot;" in html
    assert "&amp;quot;" not in html


# --- which tables get a pencil -------------------------------------------------

def _stamps(html):
    return re.findall(r'<table data-md-line="(\d+)" data-md-rev="(\w+)"', html)


def test_only_the_pages_own_tables_are_stamped(wiki):
    md = ("<table><tr><td>raw html</td></tr></table>\n\n" + MD)
    html = store.render_html(md)
    [(line, rev)] = _stamps(html)
    assert (int(line), rev) == _t(md)
    assert html.count("<table") == 2


def test_a_transcluded_table_is_not_the_pages_to_edit(wiki):
    store.create_page("Roster", "| who |\n|---|\n| them |\n")
    md = "![[Roster]]\n\n" + MD
    [(line, rev)] = _stamps(store.render_html(md))
    assert (int(line), rev) == _t(md)


def test_a_table_drawn_differently_from_its_source_gets_no_pencil(wiki):
    md = "---\nrole: chief\n---\n| a |\n|---|\n| {{role}} |\n"
    assert _stamps(store.render_html(md)) == []


# --- through the app ----------------------------------------------------------

def _client():
    return TestClient(app, client=("127.0.0.1", 1))


def _page_stamp(c, slug):
    [(line, rev)] = _stamps(c.get(f"/wiki/{slug}").text)
    return int(line), rev


def test_the_reported_row_survives_editing_through_the_app(wiki):
    store.create_page("Drumheller", MD)
    with _client() as c:
        line, rev = _page_stamp(c, "drumheller")
        q = {"line": line, "rev": rev, "row": 1}
        assert c.get("/wiki/drumheller/table-cell", params={**q, "col": 1}).json() \
            == {"ok": True, "value": CELL}
        res = c.post("/wiki/drumheller/table-cell", json={
            **q, "col": 2, "value": "boss", "old": "chief"}).json()
        assert res["ok"] and res["html"] == "boss" and res["rev"] != rev
        res = c.post("/wiki/drumheller/table-cell", json={
            **q, "rev": res["rev"], "col": 1, "value": CELL + "!", "old": CELL}).json()
        assert res["ok"] and 'href="/wiki/bull-kade"' in res["html"]
    stored = store.get_page("drumheller")["markdown"]
    assert '**[[Bull Kade\\|Sheriff "Bull" Kade]]**, 45! | boss |' in stored
    assert "&quot;" not in stored


def test_an_editor_from_before_the_fix_is_told_to_reload(wiki):
    store.create_page("Drumheller", MD)
    with _client() as c:
        res = c.post("/wiki/drumheller/table-cell", json={
            "table": 0, "row": 1, "col": 1, "value": "Sheriff Bull Kade, 45"}).json()
    assert not res["ok"] and "Reload" in res["error"]
    assert store.get_page("drumheller")["markdown"] == MD


def test_a_second_save_on_the_same_snapshot_cannot_erase_the_first(wiki):
    store.create_page("Drumheller", MD)
    line, rev = _t(MD)
    with _client() as c:
        first = c.post("/wiki/drumheller/table-cell", json={
            "line": line, "rev": rev, "row": 1, "col": 2, "value": "boss",
            "old": "chief"}).json()
        second = c.post("/wiki/drumheller/table-cell", json={
            "line": line, "rev": rev, "row": 1, "col": 0, "value": "YYY",
            "old": "XXX"}).json()
    assert first["ok"] and not second["ok"]
    stored = store.get_page("drumheller")["markdown"]
    assert "| boss |" in stored and "| XXX |" in stored


def test_a_page_in_the_trash_stays_there(wiki):
    store.create_page("Drumheller", MD)
    store.soft_delete("drumheller")
    line, rev = _t(MD)
    with _client() as c:
        got = c.get("/wiki/drumheller/table-cell",
                    params={"line": line, "rev": rev, "row": 1, "col": 2}).json()
        res = c.post("/wiki/drumheller/table-cell", json={
            "line": line, "rev": rev, "row": 1, "col": 2, "value": "boss",
            "old": "chief"}).json()
    assert not got["ok"] and not res["ok"] and "Trash" in res["error"]
    page = store.get_page("drumheller")
    assert page["deleted_at"] and page["markdown"] == MD


def test_a_save_that_committed_is_reported_saved_even_if_indexing_fails(
        wiki, monkeypatch):
    store.create_page("Drumheller", MD)
    line, rev = _t(MD)

    def broken(*a, **k):
        raise RuntimeError("embedder fell over")
    monkeypatch.setattr(rag, "reindex_page", broken)
    with _client() as c:
        res = c.post("/wiki/drumheller/table-cell", json={
            "line": line, "rev": rev, "row": 1, "col": 2, "value": "boss",
            "old": "chief"}).json()
    assert res["ok"] and "search index" in res["note"]
    assert "| boss |" in store.get_page("drumheller")["markdown"]


def test_a_saved_cell_is_drawn_as_the_page_draws_it(wiki):
    md = "---\nrank: Sheriff\n---\n" + MD
    store.create_page("Drumheller", md)
    line, rev = _t(md)
    with _client() as c:
        res = c.post("/wiki/drumheller/table-cell", json={
            "line": line, "rev": rev, "row": 1, "col": 2, "value": "{{rank}}",
            "old": "chief"}).json()
    assert res["ok"] and res["html"] == "Sheriff"


def test_a_no_op_save_writes_no_version(wiki):
    store.create_page("Drumheller", MD)
    before = len(store.page_versions("drumheller"))
    line, rev = _t(MD)
    with _client() as c:
        res = c.post("/wiki/drumheller/table-cell", json={
            "line": line, "rev": rev, "row": 1, "col": 1, "value": CELL,
            "old": CELL}).json()
    assert res["ok"]
    assert len(store.page_versions("drumheller")) == before


# --- the editor script itself (run under node) --------------------------------

_BASE = pathlib.Path(__file__).resolve().parents[1] / "jamgraf/templates/base.html"


def _function(src: str, name: str) -> str:
    """One top-level `function name(...) {...}` out of base.html, by braces."""
    start = src.index(f"function {name}(")
    depth, i = 0, src.index("{", start)
    while True:
        depth += {"{": 1, "}": -1}.get(src[i], 0)
        i += 1
        if depth == 0:
            return src[start:i]


_HARNESS = r"""
const out = {fetches: [], alerts: []};
function El(cls) {
  const e = {className: cls || '', children: [], listeners: {}, value: '',
             _html: '', attrs: {}, parentNode: null};
  Object.defineProperty(e, 'innerHTML', {
    get() { return this._html; },
    set(v) { this._html = String(v); this.children = []; }});
  e.appendChild = c => (c.parentNode = e, e.children.push(c), c);
  e.removeChild = c => { e.children = e.children.filter(x => x !== c); c.parentNode = null; };
  e.addEventListener = (k, f) => { e.listeners[k] = f; };
  e.getAttribute = k => e.attrs[k];
  e.setAttribute = (k, v) => { e.attrs[k] = String(v); };
  e.focus = () => {}; e.select = () => {};
  return e;
}
global.document = {createElement: () => El()};
global.alert = m => out.alerts.push(m);
global.JAMGRAF_PAGE = {slug: 'drumheller'};
const realTimeout = setTimeout;
global.setTimeout = (f, ms) => realTimeout(f, ms >= 15000 ? 0 : ms);   // the open deadline, now
const replies = REPLIES;
global.fetch = (url, opts) => {
  opts = opts || {};
  out.fetches.push({url, body: opts.body ? JSON.parse(opts.body) : null});
  const d = replies[opts.method === 'POST' ? 'post' : 'get'];
  if (d === 'hang') return new Promise((res, rej) =>
    opts.signal.addEventListener('abort', () => rej(new Error('aborted'))));
  return Promise.resolve({json: () => Promise.resolve(d)});
};
FUNCTIONS
const tick = () => new Promise(r => realTimeout(r, 5));
(async () => {
  const table = El(); table.attrs = {'data-md-line': '2', 'data-md-rev': 'r1'};
  const cell = El();
  cell.innerHTML = '<strong><a href="/wiki/bull-kade">Sheriff &quot;Bull&quot; Kade</a></strong>, 45';
  addCellPencil(cell, table, 1, 1);
  editTableCell(cell, table, 1, 1);
  await tick(); await tick();
  const inp = cell.children.find(c => c.className === 'cell-input');
  out.prefilled = inp ? inp.value : null;
  if (inp && inp.listeners.keydown) {
    inp.value = inp.value + '!';
    inp.listeners.keydown({key: 'Enter', preventDefault() {}});
    await tick(); await tick();
  }
  out.after = cell.innerHTML;
  out.rev = table.attrs['data-md-rev'];
  const pencils = cell.children.filter(c => c.className === 'cell-edit');
  out.pencils = pencils.length;
  out.pencil_live = !!(pencils[0] && pencils[0].listeners.click);
  console.log(JSON.stringify(out));
})();
"""


def _run_editor(replies):
    if not shutil.which("node"):
        pytest.skip("node isn't installed")
    src = _BASE.read_text()
    fns = "\n".join(_function(src, n)
                    for n in ("addCellPencil", "showCell", "editTableCell"))
    js = _HARNESS.replace("REPLIES", json.dumps(replies)).replace("FUNCTIONS", fns)
    done = subprocess.run(["node", "-e", js], capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def test_the_editor_starts_from_markdown_and_sends_it_back():
    authored = '<span class="cell-edit">authored</span>!'
    out = _run_editor({"get": {"ok": True, "value": CELL},
                       "post": {"ok": True, "value": CELL + "!", "html": authored,
                                "rev": "r2", "note": ""}})
    assert out["prefilled"] == CELL, "the editor started from the rendered text"
    [get, post] = out["fetches"]
    assert re.search(r"line=2&rev=r1&row=1&col=1$", get["url"])
    assert post["body"] == {"line": 2, "rev": "r1", "row": 1, "col": 1,
                            "value": CELL + "!", "old": CELL}
    assert out["after"] == authored, "the cell's own markup was stripped"
    assert out["rev"] == "r2", "the table kept a stale identity"
    assert out["pencils"] == 1 and out["pencil_live"], "the pencil is gone or dead"
    assert not out["alerts"]


def test_an_editor_that_cannot_open_says_so_and_keeps_the_cell():
    out = _run_editor({"get": "hang", "post": None})
    assert out["prefilled"] is None
    assert out["alerts"] == ["The cell could not be opened: the app did not answer."]
    assert out["after"].startswith("<strong>") and out["pencil_live"]


def test_pencils_go_only_on_tables_the_server_stamped():
    """A raw-HTML or transcluded table has no source here to edit: no pencil."""
    if not shutil.which("node"):
        pytest.skip("node isn't installed")
    src = _BASE.read_text()
    start = src.index("    if (window.JAMGRAF_PAGE) {\n      document.querySelectorAll('.content .rendered table")
    depth, i = 0, src.index("{", start)
    while True:
        depth += {"{": 1, "}": -1}.get(src[i], 0)
        i += 1
        if depth == 0:
            break
    js = r"""
    const stamped = [], plain = [];
    function Cell(into) { return {appendChild: () => into.push(1)}; }
    function Table(stamp, into) {
      return {stamp, querySelectorAll: () => [{querySelectorAll: () => [Cell(into)]}]};
    }
    const tables = [Table(true, stamped), Table(false, plain)];
    global.window = {JAMGRAF_PAGE: {slug: 'p'}};
    global.document = {querySelectorAll: sel => tables.filter(t =>
      t.stamp || !sel.includes('[data-md-line]'))};
    function addCellPencil(cell) { cell.appendChild(); }
    BLOCK
    console.log(JSON.stringify({stamped: stamped.length, plain: plain.length}));
    """.replace("BLOCK", src[start:i])
    done = subprocess.run(["node", "-e", js], capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == {"stamped": 1, "plain": 0}
