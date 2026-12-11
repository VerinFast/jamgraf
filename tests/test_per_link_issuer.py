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

from jamgraf import appconfig, jamgrafpro, jamgrafproauth, wikis
from jamgraf.api import app
from tests.test_jamgraf_pro_sync import (  # noqa: F401  (pytest fixtures)
    _no_network_by_default, _no_real_keychain, http)
from tests.test_jamgraf_pro_workspace import _run_picker

HOME = "https://kc.home/realms/gp"            # the install-wide default here
OTHER = "https://kc.elsewhere.example/realms/theirs"   # what the other server uses
BASE = "https://jamgraf.example"
ELSEWHERE = "https://pro.elsewhere.example"

_REAL_ADVERTISED = jamgrafproauth.advertised_issuer


@pytest.fixture(autouse=True)
def _home(monkeypatch):
    monkeypatch.setattr(jamgrafproauth, "issuer", lambda: HOME)


def _discovery(monkeypatch):
    """Undo the shared fixture's "nothing advertised" stub for this test."""
    monkeypatch.setattr(jamgrafproauth, "advertised_issuer", _REAL_ADVERTISED)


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
    monkeypatch.setattr(jamgrafproauth, "access_token", token)
    return asked


# --- discovery ----------------------------------------------------------------


def test_a_server_names_its_own_sign_in(http, monkeypatch):
    _discovery(monkeypatch)
    seen = http(lambda r: _metadata(ELSEWHERE, OTHER + "/"))
    assert jamgrafproauth.advertised_issuer(ELSEWHERE) == OTHER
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
    assert jamgrafproauth.advertised_issuer(ELSEWHERE) == ""
    assert len(seen) == 1, "a redirect was followed"


def test_the_pane_never_asks_the_network(http, monkeypatch):
    _discovery(monkeypatch)
    seen = http(lambda r: _metadata(ELSEWHERE, OTHER))
    assert jamgrafproauth.advertised_issuer(ELSEWHERE, cached_only=True) == ""
    assert not seen
    jamgrafproauth.advertised_issuer(ELSEWHERE)
    assert jamgrafproauth.advertised_issuer(ELSEWHERE, cached_only=True) == OTHER
    assert len(seen) == 1


# --- which realm a request needs ----------------------------------------------


def test_precedence_configured_then_recorded_then_advertised_then_default(
        wiki, http, monkeypatch):
    _discovery(monkeypatch)
    http(lambda r: _metadata(BASE, "https://sso.jamgraf.example/realms/x"))
    assert jamgrafpro.issuer_for(BASE) == HOME                       # nothing known
    assert jamgrafpro.issuer_for(BASE, discover=True) == "https://sso.jamgraf.example/realms/x"
    wikis.set_link("main", BASE, "notes", issuer="https://kc.recorded/realms/y")
    assert jamgrafpro.issuer_for(BASE) == "https://kc.recorded/realms/y"
    monkeypatch.setattr(appconfig, "get", lambda k, d=None: (
        {BASE + "/": "https://kc.configured/realms/z/"} if k == "kahala_issuers" else d))
    assert jamgrafpro.issuer_for(BASE) == "https://kc.configured/realms/z"


def test_a_link_made_before_95_keeps_the_install_wide_sign_in(wiki, http, monkeypatch):
    asked = _tokens(monkeypatch)
    wikis.set_link("main", BASE, "notes")                        # no issuer recorded
    http(lambda r: httpx.Response(200, content=b""))
    jamgrafpro._ready("main")
    assert asked == [HOME]


def test_linking_records_what_the_server_advertised(wiki, http, monkeypatch):
    _discovery(monkeypatch)
    asked = _tokens(monkeypatch)

    def handler(request):
        if request.url.path.startswith("/.well-known/"):
            return _metadata(ELSEWHERE, OTHER)
        return httpx.Response(200, json={})
    http(handler)
    assert jamgrafpro.link("main", ELSEWHERE, "notes")["ok"]
    assert wikis.get_link("main")["issuer"] == OTHER
    assert asked == [OTHER]
    assert jamgrafpro.status("main")["issuer"] == OTHER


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
    jamgrafpro.push("main")
    jamgrafpro.push("theirs")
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
    monkeypatch.setattr(jamgrafproauth, "access_token", lambda *a, **k: None)
    wikis.set_link("main", ELSEWHERE, "notes", issuer=OTHER)
    out = jamgrafpro.push("main")
    assert not out["ok"] and OTHER in out["error"]
    listed = jamgrafpro.remote_wikis(ELSEWHERE, confirmed=True)
    assert listed["signed_out"] and listed["issuer"] == OTHER


# --- the credential side ------------------------------------------------------


def test_sign_ins_to_two_realms_live_side_by_side(_no_real_keychain):
    vault = _no_real_keychain
    vault[f"kahala:{HOME}"] = "refresh-home"
    vault[f"kahala:{OTHER}"] = "refresh-other"
    assert jamgrafproauth.signed_in() and jamgrafproauth.signed_in(OTHER)
    jamgrafproauth.sign_out(OTHER)
    assert jamgrafproauth.signed_in(HOME) and not jamgrafproauth.signed_in(OTHER)
    assert vault == {f"kahala:{HOME}": "refresh-home"}


def test_a_sign_in_completes_at_the_realm_it_began_at(http, monkeypatch,
                                                      _no_real_keychain):
    monkeypatch.setattr(jamgrafproauth.secretstore, "available", lambda: True)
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
    url, state = jamgrafproauth.begin(iss=OTHER)
    assert url.startswith("https://kc.elsewhere.example/auth?")
    assert jamgrafproauth.complete("code", state)["ok"]
    assert set(hosts) == {"kc.elsewhere.example"}, "part of the sign-in went to another realm"
    assert _no_real_keychain == {f"kahala:{OTHER}": "r"}


def test_retired_default_names_never_feed_another_realm(_no_real_keychain):
    _no_real_keychain[f"kahala:{jamgrafproauth.RETIRED_DEFAULT_ISSUERS[0]}"] = "old"
    assert not jamgrafproauth.signed_in(OTHER)


# --- the routes ---------------------------------------------------------------


def _client():
    return TestClient(app, client=("127.0.0.1", 1))


def test_the_sign_in_button_starts_the_wikis_own_sign_in(wiki, monkeypatch):
    began = []
    monkeypatch.setattr(jamgrafproauth, "begin", lambda next_url="", external=False,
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
    monkeypatch.setattr(jamgrafproauth, "signed_in", lambda *a, **k: True)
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
    from urllib.parse import parse_qs, urlsplit
    from tests.test_jamgraf_pro_workspace import BASE as PICKED
    query = parse_qs(urlsplit(href).query)
    assert query == {"wiki": ["main"], "base": [PICKED]}, \
        "the sign-in link names a different server from the one listed"


def test_a_sign_in_link_cannot_aim_this_app_at_an_address(wiki, http, monkeypatch):
    """GET has no same-origin check: a page could link here with any ``base``.
    An address this install hasn't used is never contacted from this route."""
    _discovery(monkeypatch)
    monkeypatch.setattr(jamgrafproauth.secretstore, "available", lambda: True)

    def handler(request):
        if request.url.path.endswith("/.well-known/openid-configuration"):
            root = f"https://{request.url.host}"
            return httpx.Response(200, json={"authorization_endpoint": root + "/auth",
                                             "token_endpoint": root + "/token"})
        return _metadata(ELSEWHERE, OTHER)
    seen = http(handler)
    with _client() as c:
        out = c.get("/kahala/signin", params={"wiki": "main", "base": ELSEWHERE},
                    follow_redirects=False)
        c.get("/kahala/state", params={"wiki": "main", "base": ELSEWHERE})
    hosts = {r.url.host for r in seen}
    assert "pro.elsewhere.example" not in hosts, "the route asked a caller-chosen address"
    assert hosts <= {"kc.home"}, hosts
    assert out.headers.get("location", "").startswith("https://kc.home/auth?"), \
        "the sign-in did not start at the install's own realm"


# --- review follow-ups ----------------------------------------------------------


@pytest.mark.parametrize("named", [
    "https://10.0.0.5/realms/x",                 # a private address
    "https://127.0.0.1/realms/x",
    "https://[::1]/realms/x",
    "https://localhost/realms/x",
    "https://intranet.corp/realms/x",            # nowhere near the server
    "https://kc.evil.example/realms/x",
])
def test_a_server_cannot_aim_this_app_somewhere_else(http, monkeypatch, named):
    _discovery(monkeypatch)
    http(lambda r: _metadata(ELSEWHERE, named))
    assert jamgrafproauth.advertised_issuer(ELSEWHERE) == ""


def test_a_realm_cannot_send_the_code_to_another_host(http, monkeypatch):
    http(lambda r: httpx.Response(200, json={
        "authorization_endpoint": "https://kc.elsewhere.example/auth",
        "token_endpoint": "https://10.0.0.5/token"}))
    with pytest.raises(ValueError, match="another host"):
        jamgrafproauth._discover(OTHER)


def test_metadata_for_another_deployment_on_the_same_host_is_not_this_ones(
        http, monkeypatch):
    _discovery(monkeypatch)
    here = "https://shared.example/team-a"
    http(lambda r: _metadata(here, "https://kc.shared.example/realms/b",
                             resource="https://shared.example/team-b/api/mcp"))
    assert jamgrafproauth.advertised_issuer(here) == ""
    jamgrafproauth.forget()
    http(lambda r: _metadata(here, "https://kc.shared.example/realms/a",
                             resource="https://shared.example/team-a/api/mcp"))
    assert jamgrafproauth.advertised_issuer(here) == "https://kc.shared.example/realms/a"


def test_a_server_that_did_not_answer_is_asked_again(http, monkeypatch):
    _discovery(monkeypatch)
    calls = []

    def handler(request):
        calls.append(1)
        if len(calls) == 1:
            raise httpx.ConnectError("tunnel")
        return _metadata(ELSEWHERE, OTHER)
    http(handler)
    assert jamgrafproauth.advertised_issuer(ELSEWHERE) == ""
    assert jamgrafproauth.advertised_issuer(ELSEWHERE) == OTHER


def test_a_server_that_moved_realm_is_noticed(http, monkeypatch):
    _discovery(monkeypatch)
    now = [1000.0]
    monkeypatch.setattr(jamgrafproauth.time, "time", lambda: now[0])
    answer = [OTHER]
    http(lambda r: _metadata(ELSEWHERE, answer[0]))
    assert jamgrafproauth.advertised_issuer(ELSEWHERE) == OTHER
    answer[0] = "https://id.elsewhere.example/realms/new"
    assert jamgrafproauth.advertised_issuer(ELSEWHERE) == OTHER          # still fresh
    now[0] += jamgrafproauth._ADVERTISED_HIT_TTL + 1
    assert jamgrafproauth.advertised_issuer(ELSEWHERE) == answer[0]


def test_relinking_records_the_realm_it_used(wiki, http, monkeypatch):
    _discovery(monkeypatch)
    asked = _tokens(monkeypatch)
    wikis.set_link("main", ELSEWHERE, "notes", issuer=OTHER)

    def handler(request):
        if request.url.path.startswith("/.well-known/"):
            return _metadata(ELSEWHERE, "https://id.elsewhere.example/realms/new")
        return httpx.Response(200, json={})
    http(handler)
    assert jamgrafpro.link("main", ELSEWHERE, "notes")["ok"]
    assert asked == [OTHER]
    assert wikis.get_link("main")["issuer"] == OTHER, \
        "the link records a realm other than the one it was made with"


def test_a_realm_learned_from_another_link_outlives_it(wiki, http, monkeypatch):
    _tokens(monkeypatch)
    http(lambda r: httpx.Response(200, json={}))
    other = wikis.create_wiki("Second")
    wikis.set_link(other, ELSEWHERE, "theirs", issuer=OTHER)
    assert jamgrafpro.link("main", ELSEWHERE, "notes")["ok"]
    wikis.clear_link(other)
    assert jamgrafpro.issuer_for(ELSEWHERE, wikis.get_link("main")) == OTHER


def test_sync_readiness_is_judged_by_the_realms_links_use(wiki, monkeypatch):
    from jamgraf import capabilities
    monkeypatch.setattr(jamgrafproauth.secretstore, "available", lambda: True)
    monkeypatch.setattr(jamgrafproauth, "can_sign_in", lambda *a, **k: (True, ""))
    wikis.set_link("main", ELSEWHERE, "notes", issuer=OTHER)
    held = set()
    monkeypatch.setattr(jamgrafproauth, "signed_in", lambda iss=None: (iss or HOME) in held)
    held.add(OTHER)
    assert capabilities._kahala_sync()["state"] == capabilities.OK
    held.clear(); held.add(HOME)
    cap = capabilities._kahala_sync()
    assert cap["state"] == capabilities.DEGRADED and OTHER in cap["reason"]


def _rotating_realm(monkeypatch, store, posted, gate=None):
    """A realm that rotates the refresh token and rejects a spent one."""
    monkeypatch.setattr(jamgrafproauth, "_discover", lambda iss=None: {})
    spent = set()

    def post(form, meta):
        posted.append(form["refresh_token"])
        if gate:
            gate.wait(5)
        if form["refresh_token"] in spent:
            raise jamgrafproauth.GrantRejected("Token is not active")
        spent.add(form["refresh_token"])
        return {"access_token": "a-" + form["refresh_token"],
                "refresh_token": form["refresh_token"] + "+", "expires_in": 300}
    monkeypatch.setattr(jamgrafproauth, "_post_token", post)


def test_two_refreshes_at_once_do_not_sign_out(monkeypatch, _no_real_keychain):
    import threading
    store = _no_real_keychain
    store[f"kahala:{HOME}"] = "r1"
    posted = []
    gate = threading.Event()
    _rotating_realm(monkeypatch, store, posted, gate)
    got = []
    threads = [threading.Thread(target=lambda: got.append(jamgrafproauth.access_token()))
               for _ in range(2)]
    for t in threads:
        t.start()
    gate.set()
    for t in threads:
        t.join(10)
    assert got == ["a-r1", "a-r1"]
    assert posted == ["r1"], "the same refresh token was spent twice"
    assert store[f"kahala:{HOME}"] == "r1+"


def test_a_sign_out_during_a_refresh_stays_signed_out(monkeypatch, _no_real_keychain):
    import threading
    store = _no_real_keychain
    store[f"kahala:{HOME}"] = "r1"
    posted = []
    gate = threading.Event()
    _rotating_realm(monkeypatch, store, posted, gate)
    t = threading.Thread(target=jamgrafproauth.access_token)
    t.start()
    while not posted:
        pass
    out = threading.Thread(target=jamgrafproauth.sign_out)
    out.start()
    out.join(0.3)                     # give it every chance to go first
    gate.set()
    t.join(10)
    out.join(10)
    assert f"kahala:{HOME}" not in store, "the refresh wrote the sign-in back"
    assert not jamgrafproauth.signed_in()
