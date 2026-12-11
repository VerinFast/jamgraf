"""MCP server for Jamgraf — lets Claude edit the wiki, with strict wiki isolation.

Jamgraf hosts several fully-isolated wikis (e.g. Beaconlight, Crosslake,
StartupOS). To prevent cross-wiki contamination, the active wiki is scoped to a
single agent's **session** — separate from whatever the human is viewing in the
browser, and separate from every other agent connected to the same wikis. Every
content tool refuses to run until you pick a wiki with `switch_wiki`, and every
result echoes the wiki it acted on.

It is held in memory and never persisted, so a restart of this server leaves you
with no active wiki rather than inheriting one. That is deliberate: see
`_ACTIVE_BY_SESSION` below and issue #11.

    Typical flow: list_wikis() → switch_wiki("beaconlight") → search()/get_page()/
    append_to_page() … then switch_wiki("crosslake") to move deliberately.

Run over stdio (Claude Desktop):  python -m jamgraf.mcp_server
That starts `jamgraf.mcprelay`, which runs this same module again as its child
(`JAMGRAF_MCP_CHILD=1`) and restarts it onto new code after an upgrade.
Live-edit tools POST to the running web app (which owns the CRDT rooms) with an
X-Jamgraf-Wiki header; read/search tools open the wiki's SQLite file directly.
"""
from __future__ import annotations

import contextvars
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import quote

import httpx
from fastmcp import FastMCP
from mcp.types import Icon

from . import (accesslog, bugreports, config, db, deeplink, edits, elements,
               imagegen, jamgrafpro, mcprelay, rag, render, store, structure, wikis)
from . import __version__ as _pkg_version

WEB = config.WEB_URL
# NOTE: there is deliberately no on-disk active-wiki file. One existed here and
# it was shared by every MCP process on the machine, which is how two agents
# ended up writing into each other's wikis (issue #11). A stale
# DATA_DIR/mcp_active_wiki from an older build is unused and safe to delete.

# Connector-list logo: a 🌺 drawn as text inside a tiny SVG, inlined as a data
# URI so no asset needs hosting. Clients render it with the system emoji font,
# replacing the plain "W" initial fallback.
_ICON_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
    '<text x="32" y="33" font-size="52" text-anchor="middle" '
    'dominant-baseline="central">\U0001f33a</text></svg>'
)
_ICON = Icon(
    src="data:image/svg+xml;utf8," + quote(_ICON_SVG, safe=""),
    mimeType="image/svg+xml",
    sizes=["any"],
)

mcp = FastMCP(
    "🌺 Jamgraf",
    # Report OUR version at the handshake, not just FastMCP's. This server is a
    # long-lived process running the source tree as it stood when the client
    # started it, while the desktop app is a frozen bundle — the two can be on
    # different code against the same database, and until this was here the only
    # version in `serverInfo` was the framework's, so a mismatch had to be
    # inferred instead of read.
    version=_pkg_version,
    icons=[_ICON],
    instructions=(
        "Jamgraf has multiple isolated wikis. You MUST call switch_wiki(slug) "
        "before reading or writing pages; content tools error otherwise. Wikis "
        "never share content — switching is the only way to cross between them. "
        "Every result includes the 'wiki' it acted on; check it to avoid mixing "
        "contexts.\n\n"
        "Your active wiki is yours alone — no other agent can move you, and you "
        "cannot move them. It is NOT remembered if this server restarts. So if a "
        "content tool suddenly reports 'No active wiki', that is what happened: "
        "call switch_wiki again rather than assuming you are still where you "
        "were, and check the 'wiki' in each result against the wiki you meant.\n\n"
        "To CHANGE an existing page, prefer edit_page (a targeted find/replace) or "
        "append_to_page — these apply as surgical live edits that merge with a "
        "human editing the same page. Use replace_page ONLY to rewrite a page from "
        "scratch; it overwrites everything and discards concurrent human edits. "
        "Workflow: get_page to read exact current text, then edit_page with a "
        "unique snippet.\n\n"
        "No page is the whole picture. get_page returns that page's outbound "
        "[[wikilinks]] already resolved, in `links`. Before you write about, "
        "quote, or edit something a page links to, read the linked page first — "
        "a wiki holds hundreds of pages and the detail you need is usually one "
        "hop away, in a page you were never handed. read_pages(slugs) fetches up "
        "to 10 of those targets in one call, so following several links is one "
        "round-trip rather than one per page.\n\n"
        "This wiki changes underneath you. A human or another agent may edit a "
        "page at any time, including while you are working — but your earlier "
        "tool results stay in the conversation unchanged, so old text will look "
        "current. Do not trust a page you read earlier in this conversation. "
        "Keep the `version` each read returns, and before you rely on, quote, or "
        "edit that page again, call check_pages({slug: version, ...}) — it is "
        "cheap, batches every page you are holding, and returns no page bodies. "
        "Re-read with get_page only what it reports as stale. `trashed` means the "
        "page is in the bin: do not edit it without asking."
    ),
)


def _install_access_log() -> None:
    """Log every MCP tool call (name + duration + errors) to the shared access
    log — the key signal for diagnosing Claude Cowork/Desktop timeouts."""
    import time

    from fastmcp.server.middleware import Middleware

    class _AccessLog(Middleware):
        async def on_call_tool(self, context, call_next):
            t0 = time.monotonic()
            msg = getattr(context, "message", None)
            name = getattr(msg, "name", None) or "tool"
            args = getattr(msg, "arguments", None) or {}
            detail = " ".join(f"{k}={str(v)[:40]}" for k, v in list(args.items())[:4])
            try:
                result = await call_next(context)
            except Exception as exc:
                accesslog.mcp(name, False, time.monotonic() - t0,
                              f"{type(exc).__name__}: {exc} | {detail}")
                raise
            accesslog.mcp(name, True, time.monotonic() - t0, detail)
            return result

    try:
        mcp.add_middleware(_AccessLog())
    except Exception as exc:  # never block the server on logging setup
        print(f"[jamgraf] MCP access-log middleware skipped: {exc}", file=sys.stderr)


# --- Active wiki: per session, never shared -----------------------------------
#
# The active wiki belongs to ONE agent's session and nothing else. It used to be
# a module global persisted to a single file in DATA_DIR, which meant every MCP
# process on the machine shared it: a respawned server silently adopted whichever
# wiki some other agent had last chosen, and kept writing there while its own
# context still believed it was somewhere else. Two agents in two wikis
# overwrote each other and filed pages into the wrong wiki. See issue #11 and
# tests/test_cross_wiki_isolation.py.
#
# So: keyed by session, held in memory, and deliberately NOT persisted. There is
# nothing to inherit across a restart. An agent whose server respawned gets a
# clear "no active wiki" error instead of silently writing into someone else's —
# an error the agent can see and recover from is strictly better than corruption
# it cannot.
_ACTIVE_BY_SESSION: dict[str, str] = {}

# Fallback for callers with no session identity: the test suite, and anything
# embedding these functions directly. With stdio one process serves one client,
# so a process-local value is already per-agent there.
_ACTIVE: str | None = None

# The session identity, overridable so tests (and embedders) can act as distinct
# agents without a live MCP connection.
_SESSION_OVERRIDE: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "jamgraf_mcp_session", default=None)

# Sessions are few; this only bounds a pathological reconnect loop. Evicting
# costs an agent one switch_wiki call, never a wrong-wiki write.
MAX_TRACKED_SESSIONS = 64


def _session_key() -> str | None:
    """Identity of the calling agent's session, or None if there isn't one.

    Every read here is guarded, including the attribute reads. `Context.session_id`
    is a *property* that raises when there is no session, and `getattr(..., None)`
    only swallows AttributeError — so reading it outside the try let a RuntimeError
    escape and fail the tool call with an error about sessions rather than about
    the tool (issue #52). That combination — `get_context()` succeeding while no
    session exists — is exactly what an in-process `mcp.call_tool` produces; over
    stdio a session always exists, which is why it stayed invisible.

    None is the right answer for a caller without a session: `_active_wiki()` then
    uses the process-local `_ACTIVE` fallback. Never widen that to make distinct
    sessions share a pointer — see issue #11 and CLAUDE.md rule 4.
    """
    override = _SESSION_OVERRIDE.get()
    if override:
        return override
    try:
        from fastmcp.server.dependencies import get_context

        ctx = get_context()
    except Exception:
        return None                     # no live request: fall back
    for attr in ("session_id", "client_id"):
        try:
            val = getattr(ctx, attr, None)
        except Exception:
            continue                    # raising property: treat as absent
        if val:
            return str(val)
    return None


def _active_wiki() -> str | None:
    key = _session_key()
    return _ACTIVE if key is None else _ACTIVE_BY_SESSION.get(key)


def _set_active_wiki(slug: str) -> None:
    global _ACTIVE
    key = _session_key()
    if key is None:
        _ACTIVE = slug
        return
    if key not in _ACTIVE_BY_SESSION and len(_ACTIVE_BY_SESSION) >= MAX_TRACKED_SESSIONS:
        del _ACTIVE_BY_SESSION[next(iter(_ACTIVE_BY_SESSION))]   # oldest first
    _ACTIVE_BY_SESSION[key] = slug


def _require_wiki() -> str:
    active = _active_wiki()
    if active is None:
        raise RuntimeError(
            "No active wiki. Call list_wikis() then switch_wiki(slug) before "
            "reading or writing pages. Your choice is per-session and is not "
            "restored automatically, so if this server restarted mid-task you "
            "must switch again — do not assume you are where you started."
        )
    if not wikis.exists(active):
        # The pointer is per-session and holds a *slug*, so a wiki that was
        # renamed or deleted leaves it naming nothing. Refusing is the only
        # safe answer: `db.active_wiki()` falls back to the registry default
        # for a slug it cannot find, so carrying on would write this agent's
        # pages into whichever wiki happens to be default — silently, and into
        # someone else's content. Rule 4: refusing is correct, inheriting is
        # not.
        raise RuntimeError(
            f"Your active wiki '{active}' no longer exists — it was renamed or "
            "deleted while you were working. Call list_wikis() and "
            "switch_wiki(slug) to pick it up again under its new address. "
            "Nothing was written.")
    db.current_wiki.set(active)  # scope direct DB access to this wiki
    return active


def _headers() -> dict:
    active = _active_wiki()
    return {"X-Jamgraf-Wiki": active} if active else {}


# --- Wiki selection -----------------------------------------------------------

@mcp.tool
def list_wikis() -> dict:
    """List the available isolated wikis and which one is currently active."""
    return {"active": _active_wiki(), "wikis": wikis.list_wikis()}


@mcp.tool
def current_wiki() -> dict:
    """Which wiki is active for you right now (None until you switch_wiki).

    This is yours alone: another agent switching wikis cannot move you, and you
    cannot move them. It is also not remembered across a restart of this server —
    if this returns None mid-task, that is why. Switch again rather than assuming
    you are still where you were."""
    return {"active": _active_wiki()}


@mcp.tool
def switch_wiki(slug: str) -> dict:
    """Switch your active wiki. Required before any page read/write.

    Scoped to your session: it does NOT change what the human sees in their
    browser, and it does NOT affect any other agent connected to this wiki. It is
    not persisted, so a restart of this server leaves you with no active wiki
    rather than inheriting one."""
    if not wikis.exists(slug):
        return {"error": f"no wiki '{slug}'", "wikis": [w["slug"] for w in wikis.list_wikis()]}
    # A wiki whose file SQLite cannot open is refused here, with the reason,
    # rather than accepted so that every later call fails obscurely (issue #71).
    # The file is never touched: it is the human's data, damaged, and possibly
    # recoverable from a backup — which is theirs to do, not this server's.
    state = wikis.health(slug)
    if state.get("busy"):
        return {"error": f"wiki '{slug}' is busy: {state['reason']}",
                "wiki": slug, "retry": True}
    if not state["ok"]:
        return {"error": f"wiki '{slug}' can't be read: {state['reason']}",
                "wiki": slug, "path": state["path"],
                "hint": "Left untouched. In Jamgraf: Manage wikis → Open a .db "
                        "from a backup folder. Other wikis are unaffected.",
                "wikis": [w["slug"] for w in wikis.list_wikis() if w["slug"] != slug]}
    _set_active_wiki(slug)
    return {"active": slug, "name": wikis.name_of(slug)}


@mcp.tool
def create_wiki(name: str) -> dict:
    """Create a new isolated wiki and switch to it (for you only)."""
    slug = wikis.create_wiki(name)
    _set_active_wiki(slug)
    return {"active": slug, "name": name}


# --- Pages (all scoped to the active wiki) ------------------------------------
#
# A few page tools add a `hint` to their response. One convention, so an agent
# meeting several in a session reads them as signal rather than boilerplate:
# name what is NOT in front of the agent, then the single move that fetches it,
# in one line naming the field or argument to use — and only when it is true.
# A hint that appears unconditionally is one agents learn to skip, at which
# point it is pure token cost.

@mcp.tool
def rename_wiki(name: str) -> dict:
    """Rename the active wiki — its display name, the label a person reads.

    The wiki's **address** (its slug) is deliberately not changeable from here.
    Changing it renames the database file, and the live editors that have to be
    saved and released first are held by the *web app*, in a different process
    from this one — so an address change made here would strand whatever
    somebody is typing right now, with no way for either process to know. That
    one is in the app: Manage wikis → Rename…
    """
    wiki = _require_wiki()
    if not name.strip():
        return {"wiki": wiki, "error": "give a name"}
    try:
        return {"wiki": wiki, "name": wikis.rename(wiki, name)}
    except ValueError as exc:
        return {"wiki": wiki, "error": str(exc)}


@mcp.tool
def list_pages(children: bool | list[str] | None = False) -> dict:
    """List pages in the active wiki.

    Most wikis keep the bulk of their content in **sub-pages**, which are hidden
    from the sidebar rail — and, by default, from this listing. So a page missing
    here is NOT evidence that it doesn't exist: check `children_hidden` before
    concluding anything is absent, and never create a page just because this
    listing omitted it.

    `children` picks how deep to look:
      * omitted / `false` — top-level pages only (the default).
      * `true` (or `null`) — every page, sub-pages included.
      * `["the-pantheon", "villages"]` — top-level pages plus the direct children
        of exactly those parents. Best on a big wiki when you want one branch.

    Each row carries `parent_slug` (and the internal `parent_id`), so a child in
    the results can be read straight away with get_page(slug). `children_hidden`
    counts the child pages this call left out; parent slugs that don't exist come
    back in `unknown_parents` rather than silently matching nothing. Those same
    pages are outside `search`'s index too — search_subpages(parent_slug, query)
    is how you search one branch."""
    wiki = _require_wiki()
    want: bool | list[str] = True if children is None else children
    pages = store.list_pages(include_children=want)
    hidden = store.count_child_pages() - sum(1 for p in pages if p.get("parent_id"))
    out = {"wiki": wiki, "pages": pages, "children_hidden": max(hidden, 0)}
    if isinstance(want, list):
        missing = [s for s in want if s and not store.get_page(render.slugify(s))]
        if missing:
            out["unknown_parents"] = missing
    if out["children_hidden"]:
        out["hint"] = (f"{out['children_hidden']} child page(s) are not listed. "
                       "Pass children=true for the whole wiki, or "
                       "children=[\"parent-slug\"] for one branch.")
    return out


# How many pages one read_pages call will fetch. Page bodies are the largest
# thing this server returns (a mature page runs to several KB of markdown), so
# the cap is about the caller's context window, not this process: ten pages is
# roughly a chapter's worth of wiki and still leaves room to think. Slugs past
# the cap are reported back, never silently dropped.
READ_PAGES_MAX = 10

# Reading live text is one HTTP call per page, so a batch done naively is slower
# than the get_page loop it replaces — which would defeat the tool. Two things fix
# that, both measured against a local server with 10 pages in flight:
#   * one shared httpx.Client for the batch instead of httpx.get per page. A bare
#     httpx.get builds (and discards) a whole client each time: 82ms serial for
#     10 pages, and 421ms when those calls run on threads, because that setup is
#     CPU work and the threads simply queue for the GIL. Sharing one client: 11ms.
#   * a bounded pool so the calls overlap. With a realistic 30ms per request:
#     354ms shared+serial vs 90ms shared+concurrent.
# So: shared client, bounded concurrency. The bound also stops a big batch
# opening a socket per page against a laptop dev server.
_LIVE_FETCH_WORKERS = 8


def _live_markdown(slug: str, saved: str, get) -> tuple[str, bool]:
    """`(markdown, live)` for one page: unsaved live text if a room is open.

    One HTTP call to the web app, which owns the CRDT rooms. Never raises — a
    headless run (no web app listening) just gets the saved markdown back.

    `get` is the bound `.get` of a client the caller owns, because this runs on
    worker threads for batch reads: a fresh thread inherits neither the active
    wiki contextvar (so the wiki header must already be on the client) nor a DB
    connection (so nothing here touches the DB).
    """
    try:
        r = get(f"{WEB}/api/collab/{slug}/live")
        if r.status_code == 200:
            fresh = r.json()["markdown"]
            return fresh, fresh != saved
    except Exception:
        pass
    return saved, False


def _live_markdowns(pages: dict[str, dict], headers: dict) -> dict[str, tuple[str, bool]]:
    """`(markdown, live)` for each of `pages` (slug -> stored row).

    The single-page and batch reads share this so both get the same text through
    the same client settings; see the note above for why it is shaped this way.
    """
    if not pages:
        return {}
    with httpx.Client(headers=headers, timeout=10,
                      limits=httpx.Limits(max_connections=_LIVE_FETCH_WORKERS)) as client:
        if len(pages) == 1:
            slug, page = next(iter(pages.items()))
            return {slug: _live_markdown(slug, page["markdown"], client.get)}
        with ThreadPoolExecutor(max_workers=min(len(pages), _LIVE_FETCH_WORKERS)) as pool:
            futures = {slug: pool.submit(_live_markdown, slug, page["markdown"], client.get)
                       for slug, page in pages.items()}
            return {slug: f.result() for slug, f in futures.items()}


def _page_view(wiki: str, page: dict, markdown: str, live: bool) -> dict:
    """The payload every page read returns — get_page and read_pages share it.

    Deliberately one function rather than two similar ones: an agent must get the
    same answer for a page whichever tool it reached for, down to the `hint`.
    """
    meta, tags, _ = structure.parse_frontmatter(markdown)
    # Computed from the markdown passed in (live text included), so `links`
    # always describes the text the caller actually got.
    links = store.outbound_links(markdown)
    out = {"wiki": wiki, "slug": page["slug"], "title": page["title"],
           "link": deeplink.for_page(wiki, page["slug"]),
           "markdown": markdown, "outline": render.extract_toc(markdown),
           "links": links,
           "properties": meta, "tags": tags,
           "updated_at": page.get("updated_at"),
           "deleted_at": page.get("deleted_at"),
           "trashed": bool(page.get("deleted_at")),
           "live": live,
           "version": store.content_version(markdown)}
    if links:
        out["hint"] = (f"This page links to {len(links)} "
                       f"{'page' if len(links) == 1 else 'pages'}. Read the ones "
                       "you'll rely on before writing — read_pages fetches "
                       "several in one call; see `links`.")
    return out


@mcp.tool
def get_page(slug: str) -> dict:
    """Get a page's title, current markdown, properties and freshness.

    `markdown` reflects unsaved live edits when someone has the page open, so it
    can be NEWER than `updated_at` (which is the last saved revision) — `live`
    tells you which you got. Check `trashed` before writing: a trashed page is in
    the bin and edits to it are probably unwanted. Compare `updated_at` against
    what you saw last to tell whether your copy is stale.

    `link` is a `jamgraf://<wiki>/<page>` deep link that opens this page in the
    desktop app. Give that to a human rather than an http:// URL — the app picks a
    free port at startup, so its http address can change between runs. Append
    `#section` (an entry's slug from `outline`) to land on a heading.

    `links` is this page's outbound [[wikilinks]], already resolved, so you don't
    have to parse them: `target` (+ `title`) is the page to fetch, `label` is the
    wording the reader sees — they differ in `[[Target|Label]]`, so slugifying the
    label would miss the page. `exists: false` is a red link: a stub worth writing,
    not worth fetching. Repeats collapse into one row with a `count`.

    Those links are the rest of the picture. Before you write about, quote, or
    edit something this page links to, call get_page on that `target` first —
    this page is one of hundreds and rarely says everything it assumes. To follow
    several links at once, read_pages(slugs) returns exactly this shape for each
    of up to 10 pages in a single call."""
    wiki = _require_wiki()
    page = store.get_page(slug)
    if not page:
        return {"wiki": wiki, "error": f"no page '{slug}' in {wiki}"}
    markdown, live = _live_markdowns({slug: page}, _headers())[slug]
    store.log_activity("ai", "read")
    return _page_view(wiki, page, markdown, live)


@mcp.tool
def read_pages(slugs: list[str]) -> dict:
    """Read up to 10 pages in ONE call — for following the `links` get_page gave
    you without paying a round-trip per page.

    Returns `pages`, a slug -> page object map where each value is exactly what
    get_page returns for that slug (same markdown, live-edit overlay, `outline`,
    `links`, `version`, `trashed` and deep `link`), plus:

      * `missing` — slugs with no such page here. A missing slug does NOT fail
        the call: following a red link is a normal outcome, and one bad slug
        shouldn't cost you the pages that did resolve.
      * `dropped` — slugs beyond the 10-page cap, which were not read. They are
        returned so you can ask for them in a second call; nothing is silently
        truncated. Pass the pages you actually need rather than everything.

    Slugs must be canonical — the `target` values from `links`, or `slug` from
    list_pages / search. Duplicates collapse. The pages come back in the order
    you asked for them.

    To re-check pages you already hold, use check_pages instead: it costs no page
    bodies at all and tells you which ones are worth re-reading."""
    wiki = _require_wiki()
    if not isinstance(slugs, list) or not slugs:
        return {"wiki": wiki, "pages": {}, "missing": [],
                "error": "slugs must be a non-empty list of page slugs"}
    wanted = list(dict.fromkeys(
        s.strip() for s in slugs if isinstance(s, str) and s.strip()))
    dropped = wanted[READ_PAGES_MAX:]
    wanted = wanted[:READ_PAGES_MAX]

    found: dict[str, dict] = {}
    missing: list[str] = []
    for slug in wanted:
        page = store.get_page(slug)                 # DB reads stay on this thread
        if page:
            found[slug] = page
        else:
            missing.append(slug)

    # The live-text fetches are the only network work and they are independent,
    # so they go out together: a batch costs about one round-trip, not N.
    fresh = _live_markdowns(found, _headers())

    store.log_activity("ai", "read")     # once per batch: reads shouldn't spam the feed
    out = {"wiki": wiki,
           "pages": {slug: _page_view(wiki, page, *fresh[slug])
                     for slug, page in found.items()},
           "missing": missing}
    if dropped:
        out["dropped"] = dropped
        out["hint"] = (f"{len(dropped)} slug(s) past the {READ_PAGES_MAX}-page cap "
                       "were not read — they are listed in `dropped`. Call "
                       "read_pages again with those if you still need them.")
    return out


@mcp.tool
def create_page(title: str, markdown: str = "") -> dict:
    """Create a new page in the active wiki."""
    wiki = _require_wiki()
    page = store.create_page(title, markdown, author="ai")
    return {"wiki": wiki, "slug": page["slug"], "title": page["title"]}


@mcp.tool
def append_to_page(slug: str, text: str) -> dict:
    """Append text to a page **live** in the active wiki — anyone viewing it sees
    it stream in. Call repeatedly to write incrementally."""
    wiki = _require_wiki()
    try:
        r = httpx.post(f"{WEB}/api/collab/{slug}/append", json={"text": text},
                       headers=_headers(), timeout=15)
        if r.status_code == 200:
            return {"wiki": wiki, "slug": slug, "live": True, "length": r.json().get("length")}
    except Exception:
        pass
    page = store.get_page(slug)  # headless fallback: no live sync
    if not page:
        return {"wiki": wiki, "error": f"no page '{slug}' in {wiki}"}
    store.update_page(slug, page["title"], page["markdown"] + text, author="ai")
    return {"wiki": wiki, "slug": slug, "live": False}


@mcp.tool
def edit_page(slug: str, old_text: str, new_text: str) -> dict:
    """PREFERRED way to modify a page: replace an exact snippet of its current
    markdown (`old_text`) with `new_text`. Only that region changes, so it applies
    as a live surgical edit that MERGES with a human editing the same page at the
    same time — unlike replace_page, which overwrites everything.

    `old_text` must match the page's current text exactly and occur exactly once;
    if it's ambiguous, include more surrounding lines. Call get_page first to copy
    the exact text. To add new content at the end, use append_to_page instead."""
    wiki = _require_wiki()
    try:
        r = httpx.post(f"{WEB}/api/collab/{slug}/edit",
                       json={"old": old_text, "new": new_text},
                       headers=_headers(), timeout=15)
        if r.status_code == 200:
            data = r.json()
            if not data.get("ok", True):
                return {"wiki": wiki, "slug": slug, "error": data.get("error")}
            return {"wiki": wiki, "slug": slug, "edited": True, "live": True,
                    "length": data.get("length")}
    except Exception:
        pass
    # headless fallback: direct str-replace in the DB
    page = store.get_page(slug)
    if not page:
        return {"wiki": wiki, "error": f"no page '{slug}' in {wiki}"}
    md = page["markdown"]
    n = md.count(old_text)
    if n == 0:
        return {"wiki": wiki, "error": "old_text was not found in the page"}
    if n > 1:
        return {"wiki": wiki, "error": "old_text is not unique — include more context"}
    store.update_page(slug, page["title"], md.replace(old_text, new_text, 1), author="ai")
    return {"wiki": wiki, "slug": slug, "edited": True, "live": False}


def _text_op(slug: str, payload: dict) -> dict:
    """Apply a structured text op live (with a headless DB fallback)."""
    wiki = _require_wiki()
    try:
        r = httpx.post(f"{WEB}/api/collab/{slug}/op", json=payload,
                       headers=_headers(), timeout=15)
        if r.status_code == 200:
            data = r.json()
            if not data.get("ok", True):
                return {"wiki": wiki, "slug": slug, "error": data.get("error")}
            return {"wiki": wiki, "slug": slug, "edited": True, "live": True,
                    "length": data.get("length")}
    except Exception:
        pass
    page = store.get_page(slug)
    if not page:
        return {"wiki": wiki, "error": f"no page '{slug}' in {wiki}"}
    try:
        new_md = edits.apply_to_string(page["markdown"], edits.make_planner(payload))
    except ValueError as exc:
        return {"wiki": wiki, "slug": slug, "error": str(exc)}
    store.update_page(slug, page["title"], new_md, author="ai")
    return {"wiki": wiki, "slug": slug, "edited": True, "live": False}


@mcp.tool
def replace_section(slug: str, heading: str, markdown: str) -> dict:
    """Replace one section — a heading and its content up to the next same-or-
    higher heading — with new markdown (include the heading line in `markdown`).
    `heading` is the exact heading text without the leading #s. This is the
    preferred way to rewrite a single section. Merge-safe live edit."""
    return _text_op(slug, {"op": "replace_section", "heading": heading,
                           "markdown": markdown})


@mcp.tool
def insert_after(slug: str, anchor: str, text: str) -> dict:
    """Insert `text` immediately after the unique snippet `anchor` (e.g. a heading
    line or a sentence). Merge-safe live edit."""
    return _text_op(slug, {"op": "insert", "after": anchor, "text": text})


@mcp.tool
def insert_before(slug: str, anchor: str, text: str) -> dict:
    """Insert `text` immediately before the unique snippet `anchor`."""
    return _text_op(slug, {"op": "insert", "before": anchor, "text": text})


@mcp.tool
def prepend_to_page(slug: str, text: str) -> dict:
    """Insert `text` at the very top of the page."""
    return _text_op(slug, {"op": "prepend", "text": text})


@mcp.tool
def remove_from_page(slug: str, text: str) -> dict:
    """Delete the unique snippet `text` from the page (surgical, merge-safe)."""
    return _text_op(slug, {"op": "remove", "text": text})


@mcp.tool
def replace_page(slug: str, markdown: str) -> dict:
    """Overwrite a page's ENTIRE body — use only to rewrite a page from scratch.
    For changes to an existing page, prefer edit_page (targeted, merge-safe) or
    append_to_page; replace_page discards any concurrent human edits."""
    wiki = _require_wiki()
    try:
        r = httpx.post(f"{WEB}/api/collab/{slug}/replace", json={"markdown": markdown},
                       headers=_headers(), timeout=15)
        if r.status_code == 200:
            return {"wiki": wiki, "slug": slug, "live": True, "length": r.json().get("length")}
    except Exception:
        pass
    page = store.get_page(slug)
    if not page:
        return {"wiki": wiki, "error": f"no page '{slug}' in {wiki}"}
    store.update_page(slug, page["title"], markdown, author="ai")
    return {"wiki": wiki, "slug": slug, "live": False}


@mcp.tool
def delete_page(slug: str) -> dict:
    """Move a page to the trash in the active wiki (restorable, not permanent)."""
    wiki = _require_wiki()
    return {"wiki": wiki, "trashed": store.soft_delete(slug), "slug": slug}


@mcp.tool
def list_trash() -> dict:
    """List trashed (soft-deleted) pages in the active wiki."""
    wiki = _require_wiki()
    return {"wiki": wiki, "trash": store.list_trash()}


@mcp.tool
def restore_page(slug: str) -> dict:
    """Restore a trashed page in the active wiki."""
    wiki = _require_wiki()
    return {"wiki": wiki, "restored": store.restore(slug), "slug": slug}


@mcp.tool
def search(query: str, k: int = 6) -> dict:
    """Hybrid BM25 + vector search over the active wiki only (RAG).

    Results cover **top-level pages**. Sub-pages are deliberately not in this
    index — they live in their parent's own partition — so a hit here is often a
    parent page that merely mentions your subject while the page *about* it is
    one call away: search_subpages(parent_slug, query) searches inside that
    branch. This is the same depth list_pages reports as `children_hidden`."""
    wiki = _require_wiki()
    return {"wiki": wiki, "results": rag.search_chunks(query, k)}


@mcp.tool
def changes_since(since: str = "") -> dict:
    """Change feed for the active wiki: page edits newest-first, each with author
    and timestamp. Pass an ISO datetime ('YYYY-MM-DD HH:MM:SS') to get only
    changes after it — so you can catch up on the human's edits without re-reading
    everything. Omit `since` for the most recent changes."""
    wiki = _require_wiki()
    return {"wiki": wiki, "since": since or None,
            "changes": store.recent_changes(since or None)}


@mcp.tool
def backlinks(slug: str) -> dict:
    """List pages in the active wiki that link to `slug` ('what links here')."""
    wiki = _require_wiki()
    return {"wiki": wiki, "slug": slug, "backlinks": store.backlinks(slug)}


@mcp.tool
def broken_links() -> dict:
    """List wikilinks in the active wiki that point to non-existent pages."""
    wiki = _require_wiki()
    return {"wiki": wiki, "broken": store.broken_links()}


@mcp.tool
def list_templates() -> dict:
    """List page templates in the active wiki, by name.

    Names only — call get_template for a template's actual markdown and schema."""
    wiki = _require_wiki()
    return {"wiki": wiki, "templates": [t["name"] for t in store.templates_list()]}


@mcp.tool
def create_template(name: str, markdown: str, meta_schema: str = "") -> dict:
    """Create a page template, or REPLACE an existing one wholesale.

    Updating an existing template? Read it with get_template first, or change
    just the part you mean with edit_template — this replaces the entire body,
    so anything you did not include is gone.

    Put {{title}} where
    the page title should go — new pages made from it fill that in. Frontmatter is
    fine (e.g. a Character template with HitPoints / Class properties), and the
    body may contain arbitrary HTML in addition to Markdown — it renders (raw HTML
    is on by default; can be turned off per wiki in Settings → Content).

    `meta_schema` optionally declares the shape of that frontmatter, one property
    per line — `name: type`, `*` after the name for required, e.g.
    "hp: str\\nblade*: int\\nrole: player | npc\\nborn: date". Types: str, int,
    float, bool, date, list[str], or a choice list. Pages made from the template
    are stamped `template: <name>` and checked against it; a mismatch is reported
    by get_metadata/set_metadata and never blocks a write. Omit it to leave an
    existing template's schema alone."""
    wiki = _require_wiki()
    store.template_save(name, markdown, meta_schema=(meta_schema or None))
    return {"wiki": wiki, "template": name}


@mcp.tool
def get_template(name: str) -> dict:
    """Read a template's markdown and its metadata schema.

    **Call this before create_template on a template that already exists.**
    create_template replaces the whole body, so editing one without reading it
    first means reconstructing it from a page it produced — and anything the
    template has that the page doesn't show is lost (issue #88). To change part
    of a template, prefer edit_template."""
    wiki = _require_wiki()
    tpl = store.template_by_name(name)
    if not tpl:
        return {"wiki": wiki, "error": f"no template '{name}'"}
    return {"wiki": wiki, "name": tpl["name"], "markdown": tpl["markdown"] or "",
            "meta_schema": tpl["meta_schema"] or ""}


@mcp.tool
def edit_template(name: str, old_text: str, new_text: str) -> dict:
    """PREFERRED way to change an existing template: replace an exact snippet of
    its markdown (`old_text`) with `new_text`, leaving the rest untouched.

    `old_text` must occur exactly once — call get_template first and copy the
    text you mean to replace. Zero matches or several are refused rather than
    guessed at. The metadata schema is left alone.

    Unlike edit_page this is not a live merge: templates have no collaborative
    room, so it is a plain find/replace on the stored markdown. What it avoids is
    overwriting the parts of the template you did not mean to touch."""
    wiki = _require_wiki()
    out = store.template_edit(name, old_text, new_text)
    return {"wiki": wiki, **out}


@mcp.tool
def create_from_template(template_name: str, title: str) -> dict:
    """Create a new page from a named template ({{title}} is filled in)."""
    wiki = _require_wiki()
    page = store.create_from_template(template_name, title)
    if not page:
        return {"wiki": wiki, "error": f"no template '{template_name}'"}
    return {"wiki": wiki, "slug": page["slug"], "title": page["title"]}


@mcp.tool
def list_elements() -> dict:
    """List the wiki's custom elements — reusable structured components (Web
    Components with scoped CSS/JS) invoked from a page via a ```<slug> fenced
    block. Returns each element's slug, name, and field schema."""
    wiki = _require_wiki()
    import json as _json
    out = []
    for e in elements.list_elements():
        try:
            fields = _json.loads(e["fields"] or "[]")
        except Exception:
            fields = []
        out.append({"slug": e["slug"], "name": e["name"], "fields": fields})
    return {"wiki": wiki, "elements": out}


@mcp.tool
def get_element(slug: str) -> dict:
    """Get a custom element's full definition (fields, html, css, js)."""
    wiki = _require_wiki()
    el = elements.get_element(slug)
    if not el:
        return {"wiki": wiki, "error": f"no element '{slug}' in {wiki}"}
    return {"wiki": wiki, **el}


@mcp.tool
def create_element(name: str, fields: list[str], html: str, css: str = "",
                   js: str = "", slug: str = "") -> dict:
    """Create (or update) a custom element — an HTML5 Web Component with Shadow
    DOM (scoped CSS, encapsulated JS). Invoke it in a page with a ```<slug> fenced
    block of `key: value` lines.

    fields: a list like ["title*", "image", "publisher*"] — a trailing * marks a
    required field (a block missing one renders an error). html is the shadow-DOM
    template; field values interpolate as {{field}} (escaped). css is scoped; js
    runs with (root, props, host) and can build richer DOM. Templates and pages
    can require an element's fields. Slug defaults to a slugified name."""
    wiki = _require_wiki()
    saved = elements.save_element(slug, name, fields, html, css, js)
    store.rerender_all()
    return {"wiki": wiki, "slug": saved, "usage": f"```{saved}"}


@mcp.tool
def delete_element(slug: str) -> dict:
    """Delete a custom element. Pages that used it will render nothing for it."""
    wiki = _require_wiki()
    elements.delete_element(slug)
    store.rerender_all()
    return {"wiki": wiki, "deleted": slug}


@mcp.tool
def export_pdf(slug: str, dest_path: str) -> dict:
    """Render a page to a PDF file at `dest_path`."""
    import os

    from . import pdfgen

    wiki = _require_wiki()
    page = store.get_page(slug)
    if not page:
        return {"wiki": wiki, "error": f"no page '{slug}' in {wiki}"}
    data = pdfgen.page_pdf(page["title"], page["html"])
    out = os.path.expanduser(dest_path)
    with open(out, "wb") as f:
        f.write(data)
    return {"wiki": wiki, "slug": slug, "path": out, "bytes": len(data)}


@mcp.tool
def upload_asset(filename: str = "", path: str = "", base64_data: str = "") -> dict:
    """Upload an image / video / audio / file into the active wiki (stored in its
    SQLite DB). Provide either a local `path` (read from disk) or `base64_data`.
    Returns markdown to embed it — images render inline, video/audio get players."""
    import base64 as _b64
    import mimetypes
    import os

    wiki = _require_wiki()
    if path:
        try:
            with open(os.path.expanduser(path), "rb") as f:
                data = f.read()
        except OSError as exc:
            return {"wiki": wiki, "error": str(exc)}
        filename = filename or os.path.basename(path)
    elif base64_data:
        try:
            data = _b64.b64decode(base64_data)
        except Exception as exc:
            return {"wiki": wiki, "error": f"bad base64: {exc}"}
        filename = filename or "asset"
    else:
        return {"wiki": wiki, "error": "provide either path or base64_data"}
    mime = mimetypes.guess_type(filename)[0] or "application/octet-stream"
    asset_id = store.save_image(filename, mime, data)
    url = f"/image/{asset_id}/{filename}"
    return {"wiki": wiki, "id": asset_id, "url": url, "markdown": f"![{filename}]({url})"}


@mcp.tool
def add_comment(slug: str, body: str) -> dict:
    """Leave a comment/note on a page (e.g. 'expand this section')."""
    wiki = _require_wiki()
    r = store.comment_add(slug, body, author="ai")
    return {"wiki": wiki, "comment": r} if r else {"wiki": wiki, "error": "no such page"}


@mcp.tool
def list_comments(slug: str) -> dict:
    """List comments on a page."""
    wiki = _require_wiki()
    return {"wiki": wiki, "slug": slug, "comments": store.comments_list(slug)}


@mcp.tool
def resolve_comment(comment_id: int) -> dict:
    """Mark a comment resolved."""
    wiki = _require_wiki()
    store.comment_resolve(comment_id)
    return {"wiki": wiki, "resolved": comment_id}


@mcp.tool
def propose_edit(slug: str, markdown: str, note: str = "") -> dict:
    """Propose a full-page rewrite for the human to review — it is NOT applied
    until they accept it. Use this for big/risky changes instead of replace_page."""
    wiki = _require_wiki()
    r = store.suggestion_add(slug, markdown, note, author="ai")
    return {"wiki": wiki, "suggestion": r} if r else {"wiki": wiki, "error": "no such page"}


@mcp.tool
def list_suggestions(slug: str = "") -> dict:
    """List pending proposed edits (for a page, or the whole active wiki)."""
    wiki = _require_wiki()
    return {"wiki": wiki, "suggestions": store.suggestions_list(slug or None)}


@mcp.tool
def export_markdown(dest_dir: str) -> dict:
    """Export every page of the active wiki to `dest_dir` as <slug>.md files
    (round-trip to a repo's docs/)."""
    import os

    wiki = _require_wiki()
    n = wikis.export_markdown(wiki, os.path.expanduser(dest_dir))
    return {"wiki": wiki, "written": n, "dir": os.path.expanduser(dest_dir)}


@mcp.tool
def import_markdown(src_dir: str, new_wiki: str = "") -> dict:
    """Read a folder of `<slug>.md` files back in — the reader for export_markdown.

    The round-trip: export to a repo's docs/, edit the text there, bring it
    back. By default it **merges into your active wiki** — a file whose name
    matches an existing page updates that page in place (versioned, so the
    previous text stays in its history), a new name creates a page, and nothing
    is ever deleted. Pass `new_wiki` to land the folder in a freshly created
    wiki instead, leaving the active one untouched.

    The filename is the page's slug. A `title:` line in the frontmatter is the
    page's title (falling back to the first `# heading`, then the filename), and
    `parent:` names the parent page's slug; both are read as structure and do
    not become page properties. `tags:` and every other frontmatter key are kept
    as the page's own. `unplaced` names any page whose `parent:` pointed at a
    page that isn't here — those land at top level.

    Two files claiming the same slug is refused before anything is written.
    """
    import os

    wiki = _require_wiki()
    path = os.path.expanduser(src_dir)
    try:
        r = wikis.import_markdown(path, name=new_wiki or None,
                                  into=None if new_wiki else wiki)
    except ValueError as exc:
        return {"wiki": wiki, "error": str(exc), "dir": path}
    if new_wiki:
        _set_active_wiki(r["slug"])     # you asked for it; work in it
    return {"wiki": r["slug"], "name": wikis.name_of(r["slug"]), "dir": path,
            "created": r["created"], "updated": r["updated"],
            "unplaced": r["unplaced"]}


@mcp.tool
def set_property(slug: str, key: str, value: str) -> dict:
    """Set an arbitrary property on a page (stored as frontmatter). Reference it
    elsewhere as {{Key}} on the same page or {{Slug.Key}} on another page —
    e.g. set_property('meru', 'HitPoints', '42') then write {{Meru.HitPoints}}."""
    wiki = _require_wiki()
    page = store.set_property(slug, key, value)
    if not page:
        return {"wiki": wiki, "error": f"no page '{slug}' in {wiki}"}
    return {"wiki": wiki, "slug": slug, "key": key, "value": value}


@mcp.tool
def check_pages(seen: dict) -> dict:
    """Re-check pages you already read — cheaply, without pulling them back.

    Anything you read earlier in this conversation may since have been edited by
    the human or another agent, and your transcript will still show the OLD text
    as if it were current. Pass what you last saw and this tells you what to
    re-read, returning no page bodies at all.

    `seen` maps slug -> the `version` (preferred) or `updated_at` you got from
    get_page, e.g. {"meru": "a1b2c3d4e5f6", "characters": "9f8e7d6c5b4a"}.

    Returns `stale` (re-read these with get_page), `unchanged`, `missing`
    (deleted or renamed), `trashed`, and `current` (slug -> the version now), so
    you can update what you're holding. Detects unsaved live edits too — a human
    typing right now is exactly when your copy is most wrong."""
    wiki = _require_wiki()
    if not isinstance(seen, dict) or not seen:
        return {"wiki": wiki, "error": "seen must be a non-empty object of "
                                       "slug -> version (or updated_at)"}
    slugs = list(seen)[:200]

    # One round trip to the web app, which owns the live CRDT rooms.
    info: dict = {}
    try:
        r = httpx.post(f"{WEB}/api/collab/versions", headers=_headers(),
                       json={"slugs": slugs}, timeout=15)
        if r.status_code == 200:
            info = r.json().get("pages", {})
    except Exception:
        pass

    stale, unchanged, missing, trashed, current = [], [], [], [], {}
    for slug in slugs:
        row = info.get(slug)
        if row is None:                       # web app unreachable — use the DB
            page = store.get_page(slug)
            row = ({"exists": False} if not page else
                   {"exists": True,
                    "version": store.content_version(page["markdown"]),
                    "updated_at": page.get("updated_at"),
                    "trashed": bool(page.get("deleted_at")), "live": False})
        if not row.get("exists"):
            missing.append(slug)
            continue
        if row.get("trashed"):
            trashed.append(slug)
        current[slug] = row["version"]
        # Accept either a content version or the older updated_at as the token.
        was = str(seen.get(slug) or "")
        if was in (row["version"], str(row.get("updated_at") or "")):
            unchanged.append(slug)
        else:
            stale.append(slug)
    return {"wiki": wiki, "stale": stale, "unchanged": unchanged,
            "missing": missing, "trashed": trashed, "current": current}


@mcp.tool
def get_metadata(slug: str) -> dict:
    """Everything *about* a page without its body: all properties, tags, parent
    and children, starred, and created/updated/deleted timestamps.

    Use this to DISCOVER what a page records — get_property needs a key you
    already know, this returns them all — and to check freshness (`updated_at`)
    or whether the page is in the bin (`trashed`) before acting on it.

    `schema` reports the page against the template it came from: `fields` is what
    that template expects, `errors` lists properties that do not match, and
    `values` gives them coerced (an int field as an int). `ok` with no fields
    means nothing constrains this page."""
    wiki = _require_wiki()
    meta = store.page_metadata(slug)
    if meta is None:
        return {"wiki": wiki, "error": f"no page '{slug}' in {wiki}"}
    return {"wiki": wiki, **meta}


@mcp.tool
def set_metadata(slug: str, properties: dict) -> dict:
    """Set several page properties at once, e.g.
    {"HitPoints": "42", "Class": "Guardian"}.

    One rewrite and one history entry for the whole batch, unlike calling
    set_property repeatedly. A null value removes that property. Properties are
    frontmatter, so they can be referenced from any page as {{Key}} (same page)
    or {{Slug.Key}} (cross-page).

    The write always lands. If the page came from a template that declares a
    metadata schema, the returned `schema` says whether what you wrote matches it
    — check `schema.errors` and fix your value rather than assuming it was
    accepted as the type the template expects."""
    wiki = _require_wiki()
    if not isinstance(properties, dict) or not properties:
        return {"wiki": wiki, "error": "properties must be a non-empty object"}
    page = store.set_properties(slug, properties)
    if not page:
        return {"wiki": wiki, "error": f"no page '{slug}' in {wiki}"}
    meta = store.page_metadata(slug) or {}
    return {"wiki": wiki, "slug": slug, "properties": meta.get("properties", {}),
            "schema": meta.get("schema"), "updated_at": meta.get("updated_at")}


@mcp.tool
def get_property(slug: str, key: str) -> dict:
    """Get a page's property value (from its frontmatter). To see every property
    at once, use get_metadata."""
    wiki = _require_wiki()
    return {"wiki": wiki, "slug": slug, "key": key,
            "value": store.get_property(slug, key)}


@mcp.tool
def list_tags() -> dict:
    """List tags in the active wiki with page counts. Tag a page by adding a
    frontmatter block: ---\\ntags: character, spirit\\n---"""
    wiki = _require_wiki()
    return {"wiki": wiki, "tags": store.all_tags()}


@mcp.tool
def pages_by_tag(tag: str) -> dict:
    """List pages in the active wiki tagged with `tag` (an auto-index)."""
    wiki = _require_wiki()
    return {"wiki": wiki, "tag": tag, "pages": store.pages_with_tag(tag)}


@mcp.tool
def clone_page(slug: str) -> dict:
    """Duplicate a page as a new top-level page ('<Title> (copy)')."""
    wiki = _require_wiki()
    page = store.clone_page(slug)
    if not page:
        return {"wiki": wiki, "error": f"no page '{slug}' in {wiki}"}
    return {"wiki": wiki, "slug": page["slug"], "title": page["title"]}


@mcp.tool
def set_parent(slug: str, parent_slug: str = "") -> dict:
    """Make `slug` a child of `parent_slug` (empty to make it top-level again).
    Child pages are hidden from the sidebar and excluded from the main search
    index (they live in the parent's own partition). Use search_subpages to
    search within a parent."""
    wiki = _require_wiki()
    page = store.set_parent(slug, parent_slug or None)
    if not page:
        return {"wiki": wiki, "error": f"could not set parent for '{slug}'"}
    return {"wiki": wiki, "slug": slug, "parent": parent_slug or None}


@mcp.tool
def list_children(parent_slug: str) -> dict:
    """List the child pages of `parent_slug` (they're hidden from the sidebar)."""
    wiki = _require_wiki()
    return {"wiki": wiki, "parent": parent_slug, "children": store.children(parent_slug)}


@mcp.tool
def search_subpages(parent_slug: str, query: str, k: int = 6) -> dict:
    """Hybrid search restricted to one parent's child pages (its own index
    partition) — the sub-pages `search` leaves out, kept separate so a big
    sub-collection can't flood a wiki-wide result set. Reach for it when `search`
    returns the parent rather than the specific page, or when list_pages reports
    `children_hidden`; list_children(parent_slug) names what is in the branch."""
    wiki = _require_wiki()
    parent = store.get_page(parent_slug)
    if not parent:
        return {"wiki": wiki, "error": f"no page '{parent_slug}' in {wiki}"}
    return {"wiki": wiki, "parent": parent_slug,
            "results": rag.search_subtree(query, parent["id"], k)}


@mcp.tool
def version() -> dict:
    """Return the running Jamgraf release version. No wiki selection required."""
    # `waikiki_version` too: the key an agent or script written before the rename
    # reads. Same value; dropping it is a later decision, not a side effect.
    return {"jamgraf_version": config.VERSION, "waikiki_version": config.VERSION}


@mcp.tool
def list_order() -> dict:
    """List the top-level pages in the wiki's Custom (manual) sidebar order."""
    wiki = _require_wiki()
    return {"wiki": wiki, "order": store.custom_order()}


@mcp.tool
def get_order(slug: str) -> dict:
    """Return a page's 0-indexed position in the Custom order (null if it's not a
    top-level page)."""
    wiki = _require_wiki()
    order = store.custom_order()
    return {"wiki": wiki, "slug": slug,
            "position": order.index(slug) if slug in order else None,
            "count": len(order)}


@mcp.tool
def set_order(slug: str, position: int) -> dict:
    """Move `slug` to `position` (0-indexed) in the Custom sidebar order. The page
    is removed and re-inserted: items between its old and new spots shift by one,
    the rest keep their positions. E.g. set_order('third-article', 1) makes it
    second and bumps the former second page to third."""
    wiki = _require_wiki()
    order = store.move_page_order(slug, position)
    if order is None:
        return {"wiki": wiki, "error": f"no top-level page '{slug}' in {wiki}"}
    return {"wiki": wiki, "order": order, "position": order.index(slug)}


@mcp.tool
def list_docs() -> dict:
    """List Jamgraf's built-in documentation pages (the Help wiki: usage, editing,
    templates, AI/chat, etc.), without changing your active wiki. Read one with
    read_doc(slug)."""
    if not wikis.exists(config.HELP_WIKI):
        return {"docs": []}
    tok = db.current_wiki.set(config.HELP_WIKI)
    try:
        docs = [{"slug": p["slug"], "title": p["title"]}
                for p in store.list_pages(include_children=True)]
    finally:
        db.current_wiki.reset(tok)
    return {"docs": docs}


@mcp.tool
def read_doc(slug: str) -> dict:
    """Read a documentation page (Help wiki) by slug — e.g. 'templates',
    'editing-formatting' — without switching your active wiki. See list_docs()."""
    tok = db.current_wiki.set(config.HELP_WIKI)
    try:
        page = store.get_page(slug)
    finally:
        db.current_wiki.reset(tok)
    if not page:
        return {"error": f"no doc '{slug}' — call list_docs() for the list"}
    return {"slug": page["slug"], "title": page["title"], "markdown": page["markdown"]}


@mcp.tool
def read_log(limit: int = 200, query: str = "", kind: str = "") -> dict:
    """Read the access log — every request received and call made across the app
    and this MCP server, plus errors. `kind` filters to HTTP/MCP/CLI/ERROR;
    `query` is a case-insensitive substring. Newest first. Use this to diagnose
    timeouts and failures. No wiki selection required."""
    return {"entries": accesslog.read(limit=min(max(limit, 1), 1000),
                                      query=query, kind=kind)}


# Keys the MCP set_setting tool may write. Deliberately excludes settings with
# heavy side effects (allow_html → re-render all; embedder_* / model_library →
# re-index all) — change those in the browser.
_SETTABLE = {
    "image_style_prompt", "image_cli", "image_model",
    "gen_provider", "gen_model", "gen_model_local", "ollama_url",
    "chat_provider", "chat_model", "theme",
    "retention_versions", "retention_trash_days",
}


@mcp.tool
def get_settings() -> dict:
    """Return all settings for the active wiki (theme, AI providers/models, image
    house style + CLI, retention, …). Settings are per-wiki."""
    wiki = _require_wiki()
    return {"wiki": wiki, "settings": db.all_settings()}


@mcp.tool
def set_setting(key: str, value: str) -> dict:
    """Set one setting for the active wiki. Allowed keys: image_style_prompt,
    image_cli, image_model, gen_provider, gen_model, gen_model_local, ollama_url,
    chat_provider, chat_model, theme, retention_versions, retention_trash_days.
    Other keys (embedder, allow_html) are read-only here to avoid heavy re-index/
    re-render — change those in the browser."""
    wiki = _require_wiki()
    if key not in _SETTABLE:
        return {"wiki": wiki, "error": f"'{key}' is not settable via MCP",
                "allowed": sorted(_SETTABLE)}
    value = "" if value is None else str(value)
    if key == "gen_provider" and value not in ("anthropic", "ollama"):
        return {"wiki": wiki, "error": "gen_provider must be 'anthropic' or 'ollama'"}
    if key == "chat_provider" and value not in ("claude", "gemini"):
        return {"wiki": wiki, "error": "chat_provider must be 'claude' or 'gemini'"}
    if key in ("retention_versions", "retention_trash_days"):
        try:
            value = str(max(0, int(value)))
        except ValueError:
            return {"wiki": wiki, "error": f"{key} must be a non-negative integer"}
    db.set_setting(key, value)
    return {"wiki": wiki, "key": key, "value": value}


@mcp.tool
def generate_image(slug: str, description: str) -> dict:
    """Generate an illustration for a page and return markdown to embed it.

    Two steps run locally: `claude` turns the article + your `description` into a
    vivid image prompt (applying the wiki's house style from Settings), then the
    configured image CLI (agy/gemini) renders a 1024x1024 PNG into the article's
    own folder — shared per article so repeated images stay visually consistent.
    The PNG is stored as a normal wiki image; returns {url, markdown, prompt}.
    Place the markdown yourself with edit_page/append_to_page. Requires the image
    CLI to be installed locally (see the Help → CLI debug view if it fails)."""
    wiki = _require_wiki()
    cli = db.get_setting("image_cli", "agy")
    model = db.get_setting("image_model", "")
    result = imagegen.generate(slug, description, cli, model)
    return {"wiki": wiki, **result}


# --- Jamgraf Pro (issue #58) -------------------------------------------------------
#
# Same `kahala` module the browser routes call, per rule 5 -- an agent and a
# human get the same transfer, the same gates and the same wording.
#
# Deliberately NOT exposed here: linking, cloning and signing in. Those three
# *establish* a destination or a credential, and both need the person at the
# machine -- sign-in needs their browser, and choosing where a wiki gets sent is
# theirs to make. An agent may move content along a route the owner already set
# up; it may not create one.


@mcp.tool
def kahala_status() -> dict:
    """Whether this wiki is linked to a Jamgraf Pro wiki, and whether we're signed in.

    Jamgraf Pro is the hosted server (formerly called Jamgraf Pro, which is why the
    tool names still say `kahala`). Touches no network. `linked` false means the
    person at the machine has not connected this wiki to a Jamgraf Pro one yet;
    `signed_in` false means push and pull will refuse until they sign in from
    Jamgraf's "Sync with Jamgraf Pro" pane. `linked` is local configuration
    only: `last_pull` / `last_push` say when a transfer last succeeded, and an
    empty `last_pull` with `tracked` true means nothing has ever been pulled --
    so an empty wiki here says nothing about whether the remote is empty."""
    active = _require_wiki()
    return jamgrafpro.status(active)


@mcp.tool
def kahala_push(full: bool = False) -> dict:
    """Send this wiki up to its linked Jamgraf Pro wiki.

    Sends only what changed by default, falling back to the whole wiki when the
    far end can't take an incremental transfer; `full=True` forces the whole
    wiki. The result's `mode` says which actually ran.

    **Merges, and deletes nothing there**: pages are added or updated by slug, so
    a page deleted here is still on Jamgraf Pro afterwards. Needs owner/admin
    rights on that wiki, which Jamgraf Pro enforces. Returns ok=false with a plain reason
    when the wiki isn't linked, the sign-in has expired, or Jamgraf Pro is
    unreachable -- none of which changes anything locally."""
    active = _require_wiki()
    return jamgrafpro.push(active, full=full)


@mcp.tool
def kahala_pull(full: bool = False) -> dict:
    """Bring the linked Jamgraf Pro wiki down into this one.

    Fetches only what changed by default; `full=True` forces the whole wiki, and
    the result's `mode` says which ran. Custom elements, templates and images
    travel with the changes, so a page never arrives referring to a definition
    that didn't.

    **Merges, and deletes nothing here**: pages arrive by slug, updating what
    exists and adding what doesn't. Local pages the remote doesn't have are left
    alone. An incompatible or malformed transfer is refused whole rather than
    half-applied."""
    active = _require_wiki()
    return jamgrafpro.pull(active, full=full)
@mcp.tool
def report_bug(title: str, body: str, tool: str = "") -> dict:
    """File a bug or a limitation you hit in Jamgraf itself.

    Use this the moment you hit it, while you still have the failing call and
    its arguments — that detail is the whole value of the report and it does not
    survive the end of a task. `tool` is the Jamgraf tool that misbehaved, if
    one did.

    **This does not publish anything.** The report is queued in Jamgraf for the
    person to read and submit themselves, for two reasons worth knowing: filing
    directly would mean this app holding a GitHub token, and a report written at
    the point of failure often quotes the wiki's own content — which on a public
    tracker is a privacy leak, not just noise. So write it as if a person will
    read it before the world does, because one will. Say what you expected, what
    happened, and the exact call. Don't paste page content you don't need.

    Jamgraf adds its version, the active wiki and `tool` itself; no need to
    repeat those."""
    active = _active_wiki() or ""
    return bugreports.add(title, body, wiki=active, tool=tool)


def _silence_stdout_noise() -> None:
    """Keep third-party libraries off stdout.

    This server speaks JSON-RPC over stdio, so **stdout is the protocol channel**.
    Anything else written there corrupts the stream and the client stops being able
    to parse replies — it then hangs on every subsequent call until restarted,
    with no error on either side. fastembed / huggingface / onnxruntime print
    download-progress bars to stdout on a model's first load, which is exactly the
    kind of stray write that kills the transport.
    """
    for var, val in (("HF_HUB_DISABLE_PROGRESS_BARS", "1"),
                     ("HF_HUB_DISABLE_TELEMETRY", "1"),
                     ("TQDM_DISABLE", "1")):
        os.environ.setdefault(var, val)


def main() -> None:
    # The command Claude runs is a relay, and this server is its child: Claude
    # keeps one process for a whole session, so serving from it directly is how
    # an upgraded install went on running the old code (see jamgraf/mcprelay.py).
    # Decided before anything opens a wiki — the relay must hold none.
    if not mcprelay.is_child():
        sys.exit(mcprelay.main())
    _silence_stdout_noise()
    db.init_db()
    accesslog.setup()
    _install_access_log()
    # No active wiki on startup, by design: the agent must choose one. Restoring
    # a previous choice is what let one agent inherit another's wiki (issue #11).
    mcp.run()


if __name__ == "__main__":
    main()
