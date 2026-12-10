"""The inline table-cell editor must not rewrite what it didn't touch (issue #78).

Two bugs wrote into the stored markdown, and the issue's row hits both:

* the editor started from the cell's *rendered text*, so saving it -- even
  unchanged -- replaced a wikilink and its formatting with the words on screen
  (and, while labels were double-escaped at render, with a literal `&quot;`);
* the row was split on every pipe, including the escaped `\\|` GFM uses for a
  pipe *inside* a cell, so editing any cell of the row cut the link in two and
  wrote into the wrong column.
"""
import json
import pathlib
import re
import shutil
import subprocess

import pytest
from fastapi.testclient import TestClient

from jamgraf import edits, render, store
from jamgraf.api import app

ROW = '| XXX | **[[Bull Kade\\|Sheriff "Bull" Kade]]**, 45 | chief | *The First Blood* |'
MD = "### Bandits (8)\n\n| Id | Who | Role | Book |\n|---|---|---|---|\n" + ROW + "\n"
CELL = '**[[Bull Kade|Sheriff "Bull" Kade]]**, 45'


# --- the markdown side --------------------------------------------------------

def test_an_escaped_pipe_is_not_a_cell_boundary():
    out = edits.set_table_cell(MD, 0, 1, 2, "boss")
    assert ('| XXX | **[[Bull Kade\\|Sheriff "Bull" Kade]]**, 45 | boss '
            '| *The First Blood* |') in out, "the edit landed in the wrong column"


def test_the_editor_is_handed_markdown_not_rendered_text():
    assert edits.get_table_cell(MD, 0, 1, 1) == CELL


def test_opening_and_saving_a_cell_unchanged_changes_nothing():
    for col in range(4):
        same = edits.set_table_cell(MD, 0, 1, col, edits.get_table_cell(MD, 0, 1, col))
        assert same == MD, f"column {col} was rewritten by a no-op save"


def test_a_typed_pipe_is_escaped_once():
    out = edits.set_table_cell(MD, 0, 1, 2, "[[A|b]]")
    assert "| [[A\\|b]] |" in out
    # pasted already escaped: not escaped a second time
    assert "| [[A\\|b]] |" in edits.set_table_cell(MD, 0, 1, 2, "[[A\\|b]]")


def test_a_row_ending_in_an_escaped_pipe_keeps_it():
    md = "| a | b |\n|---|---|\n| x | y \\|\n"
    assert edits.get_table_cell(md, 0, 1, 1) == "y |"


def test_a_cell_that_changed_underneath_the_editor_is_refused():
    with pytest.raises(ValueError, match="changed since you opened it"):
        edits.set_table_cell(MD, 0, 1, 2, "boss", expect="captain")


def test_a_cell_renders_without_a_paragraph_wrapper():
    html = render.render_inline(CELL)
    assert not html.startswith("<p>")
    assert 'href="/wiki/bull-kade"' in html and "&quot;Bull&quot;" in html
    assert "&amp;quot;" not in html


# --- through the app ----------------------------------------------------------

def _client():
    return TestClient(app, client=("127.0.0.1", 1))


def test_the_reported_row_survives_editing_through_the_app(wiki):
    store.create_page("Drumheller", MD)
    with _client() as c:
        src = c.get("/wiki/drumheller/table-cell",
                    params={"table": 0, "row": 1, "col": 1}).json()
        assert src == {"ok": True, "value": CELL}
        role = c.get("/wiki/drumheller/table-cell",
                     params={"table": 0, "row": 1, "col": 2}).json()["value"]
        res = c.post("/wiki/drumheller/table-cell", json={
            "table": 0, "row": 1, "col": 2, "value": "boss", "old": role}).json()
        assert res["ok"] and res["html"] == "boss"
        res = c.post("/wiki/drumheller/table-cell", json={
            "table": 0, "row": 1, "col": 1, "value": CELL + "!", "old": CELL}).json()
        assert res["ok"]
        assert 'href="/wiki/bull-kade"' in res["html"], "the saved cell lost its link"
    stored = store.get_page("drumheller")["markdown"]
    assert '**[[Bull Kade\\|Sheriff "Bull" Kade]]**, 45! | boss |' in stored
    assert "&quot;" not in stored


def test_a_stale_cell_is_refused_and_the_page_kept(wiki):
    store.create_page("Drumheller", MD)
    with _client() as c:
        res = c.post("/wiki/drumheller/table-cell", json={
            "table": 0, "row": 1, "col": 2, "value": "boss", "old": "captain"}).json()
    assert not res["ok"] and "changed since you opened it" in res["error"]
    assert store.get_page("drumheller")["markdown"] == MD


def test_a_no_op_save_writes_no_version(wiki):
    store.create_page("Drumheller", MD)
    before = len(store.page_versions("drumheller"))
    with _client() as c:
        res = c.post("/wiki/drumheller/table-cell", json={
            "table": 0, "row": 1, "col": 1, "value": CELL, "old": CELL}).json()
    assert res["ok"]
    assert len(store.page_versions("drumheller")) == before


def test_a_missing_cell_says_so(wiki):
    store.create_page("Drumheller", MD)
    with _client() as c:
        res = c.get("/wiki/drumheller/table-cell",
                    params={"table": 3, "row": 0, "col": 0}).json()
    assert res == {"ok": False, "error": "table not found"}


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
             _html: '', removed: false};
  Object.defineProperty(e, 'innerHTML', {
    get() { return this._html; },
    set(v) { this._html = String(v); this.children = []; }});
  e.appendChild = c => (e.children.push(c), c);
  e.addEventListener = (k, f) => { e.listeners[k] = f; };
  e.querySelectorAll = sel => sel === '.cell-edit'
    ? e.children.filter(c => c.className === 'cell-edit') : [];
  e.remove = () => { e.removed = true; };
  e.focus = () => {}; e.select = () => {};
  return e;
}
global.document = {createElement: () => El()};
global.alert = m => out.alerts.push(m);
global.JAMGRAF_PAGE = {slug: 'drumheller'};
const replies = REPLIES;
global.fetch = (url, opts) => {
  out.fetches.push({url, body: opts && opts.body ? JSON.parse(opts.body) : null});
  const d = replies[opts && opts.method === 'POST' ? 'post' : 'get'];
  return Promise.resolve({json: () => Promise.resolve(d)});
};
FUNCTIONS
const tick = () => new Promise(r => setTimeout(r, 0));
(async () => {
  const cell = El();
  cell.innerHTML = '<strong><a href="/wiki/bull-kade">Sheriff &quot;Bull&quot; Kade</a></strong>, 45';
  cell.textContent = 'Sheriff "Bull" Kade, 45';
  editTableCell(cell, 0, 1, 1);
  await tick(); await tick();
  const inp = cell.children[0];
  out.prefilled = inp.value;
  inp.value = inp.value + '!';
  inp.listeners.keydown({key: 'Enter', preventDefault() {}});
  await tick(); await tick();
  out.after = cell.innerHTML;
  const pencils = cell.children.filter(c => c.className === 'cell-edit');
  out.pencils = pencils.length;
  out.pencil_live = !!(pencils[0] && pencils[0].listeners.click);
  console.log(JSON.stringify(out));
})();
"""


def test_the_editor_starts_from_markdown_and_sends_it_back():
    if not shutil.which("node"):
        pytest.skip("node isn't installed")
    src = _BASE.read_text()
    fns = "\n".join(_function(src, n)
                    for n in ("addCellPencil", "showCell", "editTableCell"))
    replies = {"get": {"ok": True, "value": CELL},
               "post": {"ok": True, "value": CELL + "!",
                        "html": '<strong><a href="/wiki/bull-kade">X</a></strong>!'}}
    js = _HARNESS.replace("REPLIES", json.dumps(replies)).replace("FUNCTIONS", fns)
    done = subprocess.run(["node", "-e", js], capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    out = json.loads(done.stdout)
    assert out["prefilled"] == CELL, "the editor started from the rendered text"
    [get, post] = out["fetches"]
    assert re.search(r"table=0&row=1&col=1$", get["url"])
    assert post["body"]["old"] == CELL and post["body"]["value"] == CELL + "!"
    assert out["after"].startswith('<strong><a href="/wiki/bull-kade">'), \
        "the saved cell shows raw markdown instead of the rendered result"
    assert out["pencils"] == 1 and out["pencil_live"], "the pencil is gone or dead"
    assert not out["alerts"]
