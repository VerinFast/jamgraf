"""Which Jamgraf Pro workspace a link lands in (issue #107).

The server resolves a request's workspace from ``X-Jamgraf-Workspace``, honours
it only when the caller's ``groups`` claim carries that slug, and otherwise
falls back -- silently -- to the account's first workspace. So the failure this
guards is not an error anywhere: it is a push that succeeds into another
workspace's wiki of the same name. These pin that a link records its workspace,
that every request sends it, and that a transfer which can't be shown to land
there sends nothing at all.

The fixtures are the sync suite's own: no real Keychain, no real network.
"""
from __future__ import annotations

import base64
import json
import re
import shutil
import subprocess

import httpx
import pytest

from jamgraf import db, jamgrafpro, jamgrafproauth, jamgrafproworkspace, store, wikis
from jamgraf.vendor import wiki_interchange as wi
from tests.test_jamgraf_pro_sync import (  # noqa: F401  (pytest fixtures)
    _bundle_of, _no_network_by_default, _no_real_keychain, http)

BASE = "https://kahala.example"
HDR = "x-jamgraf-workspace"


def _jwt(groups) -> str:
    def seg(obj):
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()
    return f"{seg({'alg': 'RS256'})}.{seg({'sub': 'u', 'groups': groups})}.sig"


def _as(monkeypatch, *workspaces, extra=()):
    groups = [f"/tenants/{w}/all" for w in workspaces] + list(extra)
    monkeypatch.setattr(jamgrafproauth, "access_token", lambda *a, **k: _jwt(groups))


def _server(tenant_for, sent, *, wikis_status=200):
    """A v3 peer that resolves the workspace the way the real middleware does.

    ``tenant_for(header)`` is what it resolves; every request is recorded.
    """
    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        path = request.url.path
        if path == "/api/wikis":
            if wikis_status != 200:
                return httpx.Response(wikis_status, json={"detail": "Not Found"})
            return httpx.Response(200, json={
                "tenant": tenant_for(request.headers.get(HDR)),
                "wikis": [{"slug": "notes", "name": "Notes"}]})
        if path.endswith("/wiki-state-vector"):
            return httpx.Response(200, content=wi.WikiStateVector().serialize())
        if request.method == "PUT":
            return httpx.Response(201, json={"wiki": path.rsplit("/", 1)[1]})
        return httpx.Response(200, json={"created": []})
    return handler


def _linked(workspace=""):
    store.create_page("Local Only", "body")
    wikis.set_link("main", BASE, "notes", workspace)


def _uploads(sent):
    return [r for r in sent if r.url.path.endswith(("/wiki-updates", "/snapshot"))
            or r.method == "PUT"]


# --- reading the token -----------------------------------------------------


def test_workspaces_come_from_the_groups_claim_in_order_once():
    token = _jwt(["/tenants/acme/all", "/tenants/beta/admin", "/tenants/acme/admin",
                  "/other/thing", "/tenants/gamma", "/tenants/bad slug/all"])
    assert jamgrafproworkspace.from_token(token) == ["acme", "beta", "gamma"]


@pytest.mark.parametrize("token", [None, "", "opaque-token", "a.b.c", "a.!!!.c",
                                   _jwt("not-a-list")])
def test_an_unreadable_token_means_unknown_not_an_error(token):
    assert jamgrafproworkspace.from_token(token) == []


@pytest.mark.parametrize("bad", ["a/b", "x\r\nX-Evil: 1", "../t", "a b", "-x"])
def test_a_workspace_that_cant_be_a_header_value_is_refused(wiki, monkeypatch, bad):
    _as(monkeypatch)                      # token carries no groups: "unknown"
    out = jamgrafpro.link("main", BASE, "notes", workspace=bad)
    assert not out["ok"] and wikis.get_link("main") is None


# --- linking ---------------------------------------------------------------


def test_an_account_in_two_workspaces_must_choose(wiki, monkeypatch):
    _as(monkeypatch, "acme", "beta")
    out = jamgrafpro.link("main", BASE, "notes")
    assert not out["ok"]
    assert "acme" in out["error"] and "beta" in out["error"]
    assert wikis.get_link("main") is None, "linked without knowing where"


def test_a_workspace_the_account_isnt_in_is_refused(wiki, monkeypatch):
    _as(monkeypatch, "acme", "beta")
    out = jamgrafpro.link("main", BASE, "notes", workspace="evilcorp")
    assert not out["ok"] and wikis.get_link("main") is None


def test_the_chosen_workspace_is_recorded(wiki, monkeypatch):
    _as(monkeypatch, "acme", "beta")
    assert jamgrafpro.link("main", BASE, "notes", workspace="beta")["ok"]
    assert wikis.get_link("main")["workspace"] == "beta"
    assert jamgrafpro.status("main")["workspace"] == "beta"


def test_a_single_workspace_is_recorded_without_asking(wiki, monkeypatch):
    """Or a later invitation into a second one would move this link."""
    _as(monkeypatch, "acme")
    assert jamgrafpro.link("main", BASE, "notes")["ok"]
    assert wikis.get_link("main")["workspace"] == "acme"


def test_creating_it_there_goes_to_the_chosen_workspace(wiki, http, monkeypatch):
    _as(monkeypatch, "acme", "beta")
    sent = []
    http(_server(lambda h: h if h in ("acme", "beta") else "acme", sent))
    assert jamgrafpro.link("main", BASE, "notes", create=True, workspace="beta")["ok"]
    [put] = [r for r in sent if r.method == "PUT"]
    assert put.headers[HDR] == "beta"


def test_creating_is_refused_when_the_server_wont_honour_the_workspace(
        wiki, http, monkeypatch):
    _as(monkeypatch, "acme", "beta")
    sent = []
    http(_server(lambda h: "acme", sent))        # ignores the header
    out = jamgrafpro.link("main", BASE, "notes", create=True, workspace="beta")
    assert not out["ok"] and "acme" in out["error"]
    assert not _uploads(sent), "it created the wiki in the wrong workspace"
    assert wikis.get_link("main") is None


# --- transfers -------------------------------------------------------------


def test_every_request_for_a_link_names_its_workspace(wiki, http, monkeypatch):
    _as(monkeypatch, "acme", "beta")
    _linked("beta")
    sent = []
    http(_server(lambda h: h if h in ("acme", "beta") else "acme", sent))
    out = jamgrafpro.push("main")
    assert out["ok"], out.get("error")
    assert sent and all(r.headers.get(HDR) == "beta" for r in sent), \
        [(r.url.path, r.headers.get(HDR)) for r in sent]
    assert _uploads(sent)


def test_a_push_the_server_would_put_elsewhere_sends_nothing(wiki, http, monkeypatch):
    """The real failure: a server that ignores the header lands it in "acme"."""
    _as(monkeypatch, "acme", "beta")
    _linked("beta")
    sent = []
    http(_server(lambda h: "acme", sent))
    out = jamgrafpro.push("main")
    assert not out["ok"]
    assert "acme" in out["error"] and "beta" in out["error"]
    assert not _uploads(sent), "it pushed into another workspace's wiki"


@pytest.mark.parametrize("action", ["push", "pull"])
def test_a_link_without_a_workspace_waits_for_a_choice(wiki, http, monkeypatch,
                                                       action):
    _as(monkeypatch, "acme", "beta")
    _linked("")                                     # made before #107
    sent = []
    http(_server(lambda h: "acme", sent))
    out = getattr(jamgrafpro, action)("main")
    assert not out["ok"] and "choose" in out["error"]
    assert not sent, "a request went out for a link that doesn't say where"


def test_a_workspace_the_account_left_sends_nothing(wiki, http, monkeypatch):
    _as(monkeypatch, "acme")                       # no longer in "beta"
    _linked("beta")
    sent = []
    http(_server(lambda h: "acme", sent))
    out = jamgrafpro.push("main")
    assert not out["ok"] and "beta" in out["error"]
    assert not sent


def test_an_older_server_that_cant_say_where_sends_nothing(wiki, http, monkeypatch):
    _as(monkeypatch, "acme", "beta")
    _linked("beta")
    sent = []
    http(_server(lambda h: "beta", sent, wikis_status=404))
    out = jamgrafpro.push("main")
    assert not out["ok"] and "Nothing was sent" in out["error"]
    assert not _uploads(sent)


def test_one_workspace_costs_no_extra_request(wiki, http, monkeypatch):
    """With one workspace the server can only resolve to it: don't ask."""
    _as(monkeypatch, "acme")
    _linked("acme")
    sent = []
    http(_server(lambda h: "acme", sent))
    assert jamgrafpro.push("main")["ok"]
    assert not [r for r in sent if r.url.path == "/api/wikis"]


def test_an_unreadable_token_leaves_it_to_the_server_as_before(wiki, http,
                                                               monkeypatch):
    monkeypatch.setattr(jamgrafproauth, "access_token", lambda *a, **k: "opaque-token")
    _linked("")
    sent = []
    http(_server(lambda h: "acme", sent))
    assert jamgrafpro.push("main")["ok"]
    assert all(HDR not in r.headers for r in sent)


# --- the picker and clone --------------------------------------------------


def test_the_picker_lists_the_chosen_workspace_and_offers_the_others(
        wiki, http, monkeypatch):
    _as(monkeypatch, "acme", "beta")
    sent = []
    http(_server(lambda h: h or "acme", sent))
    out = jamgrafpro.remote_wikis(BASE, confirmed=True, workspace="beta")
    assert out["ok"] and out["tenant"] == "beta"
    assert out["workspaces"] == ["acme", "beta"]
    assert sent[0].headers[HDR] == "beta"


def test_the_picker_wont_list_another_workspace_as_the_chosen_one(
        wiki, http, monkeypatch):
    _as(monkeypatch, "acme", "beta")
    http(_server(lambda h: "acme", []))
    out = jamgrafpro.remote_wikis(BASE, confirmed=True, workspace="beta")
    assert not out["ok"] and "wikis" not in out


def test_a_clone_lands_its_link_in_the_workspace_it_came_from(wiki, http,
                                                              monkeypatch):
    _as(monkeypatch, "acme", "beta")
    sent = []

    def handler(request):
        sent.append(request)
        if request.url.path == "/api/wikis":
            return httpx.Response(200, json={"tenant": request.headers.get(HDR),
                                             "wikis": []})
        return httpx.Response(404, json={"detail": "No such wiki"})
    http(handler)
    before = {w["slug"] for w in wikis.list_wikis()}
    out = jamgrafpro.clone(BASE, "notes", workspace="beta")
    assert not out["ok"]                           # 404 on the download
    assert all(r.headers.get(HDR) == "beta" for r in sent)
    assert {w["slug"] for w in wikis.list_wikis()} == before


def _remote_bundle() -> bytes:
    other = wikis.create_wiki("Remote Source")
    token = db.current_wiki.set(other)
    try:
        db.init_db()
        store.create_page("From The Server", "arrived from the server")
    finally:
        db.current_wiki.reset(token)
    return _bundle_of(other)


def test_a_successful_clone_records_the_workspace(wiki, http, monkeypatch):
    _as(monkeypatch, "acme", "beta")
    payload = _remote_bundle()
    sent = []

    def handler(request):
        sent.append(request)
        if request.url.path == "/api/wikis":
            return httpx.Response(200, json={"tenant": request.headers.get(HDR),
                                             "wikis": []})
        return httpx.Response(200, content=payload)
    http(handler)
    out = jamgrafpro.clone(BASE, "notes", workspace="beta")
    assert out["ok"], out.get("error")
    assert wikis.get_link(out["wiki"])["workspace"] == "beta"
    assert all(r.headers.get(HDR) == "beta" for r in sent)


def test_a_clone_from_the_wrong_workspace_makes_no_local_wiki(wiki, http,
                                                              monkeypatch):
    _as(monkeypatch, "acme", "beta")
    sent = []
    http(_server(lambda h: "acme", sent))
    before = {w["slug"] for w in wikis.list_wikis()}
    out = jamgrafpro.clone(BASE, "notes", workspace="beta")
    assert not out["ok"]
    assert {w["slug"] for w in wikis.list_wikis()} == before
    assert not [r for r in sent if r.url.path.endswith("/snapshot")]


# --- review fixes ----------------------------------------------------------


def test_an_unreadable_token_still_confirms_a_recorded_workspace(wiki, http,
                                                                 monkeypatch):
    """No groups to compare locally, so ask the server -- its fallback is
    otherwise invisible."""
    monkeypatch.setattr(jamgrafproauth, "access_token", lambda *a, **k: "opaque-token")
    _linked("beta")
    sent = []
    http(_server(lambda h: "acme", sent))
    out = jamgrafpro.push("main")
    assert not out["ok"] and "acme" in out["error"]
    assert not _uploads(sent)

    sent.clear()
    http(_server(lambda h: h, sent))
    assert jamgrafpro.push("main")["ok"]
    assert _uploads(sent)


def test_relinking_without_a_choice_keeps_the_known_workspace(wiki, monkeypatch):
    monkeypatch.setattr(jamgrafproauth, "access_token", lambda *a, **k: "opaque-token")
    wikis.set_link("main", BASE, "notes", "beta")
    assert jamgrafpro.link("main", BASE, "notes")["ok"]
    assert wikis.get_link("main")["workspace"] == "beta"


def test_a_slow_link_doesnt_undo_a_newer_one(wiki, http, monkeypatch):
    _as(monkeypatch, "acme", "beta")

    def handler(request):
        if request.url.path == "/api/wikis":
            return httpx.Response(200, json={"tenant": request.headers.get(HDR)})
        # While this create is in flight, the person links it elsewhere.
        wikis.set_link("main", BASE, "newer", "acme")
        return httpx.Response(201, json={"wiki": "notes"})
    http(handler)
    out = jamgrafpro.link("main", BASE, "notes", create=True, workspace="beta")
    assert not out["ok"] and "changed while this was running" in out["error"]
    lk = wikis.get_link("main")
    assert (lk["remote"], lk["workspace"]) == ("newer", "acme")


def test_set_link_refuses_when_the_link_moved_since_it_was_read(wiki):
    wikis.set_link("main", BASE, "notes", "acme")
    seen = wikis.get_link("main")
    assert wikis.set_link("main", BASE, "notes", "beta", expect=seen)
    assert not wikis.set_link("main", BASE, "notes", "acme", expect=seen)
    assert wikis.get_link("main")["workspace"] == "beta"


@pytest.mark.parametrize("mine,shown", [(("acme", "beta"), ""), (("acme",), "main")])
def test_an_unrecorded_workspace_isnt_every_workspace(wiki, http, monkeypatch,
                                                      mine, shown):
    _as(monkeypatch, *mine)
    wikis.set_link("main", BASE, "notes")            # pre-#107: no workspace
    http(_server(lambda h: h or "acme", []))
    out = jamgrafpro.remote_wikis(BASE, confirmed=True, workspace="acme")
    [notes] = [w for w in out["wikis"] if w["slug"] == "notes"]
    assert notes["linked_to"] == shown


# --- the link record -------------------------------------------------------


def test_another_workspace_is_another_wiki_so_its_history_doesnt_carry(wiki):
    wikis.set_link("main", BASE, "notes", "acme")
    wikis.record_sync("main", "pull")
    wikis.set_link("main", BASE, "notes", "beta")
    lk = wikis.get_link("main")
    assert not lk.get("last_pull") and lk.get("linked_at")


def test_choosing_a_workspace_for_an_old_link_claims_no_history(wiki):
    """It pointed at whatever the server defaulted to: unknowable, so "no
    record" -- neither "never pulled" nor the old pull time."""
    wikis.set_link("main", BASE, "notes")
    wikis.record_sync("main", "pull")
    wikis.set_link("main", BASE, "notes", "beta")
    lk = wikis.get_link("main")
    assert not lk.get("last_pull") and not lk.get("linked_at")
    assert lk["workspace"] == "beta"


def test_a_transfer_isnt_stamped_on_a_link_moved_to_another_workspace(wiki):
    wikis.set_link("main", BASE, "notes", "beta")
    assert not wikis.record_sync("main", "push", BASE, "notes", "acme")
    assert wikis.record_sync("main", "push", BASE, "notes", "beta")


# --- the pane and routes ---------------------------------------------------


def _client():
    from fastapi.testclient import TestClient
    from jamgraf.api import app
    return TestClient(app, client=("127.0.0.1", 12345))


def test_the_pane_names_the_workspace_and_offers_the_choice(wiki, monkeypatch):
    monkeypatch.setattr(jamgrafproauth, "signed_in", lambda *a, **k: True)
    wikis.set_link("main", BASE, "notes", "beta")
    with _client() as c:
        html = c.get("/kahala?wiki=main").text
    assert "workspace <strong>beta</strong>" in html
    assert 'data-workspace="beta"' in html
    assert 'id="kahala-set-workspace"' not in html, \
        "asked again for a link that knows"


def test_an_old_link_offers_to_record_its_workspace(wiki, monkeypatch):
    monkeypatch.setattr(jamgrafproauth, "signed_in", lambda *a, **k: True)
    wikis.set_link("main", BASE, "notes")
    with _client() as c:
        html = c.get("/kahala?wiki=main").text
    assert 'id="kahala-set-workspace" hidden' in html
    # The fix-it form and the clone form (the link form is for unlinked wikis).
    assert html.count('select name="workspace" data-workspace') == 2


@pytest.mark.parametrize("route,fn,form", [
    ("/kahala/link", "link", {"wiki": "main", "base_url": BASE, "remote": "notes"}),
    ("/kahala/clone", "clone", {"base_url": BASE, "remote": "notes"}),
    ("/kahala/remote-wikis", "remote_wikis", {"base_url": BASE}),
])
def test_the_routes_pass_the_workspace_on(wiki, monkeypatch, route, fn, form):
    seen = {}

    def fake(*a, **kw):
        seen.update(kw)
        return {"ok": False, "error": "stop"}
    monkeypatch.setattr(jamgrafpro, fn, fake)
    with _client() as c:
        c.post(route, data={**form, "workspace": "beta"}, follow_redirects=False)
    assert seen.get("workspace") == "beta"


# --- the picker script itself (run under node) ------------------------------

_FAKE_DOM = r"""
const out = {fetches: []};
function El(tag, props) {
  const e = Object.assign({tag, hidden: false, children: [], attrs: {},
    listeners: {}, disabled: false, required: false, selected: false,
    value: '', style: {}, _text: ''}, props || {});
  Object.defineProperty(e, 'textContent', {
    get() { return this._text + this.children.map(c => c.textContent).join(''); },
    set(v) { this._text = String(v); this.children = []; }});
  e.appendChild = c => (e.children.push(c), c);
  e.addEventListener = (k, f) => { e.listeners[k] = f; };
  e.getAttribute = k => e.attrs[k];
  e.setAttribute = (k, v) => { e.attrs[k] = String(v); };
  return e;
}
const tbody = El('tbody');
const byId = {
  'kahala-remote': El('div', {attrs: INIT_ATTRS}),
  'kahala-remote-state': El('p'),
  'kahala-remote-table': El('table', {tBodies: [tbody], hidden: true}),
  'kahala-remote-list': El('datalist'),
  'kahala-set-workspace': El('form', {hidden: true}),
};
const selects = [El('select'), El('select')];
const labels = [El('label', {hidden: true}), El('label', {hidden: true})];
global.document = {
  getElementById: id => byId[id] || null,
  createElement: tag => El(tag),
  querySelectorAll: sel => ({
    'select[data-workspace]': selects, '[data-workspace-label]': labels,
    '[data-remote-source]': []}[sel] || []),
};
const answers = ANSWERS;
global.fetch = (url, opts) => {
  const form = Object.fromEntries(new URLSearchParams(opts.body));
  out.fetches.push(form);
  const d = answers[form.workspace || ''];
  return Promise.resolve({json: () => Promise.resolve(d)});
};
const tick = () => new Promise(r => setTimeout(r, 0));
function snap(tag) {
  out[tag] = {
    fix_hidden: byId['kahala-set-workspace'].hidden,
    state: byId['kahala-remote-state'].textContent,
    rows: tbody.children.length,
    options: selects[0].children.map(o => [o.value, o.selected]),
    required: selects[0].required,
    labels_hidden: labels.map(l => l.hidden),
    signin_links: byId['kahala-remote-state'].children
      .filter(c => 'data-kahala-signin' in c.attrs).map(c => [c.textContent, c.href]),
    clone_workspaces: tbody.children.map(tr => (tr.children[1].children[0].children || [])
      .filter(i => i.name === 'workspace').map(i => i.value)[0]),
  };
}
(async () => {
  SCRIPT
  await tick(); await tick();
  snap('first');
  selects[0].value = 'beta';
  selects[0].listeners.change();
  await tick(); await tick();
  snap('picked');
  console.log(JSON.stringify(out));
})();
"""


def _run_picker(monkeypatch, link_workspace, answers=None):
    if not shutil.which("node"):
        pytest.skip("node isn't installed")
    monkeypatch.setattr(jamgrafproauth, "signed_in", lambda *a, **k: True)
    wikis.set_link("main", BASE, "notes", link_workspace)
    with _client() as c:
        html = c.get("/kahala?wiki=main").text
    [script] = [m for m in re.findall(r"<script>(.*?)</script>", html, re.S)
                if "/kahala/remote-wikis" in m]
    listed = {"ok": True, "base_url": BASE, "workspaces": ["acme", "beta"],
              "wikis": [{"slug": "notes", "name": "Notes", "linked_to": ""}]}
    answers = answers or {
        "": {**listed, "tenant": "acme"}, "acme": {**listed, "tenant": "acme"},
        "beta": {**listed, "tenant": "beta"}}
    js = (_FAKE_DOM.replace("INIT_ATTRS", json.dumps(
              {"data-base": BASE, "data-workspace": link_workspace,
               "data-wiki": "main"}))
          .replace("ANSWERS", json.dumps(answers)).replace("SCRIPT", script))
    done = subprocess.run(["node", "-e", js], capture_output=True, text=True,
                          timeout=30)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def test_the_picker_makes_an_old_link_choose_before_listing(wiki, monkeypatch):
    out = _run_picker(monkeypatch, "")
    first = out["first"]
    assert first["fix_hidden"] is False, "the old link's chooser never appears"
    assert first["options"] == [["", True], ["acme", False], ["beta", False]], \
        "the server's default was preselected as if it had been chosen"
    assert first["required"] and first["rows"] == 0, \
        "the default workspace's wikis were offered before any choice"
    assert first["labels_hidden"] == [False, False]
    picked = out["picked"]
    assert out["fetches"][-1].get("workspace") == "beta"
    assert picked["rows"] == 1 and picked["clone_workspaces"] == ["beta"]
    assert ["beta", True] in picked["options"]


def test_the_picker_lists_a_recorded_workspace_straight_away(wiki, monkeypatch):
    out = _run_picker(monkeypatch, "beta")
    assert out["fetches"][0].get("workspace") == "beta"
    assert out["first"]["rows"] == 1
    assert out["first"]["clone_workspaces"] == ["beta"]
