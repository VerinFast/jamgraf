"""A link chooses its own sign-in server (issue #95).

A link names its own Jamgraf Pro; the sign-in used to be one per install, so
"choose where to upload" came with "but only as the one identity this app has".
The Keychain was always keyed by issuer, so several sign-ins could coexist --
what was missing is a way to say which one a request needs, and the guarantee
that matters most: a token minted by one server's realm is never sent to a
Jamgraf Pro that uses another.
"""
import httpx
import pytest
from fastapi.testclient import TestClient

from jamgraf import appconfig, kahala, kahalaauth, wikis
from jamgraf.api import app
from tests.test_kahala_sync import (  # noqa: F401  (pytest fixtures)
    _no_network_by_default, _no_real_keychain, http)
from tests.test_jamgraf_pro_workspace import _run_picker

HOME = "https://kc.home/realms/gp"            # the install-wide default here
OTHER = "https://kc.other/realms/theirs"     # what the other server uses
BASE = "https://jamgraf.example"
ELSEWHERE = "https://pro.elsewhere.example"

_REAL_ADVERTISED = kahalaauth.advertised_issuer


@pytest.fixture(autouse=True)
def _home(monkeypatch):
    monkeypatch.setattr(kahalaauth, "issuer", lambda: HOME)


def _discovery(monkeypatch):
    """Undo the shared fixture's "nothing advertised" stub for this test."""
    monkeypatch.setattr(kahalaauth, "advertised_issuer", _REAL_ADVERTISED)


def _metadata(base, issuer, resource=None):
    return httpx.Response(200, json={
        "resource": resource or f"{base}/api/mcp",
        "authorization_servers": [issuer]})


def _tokens(monkeypatch):
    """One access token per realm, and a record of which realm was asked."""
    asked = []

    def token(iss=None, *a, **k):
        asked.append(iss or HOME)
        return {HOME: "token-home", OTHER: "token-other"}.get(iss or HOME)
    monkeypatch.setattr(kahalaauth, "access_token", token)
    return asked


# --- discovery ----------------------------------------------------------------


def test_a_server_names_its_own_sign_in(http, monkeypatch):
    _discovery(monkeypatch)
    seen = http(lambda r: _metadata(ELSEWHERE, OTHER + "/"))
    assert kahalaauth.advertised_issuer(ELSEWHERE) == OTHER
    assert [r.url.path for r in seen] == ["/.well-known/oauth-protected-resource"]
    assert "authorization" not in seen[0].headers, "discovery carries no token"


@pytest.mark.parametrize("answer", [
    httpx.Response(303, headers={"location": "/auth/login"}),   # older server
    httpx.Response(404),
    # a redirect is never an answer, however convincing its body
    httpx.Response(302, headers={"location": "https://kc.evil/"}, json={
        "resource": ELSEWHERE + "/api/mcp", "authorization_servers": [OTHER]}),
    httpx.Response(200, text="not json"),
    _metadata("https://somewhere.else", OTHER),                 # not about this server
    _metadata(ELSEWHERE, "http://kc.other/realms/theirs"),      # not https
    httpx.Response(200, json={"resource": ELSEWHERE + "/api/mcp",
                              "authorization_servers": "nope"}),
])
def test_anything_short_of_a_clear_answer_is_nothing(http, monkeypatch, answer):
    _discovery(monkeypatch)
    seen = http(lambda r: answer)
    assert kahalaauth.advertised_issuer(ELSEWHERE) == ""
    assert len(seen) == 1, "a redirect was followed"


def test_the_pane_never_asks_the_network(http, monkeypatch):
    _discovery(monkeypatch)
    seen = http(lambda r: _metadata(ELSEWHERE, OTHER))
    assert kahalaauth.advertised_issuer(ELSEWHERE, cached_only=True) == ""
    assert not seen
    kahalaauth.advertised_issuer(ELSEWHERE)
    assert kahalaauth.advertised_issuer(ELSEWHERE, cached_only=True) == OTHER
    assert len(seen) == 1


# --- which realm a request needs ----------------------------------------------


def test_precedence_configured_then_recorded_then_advertised_then_default(
        wiki, http, monkeypatch):
    _discovery(monkeypatch)
    http(lambda r: _metadata(BASE, "https://kc.advertised/realms/x"))
    assert kahala.issuer_for(BASE) == HOME                       # nothing known
    assert kahala.issuer_for(BASE, discover=True) == "https://kc.advertised/realms/x"
    wikis.set_link("main", BASE, "notes", issuer="https://kc.recorded/realms/y")
    assert kahala.issuer_for(BASE) == "https://kc.recorded/realms/y"
    monkeypatch.setattr(appconfig, "get", lambda k, d=None: (
        {BASE + "/": "https://kc.configured/realms/z/"} if k == "kahala_issuers" else d))
    assert kahala.issuer_for(BASE) == "https://kc.configured/realms/z"


def test_a_link_made_before_95_keeps_the_install_wide_sign_in(wiki, http, monkeypatch):
    asked = _tokens(monkeypatch)
    wikis.set_link("main", BASE, "notes")                        # no issuer recorded
    http(lambda r: httpx.Response(200, content=b""))
    kahala._ready("main")
    assert asked == [HOME]


def test_linking_records_what_the_server_advertised(wiki, http, monkeypatch):
    _discovery(monkeypatch)
    asked = _tokens(monkeypatch)

    def handler(request):
        if request.url.path.startswith("/.well-known/"):
            return _metadata(ELSEWHERE, OTHER)
        return httpx.Response(200, json={})
    http(handler)
    assert kahala.link("main", ELSEWHERE, "notes")["ok"]
    assert wikis.get_link("main")["issuer"] == OTHER
    assert asked == [OTHER]
    assert kahala.status("main")["issuer"] == OTHER


def test_a_token_goes_only_to_the_server_whose_realm_minted_it(wiki, http, monkeypatch):
    """The guarantee that matters: two links, two realms, no crossing."""
    _tokens(monkeypatch)
    wikis.create_wiki("Theirs")
    wikis.set_link("main", BASE, "notes")
    wikis.set_link("theirs", ELSEWHERE, "notes", issuer=OTHER)
    sent = []

    def handler(request):
        sent.append((request.url.host, request.headers.get("authorization")))
        return httpx.Response(500)
    http(handler)
    kahala.push("main")
    kahala.push("theirs")
    by_host = {host: auth for host, auth in sent}
    assert by_host == {"jamgraf.example": "Bearer token-home",
                       "pro.elsewhere.example": "Bearer token-other"}


def test_relinking_without_discovery_keeps_the_recorded_issuer(wiki):
    wikis.set_link("main", BASE, "notes", issuer=OTHER)
    wikis.set_link("main", BASE, "renamed")
    assert wikis.get_link("main")["issuer"] == OTHER
    wikis.set_link("main", ELSEWHERE, "notes")            # another server: forget it
    assert "issuer" not in wikis.get_link("main")


def test_signed_out_names_the_server_that_is_missing(wiki, http, monkeypatch):
    monkeypatch.setattr(kahalaauth, "access_token", lambda *a, **k: None)
    wikis.set_link("main", ELSEWHERE, "notes", issuer=OTHER)
    out = kahala.push("main")
    assert not out["ok"] and OTHER in out["error"]
    listed = kahala.remote_wikis(ELSEWHERE, confirmed=True)
    assert listed["signed_out"] and listed["issuer"] == OTHER


# --- the credential side ------------------------------------------------------


def test_sign_ins_to_two_realms_live_side_by_side(_no_real_keychain):
    vault = _no_real_keychain
    vault[f"kahala:{HOME}"] = "refresh-home"
    vault[f"kahala:{OTHER}"] = "refresh-other"
    assert kahalaauth.signed_in() and kahalaauth.signed_in(OTHER)
    kahalaauth.sign_out(OTHER)
    assert kahalaauth.signed_in(HOME) and not kahalaauth.signed_in(OTHER)
    assert vault == {f"kahala:{HOME}": "refresh-home"}


def test_a_sign_in_completes_at_the_realm_it_began_at(http, monkeypatch,
                                                      _no_real_keychain):
    monkeypatch.setattr(kahalaauth.secretstore, "available", lambda: True)
    hosts = []

    def handler(request):
        hosts.append(request.url.host)
        if request.url.path.endswith("/.well-known/openid-configuration"):
            root = f"https://{request.url.host}"
            return httpx.Response(200, json={
                "authorization_endpoint": root + "/auth",
                "token_endpoint": root + "/token"})
        return httpx.Response(200, json={"access_token": "a", "refresh_token": "r",
                                         "expires_in": 60})
    http(handler)
    url, state = kahalaauth.begin(iss=OTHER)
    assert url.startswith("https://kc.other/auth?")
    assert kahalaauth.complete("code", state)["ok"]
    assert set(hosts) == {"kc.other"}, "part of the sign-in went to another realm"
    assert _no_real_keychain == {f"kahala:{OTHER}": "r"}


def test_retired_default_names_never_feed_another_realm(_no_real_keychain):
    _no_real_keychain[f"kahala:{kahalaauth.RETIRED_DEFAULT_ISSUERS[0]}"] = "old"
    assert not kahalaauth.signed_in(OTHER)


# --- the routes ---------------------------------------------------------------


def _client():
    return TestClient(app, client=("127.0.0.1", 1))


def test_the_sign_in_button_starts_the_wikis_own_sign_in(wiki, monkeypatch):
    began = []
    monkeypatch.setattr(kahalaauth, "begin", lambda next_url="", external=False,
                        iss=None: began.append(iss) or ("https://kc/auth", "s"))
    wikis.set_link("main", ELSEWHERE, "notes", issuer=OTHER)
    with _client() as c:
        c.get("/kahala/signin?wiki=main", follow_redirects=False)
        c.get("/kahala/signin", params={"wiki": "main", "base": BASE},
              follow_redirects=False)
        r = c.get("/kahala/signin", params={"wiki": "main", "base": "http://x.example",
                                            "shell": "desktop"})
    assert began == [OTHER, HOME]
    assert r.status_code == 400 and "https" in r.json()["error"]


def test_signing_out_of_one_wiki_leaves_the_other_sign_in(wiki, _no_real_keychain):
    _no_real_keychain[f"kahala:{HOME}"] = "refresh-home"
    _no_real_keychain[f"kahala:{OTHER}"] = "refresh-other"
    wikis.set_link("main", ELSEWHERE, "notes", issuer=OTHER)
    with _client() as c:
        c.post("/kahala/signout", data={"wiki": "main"}, follow_redirects=False)
        assert not c.get("/kahala/state?wiki=main").json()["signed_in"]
        assert c.get("/kahala/state", params={"wiki": "main", "base": BASE}
                     ).json()["signed_in"]
    assert _no_real_keychain == {f"kahala:{HOME}": "refresh-home"}


def test_the_pane_says_whose_sign_in_this_is(wiki, monkeypatch):
    monkeypatch.setattr(kahalaauth, "signed_in", lambda *a, **k: True)
    wikis.set_link("main", ELSEWHERE, "notes", issuer=OTHER)
    with _client() as c:
        body = c.get("/kahala?wiki=main").text
    assert OTHER in body and HOME in body
    assert "separate sign-in from the one other wikis use" in body


def test_the_picker_offers_the_sign_in_an_address_needs(wiki, monkeypatch):
    gone = {"ok": False, "signed_out": True, "issuer": OTHER,
            "error": f"You aren't signed in to {OTHER}."}
    out = _run_picker(monkeypatch, "", answers={"": gone, "acme": gone, "beta": gone})
    [(text, href)] = out["first"]["signin_links"]
    assert text == f"Sign in to {OTHER}"
    assert href.startswith("/kahala/signin?wiki=main&base=https%3A%2F%2F")


def test_a_sign_in_link_cannot_aim_this_app_at_an_address(wiki, http, monkeypatch):
    """GET has no same-origin check: a page could link here with any ``base``.
    An address this install hasn't used is never contacted from this route."""
    _discovery(monkeypatch)
    seen = http(lambda r: _metadata(ELSEWHERE, OTHER))
    monkeypatch.setattr(kahalaauth, "begin", lambda next_url="", external=False,
                        iss=None: ("https://kc/auth", "s"))
    with _client() as c:
        c.get("/kahala/signin", params={"wiki": "main", "base": ELSEWHERE},
              follow_redirects=False)
        c.get("/kahala/state", params={"wiki": "main", "base": ELSEWHERE})
    assert not seen
