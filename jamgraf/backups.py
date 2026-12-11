"""Automatic local backups of every wiki.

A wiki is usually the only copy of something irreplaceable, and until now the
safety net was "you remembered to export". This takes a consistent snapshot of
each wiki's database on a schedule and rotates old ones out.

Snapshots use ``db.backup_db`` (SQLite's online backup API), so they are taken
safely while the app is running and mid-write — a plain file copy of a live WAL
database is not safe. Images live in the ``images`` table as BLOBs, so a database
snapshot is a complete copy of the wiki's content.

Layout:  <data>/backups/<YYYY-MM-DD_HHMM>/<wiki-slug>.db
A snapshot directory is written in full or not at all — a partial run is removed
rather than left to look like a good backup. It is also built **out of sight**,
in a hidden ``.<stamp>.<pid>.<run>.partial`` folder moved into place once every
wiki has landed: the app reads this folder while a backup runs (the restore hint on the
"can't be read" page, Settings), and a snapshot built in its final place was
visible half-made — a ``.db`` for a damaged wiki that was about to be deleted,
which is a restore pointer to nothing, and a listing that tripped over it.
"""
from __future__ import annotations

import datetime
import os
import shutil
import sys
import threading
import time
import uuid

from . import appconfig, config, db, wikis

_lock = threading.Lock()

DEFAULT_KEEP = 7
DEFAULT_INTERVAL_HOURS = 24


def _root():
    d = config.DATA_DIR / "backups"
    d.mkdir(parents=True, exist_ok=True)
    return d


def enabled() -> bool:
    val = appconfig.get("backup_enabled")
    return True if val is None else bool(val)      # on by default


def keep() -> int:
    try:
        return max(1, int(appconfig.get("backup_keep", DEFAULT_KEEP)))
    except Exception:
        return DEFAULT_KEEP


def interval_hours() -> int:
    try:
        return max(1, int(appconfig.get("backup_interval_hours",
                                        DEFAULT_INTERVAL_HOURS)))
    except Exception:
        return DEFAULT_INTERVAL_HOURS


def _snapshots() -> list:
    """Finished snapshot folders, newest first: never a staging folder."""
    return [d for d in sorted(_root().glob("*"), reverse=True)
            if d.is_dir() and not d.name.startswith(".")]


def list_backups() -> list[dict]:
    """Newest first: {name, when, wikis, bytes}.

    Read while a backup may be running. A run builds out of sight and is never
    listed (`_snapshots`), but rotation removes old snapshots and a same-minute
    rerun replaces files in place, so a file the glob just returned may already
    be gone: it is left out rather than raised. The page that reports a damaged
    wiki calls this at startup, exactly while the first run is going, and a
    raise here put up the bare fallback page instead.
    """
    out = []
    for d in _snapshots():
        files, size = [], 0
        for f in d.glob("*.db"):
            try:
                size += f.stat().st_size
            except FileNotFoundError:
                continue                  # removed by a run in progress
            files.append(f)
        if not files:
            continue
        out.append({
            "name": d.name,
            "when": d.name.replace("_", " "),
            "wikis": sorted(f.stem for f in files),
            "bytes": size,
            "path": str(d),
        })
    return out


def last_backup_at() -> datetime.datetime | None:
    items = list_backups()
    if not items:
        return None
    try:
        return datetime.datetime.strptime(items[0]["name"], "%Y-%m-%d_%H%M")
    except Exception:
        return None


def restore_hint() -> dict:
    """The restore route as data: where snapshots live and what the newest is.

    Settings explains restoring in prose, which is fine for someone whose app
    still works. A wiki that cannot be opened needs to say it on the spot, so the
    page that reports the damage builds its instructions from this (#71).
    """
    items = list_backups()
    return {
        "dir": str(_root()),
        "enabled": enabled(),
        "count": len(items),
        "latest": items[0] if items else None,
    }


def due() -> bool:
    if not enabled():
        return False
    last = last_backup_at()
    if last is None:
        return True
    age = datetime.datetime.now() - last
    return age >= datetime.timedelta(hours=interval_hours())


STALE_PARTIAL_SECONDS = 6 * 3600   # far longer than any run; a crash's leftovers


def run_backup() -> dict:
    """Snapshot every wiki. Returns {ok, name, wikis, skipped, busy, error?}. Never raises.

    A wiki whose file SQLite cannot read is **skipped**, not fatal: this used to
    abort the whole run and delete the directory, so one damaged file meant no
    snapshot at all — for any wiki — on exactly the day one was needed (#71).
    Nothing is written for the damaged wiki, because a file that cannot be read
    cannot be copied, and half a database that looks like a good backup is worse
    than an absent one. A wiki that stayed **locked** past the busy timeout is
    left out the same way and listed under ``busy``: it is not damaged, and the
    next run will very likely take it, but it must not cost the other wikis
    theirs.

    Each run stages in a folder of its own, named for this process and run, so
    two runs — two processes sharing a data folder, or two in one minute — never
    write into each other's.
    """
    with _lock:
        stamp = datetime.datetime.now().strftime("%Y-%m-%d_%H%M")
        final = _root() / stamp
        dest = _root() / f".{stamp}.{os.getpid()}.{uuid.uuid4().hex[:8]}.partial"
        try:
            _sweep_stale_partials()
            dest.mkdir(parents=True)
            done, skipped, busy = [], [], []
            for w in wikis.list_wikis():
                slug = w["slug"]
                src = wikis.db_path(slug)
                if not src.exists():
                    continue                      # wiki never opened; nothing to save
                try:
                    db.backup_db(str(src), str(dest / f"{slug}.db"))
                except Exception as exc:
                    if db.busy_reason(exc) is not None:
                        into, what = busy, "locked"
                    elif db.unreadable_reason(exc) is not None:
                        into, what = skipped, "unreadable"
                    else:
                        raise
                    (dest / f"{slug}.db").unlink(missing_ok=True)
                    into.append(slug)
                    print(f"[jamgraf] backup skipped {what} wiki '{slug}': {exc}",
                          file=sys.stderr)
                    continue
                done.append(slug)
            if not done:
                shutil.rmtree(dest, ignore_errors=True)
                return {"ok": False, "error": "no wiki databases to back up",
                        "skipped": skipped, "busy": busy}
            _publish(dest, final)
            _rotate()
            return {"ok": True, "name": stamp, "wikis": done, "skipped": skipped,
                    "busy": busy}
        except Exception as exc:
            # Never leave a half-written snapshot looking like a good one.
            shutil.rmtree(dest, ignore_errors=True)
            print(f"[jamgraf] backup failed: {exc}", file=sys.stderr)
            return {"ok": False, "error": str(exc)}


def _sweep_stale_partials() -> None:
    """Remove staging folders a crashed run left behind.

    Staging names are unique per run, so nothing ever reuses one, and without
    this a run killed mid-copy leaves a full set of databases on disk forever.
    Only folders untouched for hours go: another process may be mid-run in a
    younger one.
    """
    cutoff = time.time() - STALE_PARTIAL_SECONDS
    for d in _root().glob(".*.partial"):
        try:
            if d.is_dir() and d.stat().st_mtime < cutoff:
                shutil.rmtree(d, ignore_errors=True)
        except FileNotFoundError:
            continue


def _publish(staged, final) -> None:
    """Move a finished snapshot into place under its timestamp.

    The first run in a minute renames its folder into place whole. A later run
    in the same minute — or another process's — **merges** into it a file at a
    time, each an atomic replace: a wiki this run copied gets the newer copy,
    and a wiki it skipped (damaged or locked this time) keeps the one already
    there. Replacing the folder outright threw that copy away, which could be
    the last good backup of the very wiki that has just become unreadable.

    No step leaves the snapshot out of view either. Stepping the old folder
    aside to make room meant a crash between the two renames hid it from every
    listing until someone found it by hand.
    """
    if not final.exists():
        try:
            staged.rename(final)
            return
        except OSError:
            if not final.exists():
                raise
            # Another run published this minute first: merge into theirs.
    for f in staged.glob("*.db"):
        os.replace(f, final / f.name)
    shutil.rmtree(staged, ignore_errors=True)


def _rotate() -> int:
    dirs = _snapshots()
    removed = 0
    for d in dirs[keep():]:
        shutil.rmtree(d, ignore_errors=True)
        removed += 1
    return removed


def maybe_run() -> dict | None:
    """Run a backup if one is due (called from the hourly maintenance loop)."""
    if not due():
        return None
    return run_backup()
