"""Linking to Jamgraf Pro without guessing (issues #114 and #117).

What these pin, each written to fail if its guard is removed:

* a retired ``kahala.<apex>`` host is rewritten to its successor **before** a
  request exists -- from a fixed table, never by following the redirect, which
  would hand the bearer token to whatever host a response names (rule 11);
* the remote wiki can be created from here, and a link that asked for that is
  recorded only once the server says the wiki is there;
* the remote-wiki picker reads the account's own list, names the workspace it
  came from, and is a POST so a web page can't aim our token at its own host;
* the default issuer is the canonical realm, and a sign-in stored under the old
  default is moved across rather than silently lost -- and sign-out removes
  both, or the next read would bring it back;
* a new install no longer makes empty wikis named like real remote ones.
"""
from __future__ import annotations

import json
import re

import httpx
import pytest

from jamgraf import appconfig, config, jamgrafpro, jamgrafproauth, wikis
from tests.test_jamgraf_pro_sync import (  # noqa: F401  (pytest fixtures)
    _no_network_by_default, _no_real_keychain, _signed_in, http)

BASE = "https://jamgraf.example"


# --- retired hosts ------------------------------------------------------------


@pytest.mark.parametrize("given,expect", [
    ("https://kahala.verinfast.com", "https://jamgraf.verinfast.com"),
    ("https://kahala.kwirker.com/", "https://jamgraf.kwirker.com"),
    ("https://KAHALA.verinfast.com", "https://jamgraf.verinfast.com"),
    ("https://kahala.verinfast.com:443", "https://jamgraf.verinfast.com"),
    # Left alone: not in the table, not https, or not the exact host.
    ("https://kahala.example", "https://kahala.example"),
    ("http://kahala.verinfast.com", "http://kahala.verinfast.com"),
    ("https://kahala.verinfast.com:8443", "https://kahala.verinfast.com:8443"),
    ("https://kahala.verinfast.com.evil.com", "https://kahala.verinfast.com.evil.com"),
    ("https://evil.com/kahala.verinfast.com", "https://evil.com/kahala.verinfast.com"),
])
def test_only_listed_hosts_are_rewritten(given, expect):
    assert jamgrafpro.canonical_base(given) == expect


def test_a_link_to_a_retired_host_is_stored_under_its_successor(wiki):
    out = jamgrafpro.link("main", "https://kahala.verinfast.com", "main")
    assert out["ok"], out["error"]
    assert wikis.get_link("main")["base_url"] == "https://jamgraf.verinfast.com"


def test_an_old_link_reaches_the_new_host_without_a_redirect(wiki, http,
                                                             monkeypatch):
    """A link recorded before the rename keeps working, and the old host never
    sees the token at all."""
    _signed_in(monkeypatch)
    wikis.set_link("main", "https://kahala.verinfast.com", "main")
    seen = http(lambda r: httpx.Response(200, json={"pages": 0}))

    jamgrafpro.push("main", full=True)
    hosts = {r.url.host for r in seen}
    assert hosts == {"jamgraf.verinfast.com"}, hosts
    assert jamgrafpro.status("main")["base_url"] == "https://jamgraf.verinfast.com"


# --- creating the wiki there (#114) -------------------------------------------


def _put_handler(code, body, seen_json):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "PUT", request.method
        assert request.headers["authorization"] == "Bearer test-access-token"
        seen_json.append((str(request.url), json.loads(request.read() or b"null")))
        return httpx.Response(code, json=body)
    return handler


def test_link_can_create_the_wiki_there(wiki, http, monkeypatch):
    _signed_in(monkeypatch)
    sent = []
    http(_put_handler(201, {"wiki": "main", "created": True, "name": "Main"}, sent))

    out = jamgrafpro.link("main", BASE, "main", create=True)
    assert out["ok"] and out["created"], out
    assert sent == [(f"{BASE}/api/interchange/wikis/main", {"name": "Main"})]
    assert wikis.get_link("main")["remote"] == "main"
    assert "Created" in out["note"]


def test_creating_one_that_exists_says_so_and_links(wiki, http, monkeypatch):
    _signed_in(monkeypatch)
    http(_put_handler(200, {"wiki": "main", "created": False}, []))
    out = jamgrafpro.link("main", BASE, "main", create=True)
    assert out["ok"] and not out["created"]
    assert "already" in out["note"]
    lk = wikis.get_link("main")
    assert lk and (lk["base_url"], lk["remote"]) == (BASE, "main"), \
        "an existing remote wiki was reported linked and never recorded"


def test_a_local_wiki_gone_mid_create_is_not_reported_linked(wiki, http,
                                                             monkeypatch):
    _signed_in(monkeypatch)
    http(_put_handler(201, {"wiki": "main", "created": True}, []))
    monkeypatch.setattr(wikis, "set_link", lambda *a, **kw: False)
    out = jamgrafpro.link("main", BASE, "main", create=True)
    assert not out["ok"], "a link that was never stored was reported as made"
    assert "still there" in out["error"], "the created remote wiki went unmentioned"


@pytest.mark.parametrize("bad", ["https://[::1", "https://jamgraf.example:99999",
                                 "https://jamgraf.example:x"])
def test_a_malformed_address_is_refused_not_a_crash(wiki, http, monkeypatch, bad):
    _signed_in(monkeypatch)
    seen = http(lambda r: httpx.Response(200, json={}))
    assert jamgrafpro.canonical_base(bad) == bad
    for out in (jamgrafpro.link("main", bad, "main"),
                jamgrafpro.remote_wikis(bad, confirmed=True)):
        assert not out["ok"] and "https" in out["error"]
    assert not seen


def test_the_server_named_slug_is_what_gets_linked(wiki, http, monkeypatch):
    _signed_in(monkeypatch)
    http(_put_handler(201, {"wiki": "main-2"}, []))
    assert jamgrafpro.link("main", BASE, "main", create=True)["ok"]
    assert wikis.get_link("main")["remote"] == "main-2"


def test_a_server_named_slug_we_cannot_address_is_refused(wiki, http, monkeypatch):
    _signed_in(monkeypatch)
    http(_put_handler(201, {"wiki": "../admin"}, []))
    out = jamgrafpro.link("main", BASE, "main", create=True)
    assert not out["ok"]
    assert wikis.get_link("main") is None


@pytest.mark.parametrize("code,body,expect", [
    (403, {"detail": "Importing a wiki requires a tenant administrator"},
     "owner or admin"),
    (404, {"detail": "Not Found"}, "too old"),
    (405, {"detail": "Method Not Allowed"}, "too old"),
    (400, {"detail": "not a slug"}, "wouldn't create"),
])
def test_a_refused_create_links_nothing(wiki, http, monkeypatch, code, body,
                                        expect):
    """A link to a wiki that isn't there is the state #114 is about."""
    _signed_in(monkeypatch)
    http(lambda r: httpx.Response(code, json=body))
    out = jamgrafpro.link("main", BASE, "main", create=True)
    assert not out["ok"] and expect in out["error"], out
    assert wikis.get_link("main") is None, "linked to a wiki that wasn't made"


def test_creating_needs_a_sign_in_and_sends_nothing_without_one(wiki, http):
    seen = http(lambda r: httpx.Response(201, json={"wiki": "main"}))
    out = jamgrafpro.link("main", BASE, "main", create=True)
    assert not out["ok"] and not seen
    assert wikis.get_link("main") is None


def test_create_remote_uses_the_existing_link(wiki, http, monkeypatch):
    _signed_in(monkeypatch)
    wikis.set_link("main", BASE, "remote-wiki")
    sent = []
    http(_put_handler(201, {"wiki": "remote-wiki"}, sent))
    out = jamgrafpro.create_remote("main")
    assert out["ok"] and out["created"]
    assert sent[0][0] == f"{BASE}/api/interchange/wikis/remote-wiki"


def test_create_remote_refuses_an_unlinked_wiki(wiki, http, monkeypatch):
    _signed_in(monkeypatch)                # so "signed out" can't stand in for it
    seen = http(lambda r: httpx.Response(201, json={"wiki": "main"}))
    out = jamgrafpro.create_remote("main")
    assert not out["ok"] and "isn't linked" in out["error"], out["error"]
    assert not seen, "an unlinked wiki reached the server anyway"


def test_a_redirect_on_create_is_reported_not_followed(wiki, http, monkeypatch):
    _signed_in(monkeypatch)
    seen = http(lambda r: httpx.Response(
        308, headers={"location": "https://elsewhere.example/x"}))
    out = jamgrafpro.link("main", BASE, "main", create=True)
    assert not out["ok"] and "redirected" in out["error"]
    assert len(seen) == 1, "the redirect was followed"


# --- the remote-wiki picker (#117) ---------------------------------------------


def test_the_picker_lists_what_the_account_can_see(wiki, http, monkeypatch):
    _signed_in(monkeypatch)
    wikis.set_link("beaconlight", BASE, "beacon")

    def handler(request):
        assert str(request.url) == f"{BASE}/api/wikis"
        assert request.headers["authorization"] == "Bearer test-access-token"
        return httpx.Response(200, json={"tenant": "verinfast", "wikis": [
            {"slug": "beacon", "name": "Beaconlight", "is_default": True},
            {"slug": "startupos", "name": "StartupOS", "is_default": False},
            {"slug": "../etc", "name": "sneaky"},
            "not a dict",
        ]})

    http(handler)
    out = jamgrafpro.remote_wikis(BASE)
    assert out["ok"], out["error"]
    assert out["tenant"] == "verinfast", "the workspace it came from was dropped"
    assert out["wikis"] == [
        {"slug": "beacon", "name": "Beaconlight", "linked_to": "beaconlight"},
        {"slug": "startupos", "name": "StartupOS", "linked_to": ""},
    ]


def test_the_picker_refuses_http_and_signed_out_before_any_request(wiki, http,
                                                                   monkeypatch):
    seen = http(lambda r: httpx.Response(200, json={"wikis": []}))
    out = jamgrafpro.remote_wikis(BASE, confirmed=True)       # signed out
    assert not out["ok"] and not out.get("confirm")
    _signed_in(monkeypatch)
    assert not jamgrafpro.remote_wikis("http://jamgraf.example", confirmed=True)["ok"]
    assert not seen


def test_the_picker_asks_before_sending_the_token_somewhere_new(wiki, http,
                                                               monkeypatch):
    """Same-origin limits who may ask, not where the token goes (review, #120).

    The pane looks a list up as an address is typed, so an address nothing is
    linked to gets no request until the person presses a button naming it."""
    _signed_in(monkeypatch)
    seen = http(lambda r: httpx.Response(200, json={"wikis": []}))
    out = jamgrafpro.remote_wikis("https://typed.example")
    assert out["confirm"] and not out["ok"]
    assert "sends your sign-in token" in out["error"]
    assert not seen, "the token went to a merely typed address"

    assert jamgrafpro.remote_wikis("https://typed.example", confirmed=True)["ok"]
    assert len(seen) == 1
    # Known addresses need no confirmation: the default, and any linked one.
    assert jamgrafpro.known_base(jamgrafpro.DEFAULT_BASE_URL)
    assert jamgrafpro.known_base("https://kahala.verinfast.com")   # its old name
    wikis.set_link("beaconlight", "https://typed.example", "beacon")
    assert jamgrafpro.known_base("https://typed.example/")


def test_an_older_server_without_the_list_says_so(wiki, http, monkeypatch):
    _signed_in(monkeypatch)
    http(lambda r: httpx.Response(404, json={"detail": "Not Found"}))
    out = jamgrafpro.remote_wikis(BASE, confirmed=True)
    assert not out["ok"] and "Type the wiki's name" in out["error"]


def test_the_picker_route_is_a_post(wiki, monkeypatch):
    """A GET would put our bearer token one <img src> away from any web page."""
    from fastapi.testclient import TestClient
    from jamgraf.api import app

    called = []
    monkeypatch.setattr(jamgrafpro, "remote_wikis",
                        lambda base, **kw: called.append((base, kw)) or {"ok": True})
    with TestClient(app, client=("127.0.0.1", 12345)) as client:
        got = client.get("/kahala/remote-wikis",
                         params={"base_url": "https://evil.example"})
        assert got.status_code == 405 and not called
        cross = client.post("/kahala/remote-wikis",
                            data={"base_url": "https://evil.example"},
                            headers={"origin": "https://evil.example"})
        assert cross.status_code == 403 and not called, \
            "a cross-site page could aim the token at its own host"
        client.post("/kahala/remote-wikis", data={"base_url": BASE})
        client.post("/kahala/remote-wikis", data={"base_url": BASE, "confirm": "1"})
    assert [kw["confirmed"] for _, kw in called] == [False, True], \
        "the pane's confirmation never reaches the check"


# --- the pane ----------------------------------------------------------------


def _pane(monkeypatch, signed_in=True, wiki_slug="main"):
    from fastapi.testclient import TestClient
    from jamgraf.api import app

    monkeypatch.setattr(jamgrafproauth, "signed_in", lambda *a, **k: signed_in)
    with TestClient(app, client=("127.0.0.1", 12345)) as client:
        out = client.get(f"/kahala?wiki={wiki_slug}")
    assert out.status_code == 200
    return out.text


def test_the_pane_lets_you_pick_which_local_wiki(wiki, monkeypatch):
    """It used to mean "whichever wiki is open" -- so StartupOS linked Main."""
    html = _pane(monkeypatch, wiki_slug="startupos")
    assert 'id="kahala-which"' in html
    assert '<option value="startupos" selected' in html
    assert '<option value="main" ' in html
    assert re.search(r'<select name="wiki"\s+onchange="this\.form\.submit\(\)"',
                     html), "picking another wiki would leave the pane where it is"


def test_the_pane_defaults_the_address_and_offers_create(wiki, monkeypatch):
    html = _pane(monkeypatch)
    assert f'value="{jamgrafpro.DEFAULT_BASE_URL}"' in html
    [box] = re.findall(r'<input type="checkbox" name="create"[^>]*>', html)
    assert "disabled" not in box, "signed in, and the create option is unusable"
    assert "kahala.example.com" not in html, "the old placeholder is back"


def test_the_picker_runs_whenever_a_sign_in_is_possible(wiki, monkeypatch):
    """No browser here, so this pins the markup the script needs: the endpoint,
    the call that starts it on load, and the box it starts from.

    Signed out of *this* wiki's realm still gets it (#95): the address being
    cloned may use another realm, and the picker is what offers that sign-in.
    Only an install that cannot sign in anywhere goes without."""
    for state in (True, False):
        html = _pane(monkeypatch, signed_in=state)
        assert "/kahala/remote-wikis" in html
        assert "var base = box.getAttribute('data-base');" in html
        assert re.search(r"^\s*load\(base\);\s*$", html, re.M), \
            "the picker is defined but never started"
        assert 'id="kahala-remote" data-base="' in html
    monkeypatch.setattr(jamgrafproauth, "can_sign_in",
                        lambda *a, **k: (False, "no client configured"))
    assert "/kahala/remote-wikis" not in _pane(monkeypatch, signed_in=False)


def test_create_it_there_stays_after_a_sync(wiki, monkeypatch):
    """A wiki deleted there after a sync is exactly when a push 404 says to
    press it."""
    wikis.set_link("main", BASE, "main")
    assert 'action="/kahala/create"' in _pane(monkeypatch)
    wikis.record_sync("main", "pull")
    assert 'action="/kahala/create"' in _pane(monkeypatch)


def test_the_clone_form_uses_the_address_the_list_came_from(wiki, monkeypatch):
    # The form's default address comes from the first linked wiki (main); the
    # list comes from the wiki being shown (beaconlight). They must agree.
    wikis.set_link("main", "https://first.example", "main")
    wikis.set_link("beaconlight", "https://second.example", "beacon")
    html = _pane(monkeypatch, wiki_slug="beaconlight")
    assert 'data-base="https://second.example"' in html
    clone = html[html.index('action="/kahala/clone"'):]
    assert 'value="https://second.example"' in clone[:600], \
        "a slug listed from one server would be cloned from another"


# --- the issuer (#114) ---------------------------------------------------------

_OLD = "kahala:https://app.kwirker.com/kc/realms/good-place"
_NEW = "kahala:https://delegate.verinfast.com/kc/realms/good-place"


def _config(monkeypatch, **values):
    monkeypatch.setattr(appconfig, "get",
                        lambda key, default=None: values.get(key, default))


def test_the_default_issuer_is_the_canonical_realm(monkeypatch):
    _config(monkeypatch)
    assert jamgrafproauth.issuer() == \
        "https://delegate.verinfast.com/kc/realms/good-place"


def test_a_sign_in_under_the_old_default_is_moved_not_lost(monkeypatch,
                                                           _no_real_keychain):
    _config(monkeypatch)
    vault = _no_real_keychain
    vault[_OLD] = "refresh-from-before"
    assert jamgrafproauth.signed_in(), "upgrading signed everybody out"
    assert vault.get(_NEW) == "refresh-from-before"
    assert _OLD not in vault, "the old entry was copied, not moved"


def test_a_failed_move_keeps_the_old_entry(monkeypatch, _no_real_keychain):
    from jamgraf import secretstore

    _config(monkeypatch)
    _no_real_keychain[_OLD] = "refresh-from-before"
    monkeypatch.setattr(secretstore, "set_secret", lambda a, s: False)
    assert jamgrafproauth.signed_in()
    assert _no_real_keychain[_OLD] == "refresh-from-before"


def test_sign_out_removes_the_old_entry_too(monkeypatch, _no_real_keychain):
    """Or the next read moves it straight back and the sign-out undoes itself."""
    from jamgraf import secretstore

    _config(monkeypatch)
    _no_real_keychain[_OLD] = "refresh-from-before"
    monkeypatch.setattr(secretstore, "set_secret", lambda a, s: False)
    jamgrafproauth.sign_out()
    assert not jamgrafproauth.signed_in()
    assert _OLD not in _no_real_keychain


def test_a_sign_out_during_the_move_is_not_undone_by_it(monkeypatch,
                                                         _no_real_keychain):
    """The move reads the old entry, then writes the new one. A sign-out landing
    between the two used to be overwritten by that write (review, #120)."""
    import threading

    from jamgraf import secretstore

    _config(monkeypatch)
    vault = _no_real_keychain
    vault[_OLD] = "refresh-from-before"
    blocked = []

    def slow_set(acct, secret):
        t = threading.Thread(target=jamgrafproauth.sign_out)
        t.start()
        t.join(timeout=0.3)
        blocked.append(t.is_alive())     # sign-out must wait for the move
        vault[acct] = secret
        slow_set.thread = t
        return True

    monkeypatch.setattr(secretstore, "set_secret", slow_set)
    jamgrafproauth.signed_in()
    slow_set.thread.join(timeout=5)
    assert blocked == [True], "sign-out ran in the middle of the move"
    assert _NEW not in vault and _OLD not in vault, \
        "the move wrote the token back after sign-out deleted it"


def test_a_chosen_issuer_never_borrows_another_realms_token(monkeypatch,
                                                           _no_real_keychain):
    _config(monkeypatch, kahala_issuer="https://sso.example/realms/other")
    _no_real_keychain[_OLD] = "refresh-from-before"
    assert not jamgrafproauth.signed_in()
    assert _no_real_keychain[_OLD] == "refresh-from-before"


# --- starter wikis (#117) ---------------------------------------------------------


def _shipped_seed_wikis() -> list:
    """SEED_WIKIS as written in config.py -- read, not imported, because the
    suite's own `wiki` fixture replaces it and re-executing the module would
    recompute DATA_DIR and point at a real data folder."""
    import ast
    from pathlib import Path

    tree = ast.parse(Path(config.__file__).read_text())
    for node in ast.walk(tree):
        target = getattr(node, "target", None) or (
            node.targets[0] if isinstance(node, ast.Assign) else None)
        if isinstance(target, ast.Name) and target.id == "SEED_WIKIS":
            return ast.literal_eval(node.value)
    raise AssertionError("SEED_WIKIS is not in config.py")


def test_a_new_install_makes_no_empty_named_wikis(tmp_path, monkeypatch):
    """Empty 'StartupOS' beside a real one on Jamgraf Pro read as broken sync."""
    import threading

    from jamgraf import db

    assert _shipped_seed_wikis() == []
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "WIKIS_DIR", tmp_path / "wikis")
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "waikiki.db")
    monkeypatch.setattr(config, "SEED_WIKIS", _shipped_seed_wikis())
    monkeypatch.setattr(db, "_local", threading.local())

    wikis.ensure_initialized()
    assert [w["slug"] for w in wikis.list_wikis()] == ["main"]
