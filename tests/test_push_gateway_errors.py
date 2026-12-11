"""A push the gateway gave up on is "unconfirmed", never "refused".

Jamgraf Pro imports a push inside the request, behind Google's load balancer.
When that balancer stops waiting it answers 502 (or 504) while the server keeps
importing -- so the old message, "Jamgraf Pro answered 502 to the push: <an
HTML error page>", read as a refusal for a push that had very likely landed,
and told the person nothing about whether trying again would duplicate it.

These pin the honest version: an upload that got a gateway error or no answer
in time says it may have landed and that pushing again is safe (a push only
merges); a gateway error on a request that carried no content (a pull, the
state-vector probe) says nothing changed; and a real server refusal keeps the
server's own words.
"""
from __future__ import annotations

import httpx
import pytest

from jamgraf import jamgrafpro, store, wikis
from tests.test_jamgraf_pro_sync import (  # noqa: F401  (pytest fixtures)
    _no_network_by_default, _no_real_keychain, _signed_in, http)

_LB_PAGE = "<html><body><h1>502 Server Error</h1></body></html>"


def _linked(monkeypatch):
    _signed_in(monkeypatch)
    store.create_page("Local Only", "body")
    wikis.set_link("main", "https://kahala.example", "remote-wiki")


def _v3_peer_then(status: int):
    """A peer that speaks v3, then whose gateway gives up on the upload."""
    from jamgraf.vendor import wiki_interchange as wi

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/wiki-state-vector"):
            return httpx.Response(200, content=wi.WikiStateVector().serialize())
        return httpx.Response(status, text=_LB_PAGE,
                              headers={"content-type": "text/html"})
    return handler


def _assert_unconfirmed(out):
    assert not out["ok"]
    err = out["error"]
    assert "may still have landed" in err, err
    assert "Pushing again is safe" in err, err
    assert "<html" not in err, "the load balancer's page leaked into the message"
    assert "refused" not in err.lower(), "a lost reply was reported as a refusal"


@pytest.mark.parametrize("status", [502, 503, 504])
def test_a_gateway_error_on_an_incremental_push_is_unconfirmed(
        wiki, http, monkeypatch, status):
    _linked(monkeypatch)
    http(_v3_peer_then(status))
    out = jamgrafpro.push("main")
    _assert_unconfirmed(out)
    assert str(status) in out["error"]


def test_a_gateway_error_on_a_whole_wiki_push_is_unconfirmed(wiki, http,
                                                             monkeypatch):
    _linked(monkeypatch)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/wiki-state-vector"):
            return httpx.Response(404, json={"detail": "Not Found"})  # old peer
        return httpx.Response(502, text=_LB_PAGE)
    seen = http(handler)
    out = jamgrafpro.push("main")
    assert any(r.url.path.endswith("/snapshot") for r in seen), \
        "the whole-wiki path was never exercised"
    _assert_unconfirmed(out)


def test_no_answer_in_time_on_a_push_is_unconfirmed(wiki, http, monkeypatch):
    _linked(monkeypatch)
    from jamgraf.vendor import wiki_interchange as wi

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/wiki-state-vector"):
            return httpx.Response(200, content=wi.WikiStateVector().serialize())
        raise httpx.ReadTimeout("timed out", request=request)
    http(handler)
    out = jamgrafpro.push("main")
    _assert_unconfirmed(out)
    assert "Couldn't reach" not in out["error"], \
        "the host answered the connect; it was the reply that never came"


def test_a_gateway_error_before_anything_is_sent_says_nothing_changed(
        wiki, http, monkeypatch):
    """The probe carries no content, so here "nothing changed" is the truth."""
    _linked(monkeypatch)
    seen = http(lambda r: httpx.Response(502, text=_LB_PAGE))
    out = jamgrafpro.push("main")
    assert not out["ok"]
    assert "may still have landed" not in out["error"]
    assert "Nothing changed here" in out["error"]
    assert "trying again is safe" in out["error"]
    assert "<html" not in out["error"]
    assert not any(r.url.path.endswith(("/snapshot", "/wiki-updates"))
                   for r in seen), "a gateway error on the probe sent the wiki"


def test_a_gateway_error_on_a_pull_says_nothing_changed(wiki, http, monkeypatch):
    _linked(monkeypatch)
    http(lambda r: httpx.Response(504, text=_LB_PAGE))
    out = jamgrafpro.pull("main")
    assert not out["ok"]
    assert "504" in out["error"] and "Nothing changed here" in out["error"]
    assert "may still have landed" not in out["error"]


def test_a_real_server_error_keeps_the_servers_words(wiki, http, monkeypatch):
    _linked(monkeypatch)
    http(_v3_peer_then(500))
    out = jamgrafpro.push("main")
    assert not out["ok"]
    assert "may still have landed" not in out["error"]
    assert "500" in out["error"]


def test_the_client_waits_longer_than_the_servers_load_balancer():
    """Give up first and a push that is still landing reads as unreachable."""
    assert jamgrafpro._TIMEOUT.read > 600
