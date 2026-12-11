"""Linked is not synced (issue #101), and the server is called Jamgraf Pro (#116).

"Linked" used to be the whole status line, so a wiki linked an hour ago and one
synced for months rendered identically -- and an empty local wiki with a link
read as "the remote is empty too" when nothing had ever been pulled. These tests
pin that a transfer is recorded only when it succeeds, that "never pulled" is
said outright, and that a link made before the record existed is NOT called
"never pulled" (that would be a new false statement in place of the old one).

The fixtures are the sync suite's own: no real Keychain, no real network.
"""
from __future__ import annotations

import re

import httpx
import pytest

from jamgraf import db, jamgrafpro, jamgrafproauth, store, wikis
from tests.test_jamgraf_pro_sync import (  # noqa: F401  (pytest fixtures)
    _bundle_of, _no_network_by_default, _no_real_keychain, _signed_in, http)

REMOTE = ("https://kahala.example", "remote-wiki")


def _remote_bundle() -> bytes:
    other = wikis.create_wiki("Remote Source")
    token = db.current_wiki.set(other)
    try:
        db.init_db()
        store.create_page("From The Server", "arrived from the server")
    finally:
        db.current_wiki.reset(token)
    return _bundle_of(other)


def _make_legacy(slug: str) -> None:
    """A link exactly as a pre-#101 install recorded it: no stamps at all."""
    with wikis._lock:
        reg = wikis._load()
        for w in reg["wikis"]:
            if w["slug"] == slug:
                w["kahala"] = {"base_url": REMOTE[0], "remote": REMOTE[1]}
        wikis._save(reg)


def _pane(monkeypatch, wiki_slug="main") -> str:
    from fastapi.testclient import TestClient
    from jamgraf.api import app

    monkeypatch.setattr(jamgrafproauth, "signed_in", lambda *a, **k: True)
    with TestClient(app, client=("127.0.0.1", 12345)) as client:
        out = client.get(f"/kahala?wiki={wiki_slug}")
    assert out.status_code == 200
    return out.text


# --- what gets recorded -------------------------------------------------------


def test_a_fresh_link_is_tracked_and_never_pulled(wiki):
    jamgrafpro.link("main", *REMOTE)
    st = jamgrafpro.status("main")
    assert st["linked"] and st["tracked"]
    assert st["linked_at"], "a new link carries no record of when it was made"
    assert st["last_pull"] == "" and st["last_push"] == ""


def test_a_successful_pull_is_recorded(wiki, http, monkeypatch):
    _signed_in(monkeypatch)
    payload = _remote_bundle()
    jamgrafpro.link("main", *REMOTE)
    http(lambda r: httpx.Response(200, content=payload))

    out = jamgrafpro.pull("main")
    assert out["ok"], out.get("error")
    st = jamgrafpro.status("main")
    assert st["last_pull"], "a pull that worked left no record"
    assert st["last_push"] == "", "a pull was recorded as a push"


def test_a_successful_push_is_recorded_as_a_push_only(wiki, http, monkeypatch):
    _signed_in(monkeypatch)
    jamgrafpro.link("main", *REMOTE)
    http(lambda r: httpx.Response(200, json={"pages": 1}))

    out = jamgrafpro.push("main", full=True)
    assert out["ok"], out.get("error")
    st = jamgrafpro.status("main")
    assert st["last_push"]
    assert st["last_pull"] == "", \
        "a push was taken as evidence that something had been pulled"


@pytest.mark.parametrize("failure", [
    lambda r: httpx.Response(404, json={"detail": "No such wiki"}),
    lambda r: httpx.Response(401, json={"detail": "expired"}),
    lambda r: (_ for _ in ()).throw(httpx.ConnectError("no route to host")),
])
def test_a_failed_transfer_records_nothing(wiki, http, monkeypatch, failure):
    """The bug was a status that implied content had moved. A refusal must not."""
    _signed_in(monkeypatch)
    jamgrafpro.link("main", *REMOTE)
    http(failure)

    assert not jamgrafpro.pull("main")["ok"]
    assert not jamgrafpro.push("main")["ok"]
    st = jamgrafpro.status("main")
    assert st["last_pull"] == "" and st["last_push"] == ""


def test_a_clone_counts_as_a_first_pull(wiki, http, monkeypatch):
    _signed_in(monkeypatch)
    payload = _remote_bundle()
    http(lambda r: httpx.Response(200, content=payload))

    out = jamgrafpro.clone(*REMOTE, "My Clone")
    assert out["ok"], out.get("error")
    st = jamgrafpro.status(out["wiki"])
    assert st["last_pull"], \
        "a freshly cloned wiki would read 'never pulled' beside its pages"


def test_relinking_the_same_remote_keeps_the_history(wiki):
    jamgrafpro.link("main", *REMOTE)
    wikis.record_sync("main", "pull")
    before = jamgrafpro.status("main")
    jamgrafpro.link("main", *REMOTE)
    after = jamgrafpro.status("main")
    assert after["last_pull"] == before["last_pull"]
    assert after["linked_at"] == before["linked_at"]


def test_pointing_the_link_elsewhere_drops_the_history(wiki):
    """A pull of one remote wiki says nothing about another."""
    jamgrafpro.link("main", *REMOTE)
    wikis.record_sync("main", "pull")
    wikis.record_sync("main", "push")
    jamgrafpro.link("main", REMOTE[0], "a-different-wiki")
    st = jamgrafpro.status("main")
    assert st["last_pull"] == "" and st["last_push"] == "", \
        "the new link inherited a sync that happened against another wiki"


def test_recording_against_an_unlinked_wiki_is_a_no_op(wiki):
    assert wikis.record_sync("main", "pull") is False
    assert wikis.get_link("main") is None, \
        "recording a sync brought a forgotten link back"


def test_only_pull_and_push_are_recordable(wiki):
    jamgrafpro.link("main", *REMOTE)
    with pytest.raises(ValueError):
        wikis.record_sync("main", "clone")


def test_a_link_from_before_the_record_is_not_called_never_pulled(wiki):
    _make_legacy("main")
    st = jamgrafpro.status("main")
    assert st["linked"] and not st["tracked"]
    assert st["linked_at"] == "" and st["last_pull"] == ""


# --- what the pane says -------------------------------------------------------


def test_the_pane_says_never_pulled_outright(wiki, monkeypatch):
    jamgrafpro.link("main", *REMOTE)
    html = _pane(monkeypatch)
    assert "Never pulled." in html
    assert "Never pushed." in html
    # The table of every link says it too: it had the same gap.
    assert "never pulled" in html


def test_the_pane_says_when_it_was_last_pulled(wiki, monkeypatch):
    jamgrafpro.link("main", *REMOTE)
    wikis.record_sync("main", "pull")
    text = " ".join(_visible(_pane(monkeypatch)).split())
    assert "Last pulled just now" in text
    assert "Never pulled" not in text


def test_the_pane_does_not_call_an_old_link_never_pulled(wiki, monkeypatch):
    _make_legacy("main")
    html = _pane(monkeypatch)
    assert "No pull on record" in html
    assert "Never pulled" not in html and "never pulled" not in html, \
        "a link that may have been pulled for months is called never pulled"


# --- the name (issue #116) ----------------------------------------------------


def _visible(html: str) -> str:
    """What a person reads: no scripts, no tags, no attribute values."""
    html = re.sub(r"<script\b.*?</script>", " ", html, flags=re.S)
    return re.sub(r"<[^>]+>", " ", html)


@pytest.mark.parametrize("state", ["signed-out", "unlinked", "linked"])
def test_the_pane_says_jamgraf_pro_not_kahala(wiki, monkeypatch, state):
    from fastapi.testclient import TestClient
    from jamgraf.api import app

    monkeypatch.setattr(jamgrafproauth, "signed_in", lambda *a, **k: state != "signed-out")
    if state == "linked":
        jamgrafpro.link("main", *REMOTE)
    with TestClient(app, client=("127.0.0.1", 12345)) as client:
        text = _visible(client.get("/kahala?wiki=main").text)
    assert "Jamgraf Pro" in text
    # Named once, so a reader who knew the old name knows it's the same thing.
    leftovers = re.findall(r"\bKahala\b", text.replace("formerly Kahala", ""))
    assert not leftovers, f"the old name is still shown: {len(leftovers)}x"


def test_refusals_name_jamgraf_pro(wiki, http, monkeypatch):
    _signed_in(monkeypatch)
    jamgrafpro.link("main", *REMOTE)
    http(lambda r: httpx.Response(403, json={"detail": "forbidden"}))
    out = jamgrafpro.push("main")
    assert "Jamgraf Pro" in out["error"] and "Kahala" not in out["error"]


# --- review follow-ups (PR #119) ----------------------------------------------


def test_a_relink_mid_transfer_does_not_stamp_the_new_remote(wiki, http,
                                                              monkeypatch):
    """The push went to the old remote; the new one was never contacted."""
    _signed_in(monkeypatch)
    jamgrafpro.link("main", *REMOTE)

    def respond(request):
        jamgrafpro.link("main", REMOTE[0], "a-different-wiki")   # meanwhile...
        return httpx.Response(200, json={"pages": 1})

    http(respond)
    out = jamgrafpro.push("main", full=True)
    assert out["ok"], out.get("error")
    assert jamgrafpro.status("main")["last_push"] == "", \
        "a push to one wiki was recorded against another"
    assert "wasn't recorded" in out.get("note", ""), \
        "a stamp that didn't land was passed over in silence"


def test_record_sync_refuses_a_link_other_than_the_one_used(wiki):
    jamgrafpro.link("main", *REMOTE)
    assert wikis.record_sync("main", "pull", REMOTE[0], "elsewhere") is False
    assert jamgrafpro.status("main")["last_pull"] == ""
    assert wikis.record_sync("main", "pull", REMOTE[0] + "/", REMOTE[1]) is True


def test_relinking_an_old_link_to_the_same_remote_keeps_it_untracked(wiki):
    """Re-saving must not turn "no pull on record" into a false "never"."""
    _make_legacy("main")
    jamgrafpro.link("main", *REMOTE)
    st = jamgrafpro.status("main")
    assert not st["tracked"] and st["linked_at"] == ""


def test_the_table_of_links_shows_pushes_too(wiki, monkeypatch):
    jamgrafpro.link("main", *REMOTE)
    jamgrafpro.link("beaconlight", REMOTE[0], "beaconlight")
    wikis.record_sync("beaconlight", "push")
    text = " ".join(_visible(_pane(monkeypatch)).split())
    assert "pushed just now" in text, "a push is hidden from the overview"
    assert "never pushed" in text


# --- review follow-ups ----------------------------------------------------------


def test_a_transfer_is_marked_before_any_data_moves(wiki, monkeypatch):
    wikis.set_link("main", *REMOTE)
    seen = {}

    def pull(slug, full=False):
        seen["during"] = wikis.get_link(slug).get("pull_started")
        return {"ok": True}
    monkeypatch.setattr(jamgrafpro, "_pull", pull)
    jamgrafpro.pull("main")
    lk = wikis.get_link("main")
    assert seen["during"], "no mark was down while the data moved"
    assert lk["last_pull"] and "pull_started" not in lk


@pytest.mark.parametrize("outcome", ["refused", "raised"])
def test_a_transfer_that_failed_leaves_no_mark(wiki, monkeypatch, outcome):
    wikis.set_link("main", *REMOTE)

    def push(slug, full=False):
        if outcome == "raised":
            raise RuntimeError("boom")
        return {"ok": False, "error": "no"}
    monkeypatch.setattr(jamgrafpro, "_push", push)
    try:
        jamgrafpro.push("main")
    except RuntimeError:
        pass
    lk = wikis.get_link("main")
    assert "push_started" not in lk and "last_push" not in lk


def test_a_transfer_that_never_reported_back_is_not_called_never(wiki, monkeypatch):
    """The process stopped between moving the data and writing it down."""
    wikis.set_link("main", *REMOTE)
    wikis.begin_sync("main", "pull", *REMOTE)
    wikis.begin_sync("main", "push", *REMOTE)
    st = jamgrafpro.status("main")
    assert st["pull_started"] and st["push_started"]
    html = _pane(monkeypatch)
    history = html.split('id="kahala-history"')[1].split("</p>")[0]
    assert "Never pulled" not in history and "Never pushed" not in history
    assert "hasn't reported back" in history


def test_another_process_writing_the_registry_is_waited_for(wiki, tmp_path):
    """The MCP server is a separate process with its own copy of every lock
    but the file one: without it, whichever saved second erased the other."""
    import os
    import subprocess
    import sys
    import textwrap
    wikis.set_link("main", *REMOTE)
    child = subprocess.Popen([sys.executable, "-c", textwrap.dedent(f"""
        import sys, time
        from pathlib import Path
        from jamgraf import config
        config.DATA_DIR = Path({str(tmp_path)!r})
        from jamgraf import wikis
        with wikis._registry():
            reg = wikis._load()
            print("held", flush=True)
            time.sleep(0.8)
            reg["from_the_other_process"] = True
            wikis._save(reg)
        """)], stdout=subprocess.PIPE, text=True,
        env={**os.environ, "JAMGRAF_DATA": str(tmp_path)})
    assert child.stdout.readline().strip() == "held"
    assert wikis.record_sync("main", "pull", *REMOTE)
    child.wait(20)
    reg = wikis._load()
    assert reg.get("from_the_other_process"), "our save erased the other process's"
    assert wikis.get_link("main").get("last_pull"), "the other process erased ours"
