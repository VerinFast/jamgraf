"""A backup running beside a request, and a wiki locked for a moment.

The app's maintenance loop takes a backup at startup, on worker threads, while
requests are already being served. Two things went wrong in that overlap, and
showed up as tests that failed one run in twenty:

* the snapshot was built in its final folder, so anything listing backups saw
  it half-made — including a ``.db`` written for a damaged wiki and deleted a
  moment later, which made the page that reports damage fall over on its way to
  saying where the backups are;
* two connections opening a damaged WAL file at once get ``database is
  locked`` immediately (SQLite will not wait where waiting could deadlock), and
  *Manage wikis* — the recovery page — turned that into a 500.

Each test here is written to fail with its fix removed, and does so
deterministically rather than by winning a race.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from jamgraf import backups, db, mcp_server, store, wikis
from jamgraf.api import app


def _locked() -> Exception:
    """What this backend raises when SQLite refuses a lock."""
    if db._HAS_APSW:
        return db.apsw.BusyError("database is locked")
    return sqlite3.OperationalError("database is locked")


def _seed(slug: str) -> None:
    tok = db.current_wiki.set(slug)
    try:
        store.create_page("Home", "text")
    finally:
        db.current_wiki.reset(tok)


# ---------------------------------------------------------------- backups ----

def test_a_snapshot_is_invisible_until_it_is_complete(wiki, monkeypatch):
    """Nothing listing backups mid-run may see the run's folder."""
    _seed("main")
    wikis.create_wiki("Second")
    _seed("second")
    real = db.backup_db
    seen: list[list[str]] = []

    def copy_then_look(src, dst):
        real(src, dst)
        seen.append([b["name"] for b in backups.list_backups()])
        backups.restore_hint()                      # must not raise either

    monkeypatch.setattr(db, "backup_db", copy_then_look)
    res = backups.run_backup()

    assert res["ok"], res
    assert len(seen) >= 2
    assert all(res["name"] not in names for names in seen), \
        "a snapshot was listed before every wiki in it had been copied"
    assert [b["name"] for b in backups.list_backups()] == [res["name"]]
    assert sorted(backups.list_backups()[0]["wikis"]) == ["main", "second"]


def test_a_skipped_wiki_never_shows_up_in_a_snapshot(wiki, monkeypatch):
    """The damaged wiki's file is created and removed: no one sees it between."""
    _seed("main")
    wikis.create_wiki("Second")
    _seed("second")
    real = db.backup_db
    listed: list[list[str]] = []

    def fail_main(src, dst):
        real(src, dst)                               # the file exists now...
        if dst.endswith("main.db"):
            listed.append([w for b in backups.list_backups() for w in b["wikis"]])
            raise db.WikiUnreadable("main", "damaged", src)   # ...then goes

    monkeypatch.setattr(db, "backup_db", fail_main)
    res = backups.run_backup()

    assert res["ok"] and res["skipped"] == ["main"], res
    assert listed == [[]], listed
    assert backups.list_backups()[0]["wikis"] == ["second"]


def test_a_crashed_runs_staging_folder_is_never_listed_or_rotated(wiki):
    _seed("main")
    stale = backups._root() / ".2026-01-01_0000.partial"
    stale.mkdir(parents=True)
    (stale / "main.db").write_bytes(b"half")

    assert backups.list_backups() == []
    res = backups.run_backup()
    assert res["ok"], res
    assert [b["name"] for b in backups.list_backups()] == [res["name"]]
    assert stale.exists(), "rotation reached into a folder it does not own"


def test_a_file_that_vanishes_mid_listing_is_skipped(wiki):
    """Rotation removes old snapshots while this reads them."""
    snap = backups._root() / "2026-01-01_0000"
    snap.mkdir(parents=True)
    (snap / "main.db").symlink_to(snap / "gone.db")    # listed, then not there

    assert backups.list_backups() == []
    assert backups.restore_hint()["latest"] is None


def test_two_runs_in_one_minute_leave_one_complete_snapshot(wiki):
    _seed("main")
    first = backups.run_backup()
    second = backups.run_backup()

    assert first["ok"] and second["ok"]
    assert first["name"] == second["name"]
    assert [b["name"] for b in backups.list_backups()] == [second["name"]]
    leftovers = [p.name for p in backups._root().iterdir() if p.name.startswith(".")]
    assert leftovers == []


# ------------------------------------------------------------------- busy ----

@pytest.fixture
def second_is_locked(wiki, monkeypatch):
    """`second` refuses every open with SQLite's lock error; `main` is fine."""
    _seed("main")
    wikis.create_wiki("Second")
    _seed("second")
    real = db.get_conn

    def get_conn(*a, **k):
        if db.active_wiki() == "second":
            raise _locked()
        return real(*a, **k)

    monkeypatch.setattr(db, "get_conn", get_conn)


def test_a_locked_wiki_is_reported_busy_not_damaged(second_is_locked):
    health = wikis.health("second")
    assert health["ok"] is False and health["busy"] is True
    assert "can't be read" not in health["reason"]

    stats = wikis.stats("second")
    assert stats["busy"] is True and stats["unreadable"] is False


def test_manage_wikis_renders_while_a_wiki_is_locked(second_is_locked):
    """The recovery page is the last one allowed to 500."""
    with TestClient(app, client=("127.0.0.1", 12345)) as client:
        resp = client.get("/wikis")
    assert resp.status_code == 200, resp.text[:300]
    assert "using this wiki" in resp.text
    assert "can’t be read" not in resp.text


def test_an_agent_is_told_busy_rather_than_unreadable(second_is_locked):
    out = mcp_server.switch_wiki("second")
    out = getattr(out, "structured_content", None) or out
    assert out.get("retry") is True and "busy" in out["error"], out


def test_busy_is_a_narrow_judgement(wiki, monkeypatch):
    """Only SQLite's lock error counts: our own bugs stay loud."""
    assert db.busy_reason(_locked()) is not None
    assert db.busy_reason(KeyError("pages")) is None
    assert db.busy_reason(sqlite3.OperationalError("no such table: pages")) is None

    _seed("main")
    monkeypatch.setattr(db, "get_conn", lambda *a, **k: (_ for _ in ()).throw(
        KeyError("ours")))
    with pytest.raises(KeyError):
        wikis.stats("main")
    with pytest.raises(KeyError):
        wikis.health("main")


def test_the_active_wiki_locked_gets_a_busy_banner_not_a_damage_one(
        second_is_locked):
    with TestClient(app, client=("127.0.0.1", 12345)) as client:
        resp = client.get("/wikis?wiki=second")
    assert resp.status_code == 200, resp.text[:300]
    assert "is busy.</strong>" in resp.text
    assert "can’t be read" not in resp.text


# ------------------------------------------- review: publishing and staging --

def test_a_rerun_that_skips_a_wiki_keeps_its_earlier_copy(wiki, monkeypatch):
    """Same minute, second run can't read `main`: main's first copy survives.

    Replacing the folder whole discarded it — possibly the last good backup of
    the very wiki that had just become unreadable.
    """
    _seed("main")
    wikis.create_wiki("Second")
    _seed("second")
    first = backups.run_backup()
    assert first["ok"], first
    kept = (backups._root() / first["name"] / "main.db").read_bytes()

    real = db.backup_db

    def main_now_damaged(src, dst):
        if dst.endswith("main.db"):
            raise db.WikiUnreadable("main", "damaged", src)
        real(src, dst)

    monkeypatch.setattr(db, "backup_db", main_now_damaged)
    second = backups.run_backup()

    assert second["ok"] and second["skipped"] == ["main"], second
    assert second["name"] == first["name"]
    snap = backups._root() / second["name"]
    assert sorted(p.name for p in snap.glob("*.db")) == ["main.db", "second.db"]
    assert (snap / "main.db").read_bytes() == kept


def test_a_locked_wiki_is_left_out_without_costing_the_others(wiki, monkeypatch):
    _seed("main")
    wikis.create_wiki("Second")
    _seed("second")
    real = db.backup_db

    def main_locked(src, dst):
        if dst.endswith("main.db"):
            open(dst, "wb").close()                  # half-started, then refused
            raise _locked()
        real(src, dst)

    monkeypatch.setattr(db, "backup_db", main_locked)
    res = backups.run_backup()

    assert res["ok"], res
    assert res["busy"] == ["main"] and res["skipped"] == []
    assert backups.list_backups()[0]["wikis"] == ["second"]


def test_another_runs_staging_folder_is_left_alone(wiki):
    """Two processes sharing a data folder each stage in a folder of their own."""
    import datetime
    _seed("main")
    stamp = datetime.datetime.now().strftime("%Y-%m-%d_%H%M")
    theirs = backups._root() / f".{stamp}.99999.feedface.partial"
    theirs.mkdir(parents=True)
    (theirs / "other.db").write_bytes(b"theirs, mid-copy")

    res = backups.run_backup()

    assert res["ok"], res
    assert (theirs / "other.db").read_bytes() == b"theirs, mid-copy"


def test_a_crashed_runs_staging_folder_is_swept_once_it_is_old(wiki):
    import os
    import time
    _seed("main")
    old = backups._root() / ".2026-01-01_0000.1.dead.partial"
    old.mkdir(parents=True)
    (old / "main.db").write_bytes(b"x" * 1024)
    ancient = time.time() - backups.STALE_PARTIAL_SECONDS - 60
    os.utime(old, (ancient, ancient))
    young = backups._root() / ".2026-01-01_0001.2.live.partial"
    young.mkdir(parents=True)

    assert backups.run_backup()["ok"]
    assert not old.exists(), "a dead run's databases stay on disk forever"
    assert young.exists(), "a run that may still be going was removed"


# ------------------------------------------------ review: busy, everywhere --

def test_every_lock_message_counts_and_nothing_else_does():
    for msg in ("database is locked", "database table is locked: pages",
                "database schema is locked: main"):
        assert db.busy_reason(sqlite3.OperationalError(msg)) is not None, msg

    coded = sqlite3.OperationalError("whatever the text says")
    coded.sqlite_errorcode = 6 | (1 << 8)            # SQLITE_LOCKED_SHAREDCACHE
    assert db.busy_reason(coded) is not None
    coded.sqlite_errorcode = 1                        # SQLITE_ERROR
    assert db.busy_reason(coded) is None
    assert db.busy_reason(sqlite3.OperationalError("no such table: pages")) is None


def test_a_lock_on_any_page_is_a_busy_503_not_a_500(wiki, monkeypatch):
    _seed("main")
    monkeypatch.setattr(store, "all_tags", lambda *a, **k: (_ for _ in ()).throw(
        _locked()))
    monkeypatch.setattr(store, "list_pages", lambda *a, **k: (_ for _ in ()).throw(
        _locked()))
    with TestClient(app, client=("127.0.0.1", 12345)) as client:
        page = client.get("/index")
        api = client.get("/api/pages")

    assert page.status_code == 503, page.text[:300]
    assert page.headers.get("retry-after") == "2"
    assert "is busy" in page.text and "can’t be read" not in page.text
    assert api.status_code == 503
    assert api.json()["error"] == "wiki_busy" and api.json()["retry"] is True


def test_an_operational_error_that_is_not_a_lock_stays_a_500(wiki, monkeypatch):
    _seed("main")
    monkeypatch.setattr(store, "list_pages", lambda *a, **k: (_ for _ in ()).throw(
        sqlite3.OperationalError("no such column: nope")))
    with TestClient(app, client=("127.0.0.1", 12345),
                    raise_server_exceptions=False) as client:
        assert client.get("/api/pages").status_code == 500


def test_wiki_info_does_not_show_zeros_it_could_not_count(wiki, monkeypatch):
    _seed("main")
    real = wikis.stats

    def busy_stats(slug):
        out = real(slug)
        out.update(busy=True, reason=db.BUSY_REASON,
                   articles=0, links=0, links_resolved=0, trashed=0)
        return out

    monkeypatch.setattr(wikis, "stats", busy_stats)
    with TestClient(app, client=("127.0.0.1", 12345)) as client:
        resp = client.get("/info")
    assert resp.status_code == 200
    assert "No counts right now" in resp.text
    assert 'class="statgrid"' not in resp.text


def test_a_busy_wiki_stays_switchable_from_the_recovery_page(wiki, monkeypatch):
    _seed("main")
    wikis.create_wiki("Second")
    _seed("second")
    real = db.get_conn

    def get_conn(*a, **k):
        if db.active_wiki() == "main":
            raise db.WikiUnreadable("main", "damaged", None)
        if db.active_wiki() == "second":
            raise _locked()
        return real(*a, **k)

    monkeypatch.setattr(db, "get_conn", get_conn)
    with TestClient(app, client=("127.0.0.1", 12345)) as client:
        resp = client.get("/?wiki=main")
    assert resp.status_code == 503, resp.status_code
    button = resp.text.split(">Second</button>")[0].rsplit("<button", 1)[1]
    assert "disabled" not in button, button


def test_each_run_stages_in_a_folder_no_other_run_uses(wiki, monkeypatch):
    _seed("main")
    real = db.backup_db
    staged: list[str] = []

    def note(src, dst):
        staged.append(Path(dst).parent.name)
        real(src, dst)

    monkeypatch.setattr(db, "backup_db", note)
    backups.run_backup()
    backups.run_backup()
    assert len(staged) == 2 and staged[0] != staged[1], staged
