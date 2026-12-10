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

import httpx
import pytest

from jamgraf import kahala, kahalaauth, kahalaworkspace, store, wikis
from jamgraf.vendor import wiki_interchange as wi
from tests.test_kahala_sync import (  # noqa: F401  (pytest fixtures)
    _no_network_by_default, _no_real_keychain, http)

BASE = "https://kahala.example"
HDR = "x-jamgraf-workspace"


def _jwt(groups) -> str:
    def seg(obj):
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()
    return f"{seg({'alg': 'RS256'})}.{seg({'sub': 'u', 'groups': groups})}.sig"


def _as(monkeypatch, *workspaces, extra=()):
    groups = [f"/tenants/{w}/all" for w in workspaces] + list(extra)
    monkeypatch.setattr(kahalaauth, "access_token", lambda: _jwt(groups))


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
    assert kahalaworkspace.from_token(token) == ["acme", "beta", "gamma"]


@pytest.mark.parametrize("token", [None, "", "opaque-token", "a.b.c", "a.!!!.c",
                                   _jwt("not-a-list")])
def test_an_unreadable_token_means_unknown_not_an_error(token):
    assert kahalaworkspace.from_token(token) == []


@pytest.mark.parametrize("bad", ["a/b", "x\r\nX-Evil: 1", "../t", "a b", "-x"])
def test_a_workspace_that_cant_be_a_header_value_is_refused(wiki, monkeypatch, bad):
    _as(monkeypatch)                      # token carries no groups: "unknown"
    out = kahala.link("main", BASE, "notes", workspace=bad)
    assert not out["ok"] and wikis.get_link("main") is None


# --- linking ---------------------------------------------------------------


def test_an_account_in_two_workspaces_must_choose(wiki, monkeypatch):
    _as(monkeypatch, "acme", "beta")
    out = kahala.link("main", BASE, "notes")
    assert not out["ok"]
    assert "acme" in out["error"] and "beta" in out["error"]
    assert wikis.get_link("main") is None, "linked without knowing where"


def test_a_workspace_the_account_isnt_in_is_refused(wiki, monkeypatch):
    _as(monkeypatch, "acme", "beta")
    out = kahala.link("main", BASE, "notes", workspace="evilcorp")
    assert not out["ok"] and wikis.get_link("main") is None


def test_the_chosen_workspace_is_recorded(wiki, monkeypatch):
    _as(monkeypatch, "acme", "beta")
    assert kahala.link("main", BASE, "notes", workspace="beta")["ok"]
    assert wikis.get_link("main")["workspace"] == "beta"
    assert kahala.status("main")["workspace"] == "beta"


def test_a_single_workspace_is_recorded_without_asking(wiki, monkeypatch):
    """Or a later invitation into a second one would move this link."""
    _as(monkeypatch, "acme")
    assert kahala.link("main", BASE, "notes")["ok"]
    assert wikis.get_link("main")["workspace"] == "acme"


def test_creating_it_there_goes_to_the_chosen_workspace(wiki, http, monkeypatch):
    _as(monkeypatch, "acme", "beta")
    sent = []
    http(_server(lambda h: h if h in ("acme", "beta") else "acme", sent))
    assert kahala.link("main", BASE, "notes", create=True, workspace="beta")["ok"]
    [put] = [r for r in sent if r.method == "PUT"]
    assert put.headers[HDR] == "beta"


def test_creating_is_refused_when_the_server_wont_honour_the_workspace(
        wiki, http, monkeypatch):
    _as(monkeypatch, "acme", "beta")
    sent = []
    http(_server(lambda h: "acme", sent))        # ignores the header
    out = kahala.link("main", BASE, "notes", create=True, workspace="beta")
    assert not out["ok"] and "acme" in out["error"]
    assert not _uploads(sent), "it created the wiki in the wrong workspace"
    assert wikis.get_link("main") is None


# --- transfers -------------------------------------------------------------


def test_every_request_for_a_link_names_its_workspace(wiki, http, monkeypatch):
    _as(monkeypatch, "acme", "beta")
    _linked("beta")
    sent = []
    http(_server(lambda h: h if h in ("acme", "beta") else "acme", sent))
    out = kahala.push("main")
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
    out = kahala.push("main")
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
    out = getattr(kahala, action)("main")
    assert not out["ok"] and "choose" in out["error"]
    assert not sent, "a request went out for a link that doesn't say where"


def test_a_workspace_the_account_left_sends_nothing(wiki, http, monkeypatch):
    _as(monkeypatch, "acme")                       # no longer in "beta"
    _linked("beta")
    sent = []
    http(_server(lambda h: "acme", sent))
    out = kahala.push("main")
    assert not out["ok"] and "beta" in out["error"]
    assert not sent


def test_an_older_server_that_cant_say_where_sends_nothing(wiki, http, monkeypatch):
    _as(monkeypatch, "acme", "beta")
    _linked("beta")
    sent = []
    http(_server(lambda h: "beta", sent, wikis_status=404))
    out = kahala.push("main")
    assert not out["ok"] and "Nothing was sent" in out["error"]
    assert not _uploads(sent)


def test_one_workspace_costs_no_extra_request(wiki, http, monkeypatch):
    """With one workspace the server can only resolve to it: don't ask."""
    _as(monkeypatch, "acme")
    _linked("acme")
    sent = []
    http(_server(lambda h: "acme", sent))
    assert kahala.push("main")["ok"]
    assert not [r for r in sent if r.url.path == "/api/wikis"]


def test_an_unreadable_token_leaves_it_to_the_server_as_before(wiki, http,
                                                               monkeypatch):
    monkeypatch.setattr(kahalaauth, "access_token", lambda: "opaque-token")
    _linked("")
    sent = []
    http(_server(lambda h: "acme", sent))
    assert kahala.push("main")["ok"]
    assert all(HDR not in r.headers for r in sent)


# --- the picker and clone --------------------------------------------------


def test_the_picker_lists_the_chosen_workspace_and_offers_the_others(
        wiki, http, monkeypatch):
    _as(monkeypatch, "acme", "beta")
    sent = []
    http(_server(lambda h: h or "acme", sent))
    out = kahala.remote_wikis(BASE, confirmed=True, workspace="beta")
    assert out["ok"] and out["tenant"] == "beta"
    assert out["workspaces"] == ["acme", "beta"]
    assert sent[0].headers[HDR] == "beta"


def test_the_picker_wont_list_another_workspace_as_the_chosen_one(
        wiki, http, monkeypatch):
    _as(monkeypatch, "acme", "beta")
    http(_server(lambda h: "acme", []))
    out = kahala.remote_wikis(BASE, confirmed=True, workspace="beta")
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
    out = kahala.clone(BASE, "notes", workspace="beta")
    assert not out["ok"]                           # 404 on the download
    assert all(r.headers.get(HDR) == "beta" for r in sent)
    assert {w["slug"] for w in wikis.list_wikis()} == before


def test_a_clone_from_the_wrong_workspace_makes_no_local_wiki(wiki, http,
                                                              monkeypatch):
    _as(monkeypatch, "acme", "beta")
    sent = []
    http(_server(lambda h: "acme", sent))
    before = {w["slug"] for w in wikis.list_wikis()}
    out = kahala.clone(BASE, "notes", workspace="beta")
    assert not out["ok"]
    assert {w["slug"] for w in wikis.list_wikis()} == before
    assert not [r for r in sent if r.url.path.endswith("/snapshot")]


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
    monkeypatch.setattr(kahalaauth, "signed_in", lambda: True)
    wikis.set_link("main", BASE, "notes", "beta")
    with _client() as c:
        html = c.get("/kahala?wiki=main").text
    assert "workspace <strong>beta</strong>" in html
    assert 'data-workspace="beta"' in html
    assert 'id="kahala-set-workspace"' not in html, \
        "asked again for a link that knows"


def test_an_old_link_offers_to_record_its_workspace(wiki, monkeypatch):
    monkeypatch.setattr(kahalaauth, "signed_in", lambda: True)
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
    monkeypatch.setattr(kahala, fn, fake)
    with _client() as c:
        c.post(route, data={**form, "workspace": "beta"}, follow_redirects=False)
    assert seen.get("workspace") == "beta"
