"""Linking a local wiki to a Jamgraf Pro one: clone it down, push it up, pull it back.

Jamgraf Pro is the multi-tenant server half of the same wiki (good-place
``services/jamgraf-pro``, formerly ``services/kahala``). People know it as
**Jamgraf Pro**, and every string this module returns says so; "Jamgraf Pro" in the
code is the code name, kept because routes, tool names and registry keys are
addresses other things hold. Both ends speak the shared, version-gated
``wiki-interchange`` format -- Jamgraf through its vendored copy -- so this
module is only the **wire**: it moves a whole-wiki bundle over Jamgraf Pro's
``/api/interchange/*`` routes and hands it to :mod:`store`, which is where every
write already goes.

What travels, and what deliberately does not
--------------------------------------------
The bundle is **content only** (CLAUDE.md rule 7). Pages as canonical Y.Docs,
hierarchy by slug, order, elements, templates, images. Never ``tenant_id`` or
``wiki_id``: Jamgraf Pro re-attaches those from the caller's own server-side scope,
and the format's own guard refuses a payload carrying them. Embeddings are never
shipped either -- they are derived, and they are regenerated locally on import.

Three facts worth being blunt about
-----------------------------------
1. **Push and pull both merge; neither deletes.** Jamgraf Pro's importer merges by
   slug and removes nothing, and so does ours. A page you deleted locally will
   still be on Jamgraf Pro after a push, and will come back on the next pull. That is
   the honest behaviour of a snapshot round-trip and the UI says so in those
   words -- calling it "upload" or "sync" would set up exactly the surprise
   issue #58 warned about.
2. **The link is local.** ``wikis.get_link`` keeps the address and the remote
   slug in the registry, never in the wiki file, so it cannot travel to whoever
   you share a wiki with. No credential is stored there at all.
3. **We never follow a redirect.** Every request carries a bearer token, and
   ``httpx`` re-sends the ``Authorization`` header when it follows a 3xx -- which
   hands the token to whatever host the response names. All of these clients set
   ``follow_redirects=False`` and treat a 3xx as a refusal to be reported.

Reachability is never assumed. An unreachable Jamgraf Pro, an expired sign-in, and a
wiki the account cannot see are all normal states that report themselves and
change nothing locally.
"""
from __future__ import annotations

import contextlib
import json
import tempfile
from pathlib import Path
from urllib.parse import quote, urlsplit, urlunsplit

import httpx

from . import appconfig, db, jamgrafproauth, jamgrafproworkspace, secretstore, store, wikis
from .vendor import wiki_interchange as wi

# A real wiki is ~215 pages / ~57MB, so reads and writes get room while the
# connect timeout stays short -- an unreachable host should fail quickly. The
# read timeout sits just past the hosted server's 600s load-balancer timeout
# (good-place `jamgraf-pro-backendconfig.yaml`): Jamgraf Pro imports a push
# inside the request, so the slow end is its answer, and giving up first would
# turn a push that is still landing into "couldn't reach".
_TIMEOUT = httpx.Timeout(connect=10.0, read=660.0, write=300.0, pool=10.0)

_UA = "Jamgraf"

# Where a link form starts when nothing on this machine is linked yet (#117).
# Overridable like the issuer, for anyone running their own Jamgraf Pro.
DEFAULT_BASE_URL = "https://jamgraf.verinfast.com"

# The retired `kahala.<apex>` hosts and the host each one now redirects to --
# the same pairs as Jamgraf Pro's own `legacyHostRedirects` (good-place
# `deploy/*/values.yaml`). Issue #114.
#
# Those hosts answer every request with a 301/308, and we never follow one
# (module docstring, fact 3): `httpx` would re-send the bearer token to whatever
# host the redirect names. So the rewrite happens HERE, before the request
# exists, and only for pairs written down in this table -- which is the
# difference between "we know where this host went" and "a response told us to
# go somewhere". Like `calendarfeed.ALLOWED_HOSTS`, adding a pair is a security
# decision, not a convenience: the token goes wherever the right-hand side says.
LEGACY_HOSTS = {
    "kahala.kwirker.com": "jamgraf.kwirker.com",
    "kahala.verinfast.com": "jamgraf.verinfast.com",
}


def default_base_url() -> str:
    return canonical_base(appconfig.get("kahala_base_url") or DEFAULT_BASE_URL)


# --- which sign-in a Jamgraf Pro needs (#95) -----------------------------------
#
# A link names its own Jamgraf Pro, so it has to be able to name that server's
# sign-in too -- otherwise "choose where to upload" comes with "but only as the
# one identity this install has". The Keychain account was always keyed by
# issuer (`jamgrafproauth._account`), so several sign-ins already coexist; what was
# missing is a way to say which one a request needs. Precedence, most specific
# first: what the person configured for that address, what a link to it
# recorded, what the server advertises, then the install-wide default -- which
# is exactly what every link used before, so nothing that worked stops working.


def configured_issuers() -> dict:
    """``kahala_issuers`` from app_config.json: {Jamgraf Pro address: issuer}."""
    raw = appconfig.get("kahala_issuers")
    if not isinstance(raw, dict):
        return {}
    return {canonical_base(str(k)): str(v).rstrip("/")
            for k, v in raw.items() if k and v}


def issuer_for(base_url: str, lk: dict | None = None,
               discover: bool = False) -> str:
    """The sign-in server a request to ``base_url`` needs a token from.

    ``discover`` lets this ask the server (`jamgrafproauth.advertised_issuer`); it
    is set only on paths that are about to go to the network anyway, so the
    pane can call this freely.
    """
    return _resolve_issuer(base_url, lk, discover)[0]


def _resolve_issuer(base_url: str, lk: dict | None = None,
                    discover: bool = False) -> tuple[str, str]:
    """`issuer_for`, plus where the answer came from: ``configured``,
    ``link``, ``advertised`` or ``default``."""
    base = canonical_base(base_url)
    mine = configured_issuers().get(base)
    if mine:
        return mine, "configured"
    links = [lk] if lk else []
    links += [wikis.get_link(w["slug"]) for w in wikis.list_wikis()]
    for other in links:
        if (other and other.get("issuer")
                and canonical_base(other.get("base_url", "")) == base):
            return other["issuer"].rstrip("/"), "link"
    if base:
        found = jamgrafproauth.advertised_issuer(base, cached_only=not discover)
        if found:
            return found, "advertised"
    return jamgrafproauth.issuer(), "default"


def signin_issuer(slug: str, base_url: str = "") -> str:
    """Which sign-in the pane's button starts: for the address being linked
    when one is given, else for this wiki's link (or the address its link form
    suggests). Raises ValueError for an address no token may be sent to.

    Reached by GET, which the same-origin check doesn't cover, so any web page
    can make this run with a ``base`` of its choosing. Only an address this
    install already uses may be *asked*; anything else answers from what the
    picker already learned -- its POST is same-origin, and only runs once the
    person has confirmed the host by name. Otherwise this would be a second
    route fetching a caller-chosen address (rule 10).
    """
    lk = _canonical(wikis.get_link(slug)) if wikis.exists(slug) else None
    base = canonical_base(base_url) if base_url else (
        (lk or {}).get("base_url") or suggested_link(slug)["base_url"])
    if not _sendable(base):
        raise ValueError(f"{base} isn't an https address, so there is no "
                         "sign-in to start for it.")
    return issuer_for(base, lk, discover=known_base(base))


def _recordable(resolved: tuple[str, str]) -> str:
    """What a new link should remember of the issuer it was made with.

    The very issuer the operation used -- never a second lookup, which could
    answer differently and leave the link naming a realm it was not made
    with. Only one that came from the server or from another link, though:
    the configured and the install-wide ones are read live, so recording them
    would pin a link to a value that may later be changed on purpose. One
    learned from another link *is* recorded, or unlinking that wiki would
    quietly move this one to the default realm.
    """
    iss, source = resolved
    return iss if source in ("link", "advertised") else ""


def canonical_base(base_url: str) -> str:
    """``base_url`` trimmed, with a retired host swapped for its successor.

    Exact host match only, and only for https: a legacy name on another scheme
    or port is left alone and gets whatever refusal it would have got anyway.
    So does an address too malformed to parse (an unclosed ``[``, a port that
    isn't a number): ``urlsplit`` raises on those, and a raise here was a 500
    where the person should have read that the address is wrong.
    """
    base_url = (base_url or "").strip().rstrip("/")
    try:
        parts = urlsplit(base_url)
        port = parts.port
    except ValueError:
        return base_url
    new = LEGACY_HOSTS.get((parts.hostname or "").lower())
    if parts.scheme != "https" or new is None or port not in (None, 443):
        return base_url
    return urlunsplit(("https", new, parts.path, parts.query, parts.fragment))


# --- the link ----------------------------------------------------------------

# A wiki's name on Jamgraf Pro is **one path segment** of the interchange URL. These
# characters would make it more than that: `/` and `\` add segments, `?` and `#`
# end the path and start a query or fragment, and `%` would be read as the start
# of an escape. `..` is the same problem spelled differently.
#
# The name is typed by the owner, so this is not an injection from outside -- but
# a mistyped name must be *reported*, not quietly used to address some other
# route on that host with the bearer token attached. Refused here, and escaped
# again in `_wiki_url` on the way out, because the two guards fail differently:
# this one tells the person, that one holds even if some later caller skips this.
_BAD_IN_REMOTE = ("/", "\\", "?", "#", "%")


def _bad_remote(remote: str) -> str:
    """Why ``remote`` can't name a wiki on Jamgraf Pro, or "" when it can."""
    if remote in (".", ".."):
        return f"“{remote}” isn't the name of a wiki on Jamgraf Pro."
    for ch in _BAD_IN_REMOTE:
        if ch in remote:
            return (f"A wiki's name on Jamgraf Pro can't contain “{ch}”. Use the name "
                    "as it appears there, with nothing around it.")
    if any(ch < " " or ch == "\x7f" for ch in remote):
        return "That wiki name contains a character that can't be sent."
    # Jamgraf Pro addresses a wiki by its SLUG, not its display name, and its Wikis
    # page shows both ("StartupOS /startupos") -- so the name is the one that
    # catches the eye and the slug is the one the wire needs. Linking to the
    # display name produces a 404 that reads like a permissions problem, hours
    # later, at push time. Caught here instead, with the answer in hand: both
    # sides derive slugs with the same `slugify`, so we can say what it will be.
    guess = wikis.slugify(remote)
    if guess != remote:
        return (f"Jamgraf Pro addresses a wiki by its slug, not its display name — "
                f"its Wikis page shows both, like “{remote} /{guess}”. "
                f"Use “{guess}”. (If that wiki's slug ends in a number, Jamgraf Pro "
                "hit a name collision when it was created; copy the slug from "
                "that page instead.)")
    return ""


def link(slug: str, base_url: str, remote: str, create: bool = False,
         workspace: str = "") -> dict:
    """Record that local wiki ``slug`` corresponds to ``remote`` on ``base_url``.

    Local only, unless ``create``: then the wiki is made on Jamgraf Pro first
    (or found already there) and the link is recorded only once that worked --
    a link to a wiki that doesn't exist is the state that used to surface hours
    later as a push 404 (#114).

    The link records its **workspace** (#107). An account in more than one has
    to choose; one in a single workspace gets it recorded without asking, so a
    later invitation into a second one can't move this link.
    """
    base_url = canonical_base(base_url)
    remote = (remote or "").strip()
    if not wikis.exists(slug):
        return _err("There is no local wiki by that name.")
    if not base_url or not remote:
        return _err("A Jamgraf Pro address and the name of the wiki there are both "
                    "needed.")
    if not _sendable(base_url):
        return _err(f"{base_url} isn't an https address. A sign-in token is "
                    "sent with every request, so this has to be https.")
    wrong = _bad_remote(remote)
    if wrong:
        return _err(wrong)
    before = wikis.get_link(slug)       # a slower link must not undo a newer one
    resolved = _resolve_issuer(base_url, discover=True)
    iss = resolved[0]
    workspace, wrong = jamgrafproworkspace.choose(
        workspace, jamgrafproworkspace.from_token(jamgrafproauth.access_token(iss)))
    if wrong:
        return _err(wrong)
    old = _canonical(before) or {}
    if (not workspace and old.get("workspace") and old["base_url"] == base_url
            and old.get("remote") == remote):
        # Re-saving the same link with no choice made (the token's groups
        # unreadable, say) keeps the workspace it already knew rather than
        # quietly handing the choice back to the server's default.
        workspace = old["workspace"]
    made: dict = {}
    if create:
        made = _ensure_remote(base_url, remote, wikis.name_of(slug), workspace,
                              iss=iss)
        if not made["ok"]:
            return made
        remote = made["remote"]
    if not wikis.set_link(slug, base_url, remote, workspace, expect=before,
                          issuer=_recordable(resolved)):
        # The local wiki went away, or another link was saved for it, while the
        # server was answering. Say what is true: the wiki may now exist there,
        # and this request's link was not recorded over the newer state.
        why = ("The local wiki was removed while this was running"
               if not wikis.exists(slug) else
               "This wiki's link was changed while this was running")
        return _err(f"{why}, so nothing was linked." + (
            f" “{remote}” was created on Jamgraf Pro and is still there."
            if made.get("created") else ""))
    return {"ok": True, "error": "", "base_url": base_url, "remote": remote,
            "workspace": workspace,
            "created": made.get("created", False), "note": made.get("note", "")}


def unlink(slug: str) -> dict:
    """Forget the link. Nothing is deleted on either side."""
    wikis.clear_link(slug)
    return {"ok": True, "error": ""}


def suggested_link(slug: str) -> dict:
    """Sensible defaults for the link form: {base_url, remote}.

    ``remote`` defaults to this wiki's **own slug**, because that is nearly
    always what it is called on the other side, and because the field wants a
    slug rather than a display name -- Jamgraf Pro derives its slug from the name you
    type into its form, so "StartupOS" and "startupos" are not interchangeable
    there. Offering the local slug also matches what a create-on-Jamgraf Pro call
    would ask for.

    ``base_url`` comes from any wiki already linked on this machine: people have
    one Jamgraf Pro, not one per wiki, and re-typing it is the step where a typo turns
    into a 404 that reads like a permissions problem. With nothing linked yet it
    is the hosted Jamgraf Pro (#117) rather than an empty field with an
    ``example.com`` placeholder in it.
    """
    for other in wikis.list_wikis():
        lk = wikis.get_link(other["slug"])
        if lk and lk.get("base_url"):
            return {"base_url": canonical_base(lk["base_url"]), "remote": slug}
    return {"base_url": default_base_url(), "remote": slug}


def status(slug: str) -> dict:
    """Everything the UI and the MCP tool need, without touching the network."""
    lk = _canonical(wikis.get_link(slug)) or {}
    # The sign-in this wiki needs: its link's server, or -- not linked yet --
    # the server its link form will suggest. Never discovered here: this runs
    # on every render, and must not touch the network.
    iss = issuer_for(lk.get("base_url") or suggested_link(slug)["base_url"], lk)
    can, why = jamgrafproauth.can_sign_in(iss)
    return {
        "wiki": slug,
        "linked": bool(lk),
        "base_url": lk.get("base_url", ""),
        "remote": lk.get("remote", ""),
        # Which workspace the link lands in (#107); "" for a link made before
        # Jamgraf recorded one, which the pane says rather than guessing.
        "workspace": lk.get("workspace", ""),
        # "linked" is local configuration and says nothing about the remote;
        # these say whether content ever actually moved (issue #101). Empty
        # means "no record", and `tracked` tells the two empties apart: a link
        # made by this version that has no `last_pull` was never pulled, while a
        # link made before Jamgraf kept a record may have been pulled many times
        # -- calling that "never" would be a new false statement in place of the
        # old one.
        "linked_at": lk.get("linked_at") or "",
        "last_pull": lk.get("last_pull") or "",
        "last_push": lk.get("last_push") or "",
        "tracked": bool(lk.get("linked_at")),
        # A transfer that began and never reported back: still running (here
        # or in the MCP server), or stopped after the data moved and before
        # it was written down. Either way not "never".
        "pull_started": lk.get("pull_started") or "",
        "push_started": lk.get("push_started") or "",
        "signed_in": jamgrafproauth.signed_in(iss) if can else False,
        "can_sign_in": can,
        "reason": why,
        "secure_store": secretstore.available(),
        # Named, not assumed: this pane used to tell every reader the token was
        # in "your Keychain", which on Windows names something they do not have
        # and hides the store that actually holds it.
        "store_name": secretstore.store_name(),
        # WHICH Jamgraf Pro the sign-in is for. "Signed in." on its own is a claim
        # the reader cannot check, and there is more than one Jamgraf Pro — so name
        # the realm, and let the pane say that one sign-in covers the install.
        "issuer": iss,
        # Whether that is the install-wide sign-in, or one this link's server
        # needs of its own -- the pane says which, since signing out of one
        # leaves the other alone.
        "issuer_is_default": iss == jamgrafproauth.issuer(),
        "default_issuer": jamgrafproauth.issuer(),
        # The server's own Wikis page. Jamgraf can create a wiki there now
        # (`create_remote`, #114), but a server older than that route can't be
        # asked to, and this is where the person does it by hand instead.
        "manage_url": f"{lk['base_url']}/wikis" if lk.get("base_url") else "",
    }


# --- creating and finding wikis there (#114, #117) ----------------------------


def create_remote(slug: str) -> dict:
    """Make the linked wiki on Jamgraf Pro, or confirm it is already there.

    ``PUT /api/interchange/wikis/{remote}``: idempotent, so pressing it on a wiki
    that exists is a harmless "already there". Gated server-side on OWNER/ADMIN
    of the caller's workspace, the same gate as the push it exists to serve.
    """
    if not wikis.exists(slug):
        return _err("There is no local wiki by that name.")
    lk = _canonical(wikis.get_link(slug))
    if not lk:
        return _err("This wiki isn't linked to a Jamgraf Pro wiki yet.")
    return _ensure_remote(lk["base_url"], lk["remote"], wikis.name_of(slug),
                          lk.get("workspace", ""),
                          iss=issuer_for(lk["base_url"], lk))


def _sendable(base_url: str) -> bool:
    """https with a host, and a port that parses: somewhere a token may go."""
    if not jamgrafproauth.secure_url(base_url):
        return False
    try:
        urlsplit(base_url).port
    except ValueError:
        return False
    return True


def known_base(base_url: str) -> bool:
    """Whether ``base_url`` is a Jamgraf Pro this install already trusts.

    That is the default address, or one some local wiki is already linked to --
    a link is the person saying "my token goes here", and push and pull already
    send it there. Anything else is an address merely *typed*, and the picker
    may not send the token to it until the person asks (see `remote_wikis`).
    """
    base_url = canonical_base(base_url)
    if base_url == default_base_url():
        return True
    for w in wikis.list_wikis():
        lk = _canonical(wikis.get_link(w["slug"]))
        if lk and lk["base_url"] == base_url:
            return True
    return False


def remote_wikis(base_url: str, confirmed: bool = False,
                 workspace: str = "") -> dict:
    """The wikis this account can see on ``base_url``, for a picker (#117).

    ``GET /api/wikis`` answers for the caller's **workspace** (tenant) and names
    it, so the pane can say where a link will land instead of leaving the
    person to guess (#107). Each entry carries the local wiki already linked to
    it, if any, so the picker can say "already here" rather than offer a second
    clone.

    The address is the caller's. That is why the route serving this is a POST:
    the middleware's same-origin check covers every POST under ``/kahala``, and
    a GET would let any web page aim our bearer token at a host it names.

    Same-origin says *who* may ask, not *where* the token goes, and the pane
    looks a list up as an address is typed. So an address that isn't
    `known_base` is answered with ``confirm: True`` and no request at all until
    ``confirmed`` -- which the pane sends only from a button naming that host.
    Otherwise a mistyped or pasted address would receive the token on a
    ``change`` event, before anybody pressed Link.

    ``workspace`` asks for one workspace's wikis (#107); the answer lists every
    workspace the account is in so the pane can offer the choice, and a server
    that answers for a different one than was asked is reported, not listed.
    """
    base_url = canonical_base(base_url)
    if not base_url:
        return _err("A Jamgraf Pro address is needed.")
    if not _sendable(base_url):
        return _err(f"{base_url} isn't an https address. A sign-in token is "
                    "sent with every request, so this has to be https.")
    if not confirmed and not known_base(base_url):
        return {"ok": False, "confirm": True, "base_url": base_url,
                "error": (f"{base_url} isn't a Jamgraf Pro this app has used "
                          "before. Listing its wikis sends your sign-in "
                          "token there.")}
    iss = issuer_for(base_url, discover=True)
    token = jamgrafproauth.access_token(iss)
    if not token:
        return {**_err(_signed_out(iss)), "signed_out": True, "issuer": iss}
    mine = jamgrafproworkspace.from_token(token)
    workspace = (workspace or "").strip()
    if workspace:
        workspace, wrong = jamgrafproworkspace.choose(workspace, mine)
        if wrong:
            return _err(wrong)
    lk = {"base_url": base_url, "remote": "", "workspace": workspace}
    try:
        with _client() as client:
            resp = client.get(f"{base_url}/api/wikis", headers=_auth(token, lk))
    except httpx.HTTPError as exc:
        return _err(_unreachable(base_url, exc))
    if resp.status_code == 404:
        return _err(f"{base_url} can't list its wikis for Jamgraf — it may be "
                    "an older Jamgraf Pro. Type the wiki's name instead; its "
                    "Wikis page shows it.")
    if resp.status_code == 403:
        return _err("Jamgraf Pro says this account isn't in any workspace "
                    f"there: {_reason(resp)}. Someone has to invite you first.")
    if resp.status_code != 200:
        return _refusal(resp, lk, "list") or _err("Unexpected answer.")

    body = _json(resp)
    tenant = str(body.get("tenant") or "")
    if workspace:
        wrong = jamgrafproworkspace.server_disagrees(workspace, tenant, base_url)
        if wrong:
            return _err(wrong.replace("so nothing was sent", "so its wikis "
                                      "aren't listed"))
    here = {}
    for w in wikis.list_wikis():
        other = _canonical(wikis.get_link(w["slug"]))
        # A link that records no workspace can only be said to be this one
        # when the account has no other.
        if (other and other["base_url"] == base_url
                and (other.get("workspace") == tenant
                     or (not other.get("workspace") and len(mine) <= 1))):
            here.setdefault(other["remote"], w["slug"])
    listed = []
    for w in body.get("wikis") or []:
        if not isinstance(w, dict):
            continue
        remote = str(w.get("slug") or "")
        # A name that couldn't be linked can't be offered: picking it would only
        # earn the refusal `link` gives a typed one.
        if not remote or _bad_remote(remote):
            continue
        listed.append({"slug": remote, "name": str(w.get("name") or remote),
                       "linked_to": here.get(remote, "")})
    return {"ok": True, "error": "", "base_url": base_url, "tenant": tenant,
            "workspaces": mine, "wikis": listed}


def _ensure_remote(base_url: str, remote: str, name: str = "",
                   workspace: str = "", iss: str | None = None) -> dict:
    iss = iss or issuer_for(base_url)
    token = jamgrafproauth.access_token(iss)
    if not token:
        return _err(_signed_out(iss))
    lk = {"base_url": base_url, "remote": remote, "workspace": workspace}
    wrong = _confirm_workspace(lk, token)
    if wrong:
        return _err(wrong)
    try:
        with _client() as client:
            resp = client.put(_wiki_url(lk), headers=_auth(token, lk),
                              json={"name": name} if name else None)
    except httpx.HTTPError as exc:
        return _err(_unreachable(base_url, exc))

    code = resp.status_code
    if code in (200, 201):
        # The server uses the slug verbatim and says so; record what it says it
        # made rather than what we asked for, and refuse one we couldn't use.
        got = str(_json(resp).get("wiki") or remote)
        if _bad_remote(got):
            return _err(f"Jamgraf Pro answered with a wiki name Jamgraf can't "
                        f"use (“{got}”), so nothing was linked.")
        created = code == 201
        return {"ok": True, "error": "", "created": created, "remote": got,
                "note": (f"Created “{got}” on Jamgraf Pro." if created else
                         f"“{got}” was already on Jamgraf Pro, so nothing new "
                         "was created there.")}
    said = _reason(resp).strip().lower()
    if code in (404, 405) and said in ("not found", "not_found",
                                       "method not allowed"):
        return _err(f"{base_url} is too old to create a wiki from Jamgraf. "
                    f"Make it on its Wikis page ({base_url}/wikis), then link "
                    "to it.")
    if code == 403:
        return _err("Only an owner or admin of your workspace on Jamgraf Pro "
                    "can create a wiki there, and this account isn't one. Ask "
                    "one of them to create it, then link to it.")
    if code == 400:
        return _err(f"Jamgraf Pro wouldn't create “{remote}”: {_reason(resp)}")
    return _refusal(resp, lk, "create") or _err("Unexpected answer.")


def _canonical(lk: dict | None) -> dict | None:
    """A stored link with any retired host replaced -- applied on every read,
    so a link recorded against ``kahala.<apex>`` keeps working without a
    rewrite of the registry and without ever following the redirect."""
    if not lk:
        return lk
    return {**lk, "base_url": canonical_base(lk.get("base_url", ""))}


# --- the operations ----------------------------------------------------------


def push(slug: str, full: bool = False) -> dict:
    """Send the local wiki up, merging into the linked remote wiki.

    See :func:`_push`. A push that succeeds is stamped on the link, so the pane
    can say when this wiki last went up rather than only that it could.
    """
    used = wikis.get_link(slug)        # read before: the stamp is for *this* link
    return _tracked(slug, "push", lambda: _push(slug, full), used)


def pull(slug: str, full: bool = False) -> dict:
    """Bring the linked remote wiki down, merging into the local one.

    See :func:`_pull`. Stamped on the link on success: "linked" alone used to be
    the whole status, and a wiki nothing had ever arrived in read as synced
    (issue #101).
    """
    used = wikis.get_link(slug)        # read before: the stamp is for *this* link
    return _tracked(slug, "pull", lambda: _pull(slug, full), used)


def _tracked(slug: str, action: str, run, used: dict | None) -> dict:
    """Run a transfer between `wikis.begin_sync` and its outcome.

    The mark goes down before any data moves and comes off when the result
    is known, so a process stopped in between leaves "didn't report back"
    on the link rather than nothing -- which the pane would read as never.
    """
    where = ((used["base_url"], used["remote"], used.get("workspace", ""))
             if used else None)
    if where:
        try:
            wikis.begin_sync(slug, action, *where)
        except Exception:                 # pragma: no cover - disk trouble
            pass                          # the transfer matters more than the mark
    out = None
    try:
        out = run()
    finally:
        if where and not (out or {}).get("ok"):
            try:
                wikis.end_sync(slug, action, *where)
            except Exception:             # pragma: no cover - disk trouble
                pass
    return _recorded(slug, action, out, used)


def _recorded(slug: str, action: str, out: dict,
              used: dict | None = None) -> dict:
    """Stamp a successful transfer on the link; report, never fail, if we can't.

    The transfer has already happened by now. A registry write that fails must
    not turn it into an error, or the person retries a push that worked. Nor may
    it pass silently: a stamp that didn't land leaves the pane showing an older
    sync as the latest, so the result says so. ``used`` is the link the transfer
    read before it started; the stamp goes on that link or nowhere.
    """
    if not out.get("ok"):
        return out
    try:
        done = wikis.record_sync(slug, action, *(
            (used["base_url"], used["remote"], used.get("workspace", ""))
            if used else ()))
        why = "" if done else ("this wiki's link changed while it ran, or the "
                               "wiki list couldn't be read")
    except Exception as exc:              # pragma: no cover - disk trouble
        why = str(exc)
    if why:
        out["note"] = (f"{out.get('note', '')} (The time of this {action} "
                       f"wasn't recorded: {why}.)").strip()
    return out


def _push(slug: str, full: bool = False) -> dict:
    """Send the local wiki up, merging into the linked remote wiki.

    Incremental by default: ask Jamgraf Pro what it holds, send only the bytes it
    lacks. Falls back to the whole bundle when the far end is too old to carry
    definitions incrementally (see :func:`_speaks_v3`) or when ``full`` is set.

    Nothing on Jamgraf Pro is deleted: its importer merges by slug. A push needs
    OWNER/ADMIN on that wiki there, which is Jamgraf Pro's gate, not ours -- a 403
    comes back as exactly that.
    """
    ready = _ready(slug)
    if not ready["ok"]:
        return ready
    lk, token = ready["link"], ready["token"]

    full_reason = ""
    if not full:
        out = _push_incremental(slug, lk, token)
        if "fallback" not in out:
            return out
        full_reason = out["fallback"]

    with tempfile.TemporaryDirectory() as tmp:
        bundle = Path(tmp) / f"{slug}.zip"
        try:
            with _bind(slug), bundle.open("wb") as fh:
                store.export_wiki_bundle(dest=fh)
        except Exception as exc:
            return _err(f"The wiki could not be packed up: {exc}")

        url = _wiki_url(lk, "/snapshot")
        try:
            with bundle.open("rb") as fh, _client() as client:
                resp = client.post(
                    url, headers=_auth(token, lk),
                    files={"file": (f"{slug}.zip", fh, "application/zip")})
        except httpx.ReadTimeout:
            return _err(_unconfirmed(lk["base_url"], "no answer in time"))
        except httpx.HTTPError as exc:
            return _err(_unreachable(lk["base_url"], exc))

    bad = _refusal(resp, lk, "push", uploaded=True)
    if bad:
        return bad
    summary = _json(resp)
    return {"ok": True, "error": "", "action": "push", "mode": "full",
            "detail": _counts(summary),
            "note": ("Jamgraf Pro merged this in. Nothing there was deleted."
                     + (f" {full_reason}" if full_reason else ""))}


def _pull(slug: str, full: bool = False) -> dict:
    """Bring the linked remote wiki down, merging into the local one.

    Incremental by default, falling back to the whole bundle when the far end
    predates spec v3 or when a page ends up pointing at an image that did not
    survive the trip. ``full`` forces the bundle.
    """
    ready = _ready(slug)
    if not ready["ok"]:
        return ready
    lk, token = ready["link"], ready["token"]

    reason = ""
    if not full:
        out = _pull_incremental(slug, lk, token)
        if "fallback" not in out:
            return out
        reason = out["fallback"]

    out = _download_into(slug, lk, token, action="pull")
    if out["ok"] and reason:
        out["note"] = f"{out['note']} {reason}"
    return out


def clone(base_url: str, remote: str, name: str = "",
          workspace: str = "") -> dict:
    """Create a **new** local wiki from a remote one, and link it.

    Refuses to write into an existing wiki: ``wikis.create_wiki`` always mints a
    fresh slug, so a clone can never silently land on top of something you have.
    """
    base_url = canonical_base(base_url)
    remote = (remote or "").strip()
    if not base_url or not remote:
        return _err("A Jamgraf Pro address and the name of the wiki there are both "
                    "needed.")
    if not _sendable(base_url):
        return _err(f"{base_url} isn't an https address. A sign-in token is "
                    "sent with every request, so this has to be https.")
    wrong = _bad_remote(remote)
    if wrong:
        return _err(wrong)
    resolved = _resolve_issuer(base_url, discover=True)
    iss = resolved[0]
    token = jamgrafproauth.access_token(iss)
    if not token:
        return _err(_signed_out(iss))
    workspace, wrong = jamgrafproworkspace.choose(
        workspace, jamgrafproworkspace.from_token(token))
    if wrong:
        return _err(wrong)

    lk = {"base_url": base_url, "remote": remote, "workspace": workspace}
    wrong = _confirm_workspace(lk, token)
    if wrong:
        return _err(wrong)
    local = wikis.create_wiki(name.strip() or remote)
    out = _download_into(local, lk, token, action="clone")
    if not out["ok"]:
        # A clone that fetched nothing leaves an empty wiki behind, which reads
        # as "it worked and the wiki is empty". Take it back out instead.
        wikis.delete_wiki(local)
        return out
    wikis.set_link(local, base_url, remote, workspace,
                   issuer=_recordable(resolved))
    out["wiki"] = local
    # A clone IS a first pull, so say so: otherwise a freshly cloned wiki would
    # read "never pulled" beside the pages that pull just brought.
    return _recorded(local, "pull", out)


# --- the incremental path (issue #58) -----------------------------------------
#
# The bundle ships every page in full: re-syncing a 215-page wiki that differs
# by a paragraph pushes ~57MB. The changelog ships only the missing bytes,
# usually a few kilobytes.
#
# Each of these returns either a finished result, or ``_fallback(reason)``
# meaning "use the bundle instead, and tell them why". A real failure comes back
# as an ordinary ``ok: False`` result and does NOT fall back, because retrying a
# genuine error the expensive way just fails again slower.

_OLD_PEER = ("That Jamgraf Pro server is on an older interchange version, so "
             "the whole wiki was transferred instead of just the changes.")

_BROKEN_IMAGES = ("Some pages came back pointing at images that didn't survive "
                  "the incremental transfer, so the whole wiki was fetched to "
                  "repair them.")


def _speaks_v3(body: bytes) -> bool:
    """Whether the peer's envelope carries the spec-v3 sections at all.

    Not a version check -- a version number would only tell us what the peer
    *claims*. Both v3 envelope kinds always emit ``elements``/``templates``/
    ``images``, empty or not, so the key's **absence** identifies a peer that
    predates them. That distinction matters: a v3 peer with nothing new to send
    and an old peer that cannot send definitions at all produce identical
    content, and only one of them is safe to sync incrementally.
    """
    try:
        envelope = json.loads(body)
    except (TypeError, ValueError):
        return False
    return isinstance(envelope, dict) and "elements" in envelope


def _push_incremental(slug: str, lk: dict, token: str) -> dict:
    base = _wiki_url(lk)
    try:
        with _client() as client:
            their = client.get(f"{base}/wiki-state-vector",
                               headers=_auth(token, lk))
    except httpx.HTTPError as exc:
        return _err(_unreachable(lk["base_url"], exc))
    if their.status_code == 404:
        # Only an ABSENT ROUTE means an older Jamgraf Pro. A 404 that says "No such
        # wiki" means the wiki isn't there, and falling back would push ~57MB
        # before failing for the reason we already had in our hands.
        if _reason(their).strip().lower() in ("not found", "not_found"):
            return _fallback(_OLD_PEER)
        bad = _refusal(their, lk, "push")
        return bad if bad else _fallback(_OLD_PEER)
    bad = _refusal(their, lk, "push")
    if bad:
        return bad
    if not _speaks_v3(their.content):
        return _fallback(_OLD_PEER)

    try:
        peer = wi.WikiStateVector.deserialize(their.content)
        with _bind(slug):
            log = store.wiki_changelog_for(peer)
        payload = log.serialize()
    except wi.InterchangeError as exc:
        return _err(f"Jamgraf Pro's state vector was refused rather than merged: {exc}")
    except Exception as exc:
        return _err(f"The changes could not be gathered up: {exc}")

    try:
        with _client() as client:
            resp = client.post(
                f"{base}/wiki-updates",
                headers={**_auth(token, lk), "Content-Type": "application/json"},
                content=payload)
    except httpx.ReadTimeout:
        return _err(_unconfirmed(lk["base_url"], "no answer in time"))
    except httpx.HTTPError as exc:
        return _err(_unreachable(lk["base_url"], exc))
    if resp.status_code == 409:
        return _fallback(_OLD_PEER)      # version gate refused it: use the bundle
    bad = _refusal(resp, lk, "push", uploaded=True)
    if bad:
        return bad
    return {"ok": True, "error": "", "action": "push", "mode": "incremental",
            "detail": _counts(_json(resp)),
            "note": "Only the changes were sent. Nothing on Jamgraf Pro was deleted."}


def _pull_incremental(slug: str, lk: dict, token: str) -> dict:
    base = _wiki_url(lk)
    try:
        with _bind(slug):
            ours = store.wiki_state_vector().serialize()
    except Exception as exc:
        return _err(f"This wiki's state could not be summarised: {exc}")

    try:
        with _client() as client:
            resp = client.post(
                f"{base}/wiki-changelog",
                headers={**_auth(token, lk), "Content-Type": "application/json"},
                content=ours)
    except httpx.HTTPError as exc:
        return _err(_unreachable(lk["base_url"], exc))
    if resp.status_code in (404, 409):
        return _fallback(_OLD_PEER)      # older route, or the version gate
    bad = _refusal(resp, lk, "pull")
    if bad:
        return bad
    if not _speaks_v3(resp.content):
        return _fallback(_OLD_PEER)

    try:
        log = wi.WikiChangelog.deserialize(resp.content)
        with _bind(slug):
            summary = store.apply_wiki_changelog(log)
    except wi.InterchangeError as exc:
        return _err(f"Jamgraf Pro's changes were refused rather than merged: {exc}")
    except Exception as exc:
        return _err(f"Jamgraf Pro's changes could not be merged: {exc}")

    # An update is a Yjs payload naming the sender's image ids. `store` remaps
    # them after the merge, but if anything did not line up the page renders a
    # broken image and says nothing -- so check, and repair with a full bundle
    # rather than leave it.
    with _bind(slug):
        broken = store.unresolved_image_refs(
            [e.slug for e in log.pages if e.changelog is not None])
    if broken:
        return _fallback(_BROKEN_IMAGES)

    return {"ok": True, "error": "", "action": "pull", "mode": "incremental",
            "wiki": slug, "detail": _counts(summary),
            "note": "Only the changes were fetched. Nothing local was deleted."}


# --- internals ---------------------------------------------------------------


def _download_into(slug: str, lk: dict, token: str, action: str) -> dict:
    url = _wiki_url(lk, "/snapshot")
    with tempfile.TemporaryDirectory() as tmp:
        bundle = Path(tmp) / "remote.zip"
        try:
            with _client() as client:
                with client.stream("GET", url, headers=_auth(token, lk)) as resp:
                    bad = _refusal(resp, lk, action, streaming=True)
                    if bad:
                        return bad
                    with bundle.open("wb") as fh:
                        for chunk in resp.iter_bytes():
                            fh.write(chunk)
        except httpx.HTTPError as exc:
            return _err(_unreachable(lk["base_url"], exc))

        # The format's own gates (version, content-only, a tampered image) raise
        # before the first write, and that is the failure a peer's bundle
        # realistically produces -- but a local write can fail too, and then part
        # of the wiki has changed. Saying "refused" in that case would be a
        # comforting sentence that isn't true, so `store` says when it started
        # writing and the two cases report themselves differently.
        started = False

        def writing():
            nonlocal started
            started = True

        try:
            with _bind(slug), bundle.open("rb") as fh:
                summary = store.import_wiki_bundle(fh, author="kahala",
                                                   on_writes_begin=writing)
        except Exception as exc:
            if started:
                return _err(
                    f"Jamgraf Pro's copy was only partly merged: {exc}. Nothing was "
                    "deleted, and every page that did arrive is an ordinary "
                    "versioned page -- running the same transfer again finishes "
                    "it.")
            return _err(f"Jamgraf Pro's copy was refused rather than merged: {exc}")

    return {"ok": True, "error": "", "action": action, "wiki": slug,
            "mode": "full", "detail": _counts(summary),
            "note": "Merged into this wiki. Nothing local was deleted."}


@contextlib.contextmanager
def _bind(slug: str):
    """Run the repository calls against ``slug``, whatever the caller was on."""
    token = db.current_wiki.set(slug)
    try:
        yield
    finally:
        db.current_wiki.reset(token)


def _wiki_url(lk: dict, path: str = "") -> str:
    """Jamgraf Pro's address for the linked wiki, with its name escaped as one segment.

    ``_bad_remote`` already refuses the characters that would matter, so this is
    the second of the two guards: a name that somehow reached the registry
    anyway (an older link recorded before that check existed) addresses the wiki
    it names or fails, rather than reaching a different route on that host with
    the bearer token attached.
    """
    base = lk["base_url"]
    return f"{base}/api/interchange/wikis/{quote(lk['remote'], safe='')}{path}"


def _client() -> httpx.Client:
    # follow_redirects=False is the load-bearing argument here, not a default
    # being restated: these requests carry a bearer token.
    return httpx.Client(timeout=_TIMEOUT, follow_redirects=False,
                        headers={"User-Agent": _UA})


def _auth(token: str, lk: dict | None = None) -> dict:
    """The bearer token, and the workspace the link is in (#107) if it names one."""
    return {"Authorization": f"Bearer {token}",
            **jamgrafproworkspace.header((lk or {}).get("workspace"))}


def _ready(slug: str) -> dict:
    """The link and a usable token, or a reported reason there isn't one."""
    if not wikis.exists(slug):
        return _err("There is no local wiki by that name.")
    lk = _canonical(wikis.get_link(slug))
    if not lk:
        return _err("This wiki isn't linked to a Jamgraf Pro wiki yet.")
    # This link's own sign-in (#95): a token minted by another server's realm
    # is never sent here, and this one is never sent anywhere else.
    iss = issuer_for(lk["base_url"], lk)
    token = jamgrafproauth.access_token(iss)
    if not token:
        return _err(_signed_out(iss))
    wrong = _confirm_workspace(lk, token)
    if wrong:
        return _err(wrong)
    return {"ok": True, "error": "", "link": lk, "token": token}


def _confirm_workspace(lk: dict, token: str) -> str:
    """Make sure a request for ``lk`` lands in its workspace; "" when it will.

    The server falls back to the account's first workspace when it won't honour
    the one named, so a mismatch is invisible from the transfer itself -- it
    succeeds, into the wrong wiki. Ask first: ``GET /api/wikis`` echoes the
    workspace the server resolved. Skipped only when the token shows a single
    workspace, which is all the server could resolve to; see `jamgrafproworkspace`.
    """
    wanted = lk.get("workspace", "")
    ask, wrong = jamgrafproworkspace.before_transfer(
        wanted, jamgrafproworkspace.from_token(token))
    if wrong or not ask:
        return wrong
    base_url = lk["base_url"]
    try:
        with _client() as client:
            resp = client.get(f"{base_url}/api/wikis", headers=_auth(token, lk))
    except httpx.HTTPError as exc:
        return _unreachable(base_url, exc)
    if resp.status_code == 404:
        return (f"{base_url} can't say which workspace a request lands in -- it "
                "may be an older Jamgraf Pro -- so it can't be confirmed that "
                f"this goes to “{wanted}”. Nothing was sent.")
    if resp.status_code != 200:
        bad = _refusal(resp, lk, "workspace check")
        return bad["error"] if bad else "Unexpected answer."
    return jamgrafproworkspace.server_disagrees(
        wanted, str(_json(resp).get("tenant") or ""), base_url)


def _signed_out(iss: str | None = None) -> str:
    can, why = jamgrafproauth.can_sign_in(iss)
    if not can:
        return why
    if iss and iss.rstrip("/") != jamgrafproauth.issuer():
        # Name it: "you aren't signed in" reads as wrong to someone who is --
        # to a different server than the one this address uses.
        return (f"You aren't signed in to {iss}, the sign-in server this "
                "Jamgraf Pro uses, or that sign-in has expired.")
    return "You aren't signed in to Jamgraf Pro, or the sign-in has expired."


def _refusal(resp, lk: dict, action: str, streaming: bool = False,
             uploaded: bool = False) -> dict | None:
    """Turn a non-200 into a sentence that says what to do. None when it's fine.

    ``uploaded`` marks the request that carried the content itself, where a
    gateway error can't be read as "nothing happened" (see `_unconfirmed`).
    """
    code = resp.status_code
    if code == 200:
        return None
    if streaming:
        resp.read()          # a streamed error body still has to be drained

    if 300 <= code < 400:
        where = resp.headers.get("location", "somewhere else")
        return _err(f"{lk['base_url']} redirected to {where}. Jamgraf does not "
                    "follow redirects here, because that would hand your "
                    "sign-in token to whatever host the redirect names. Check "
                    "the address.")
    if code == 401:
        return _err("Jamgraf Pro didn't accept the sign-in. It may have expired — "
                    "sign in again and retry.")
    if code == 403:
        return _err(f"You're signed in, but this account isn't an owner or "
                    f"admin of “{lk['remote']}” on Jamgraf Pro, and only they may "
                    "push a whole wiki.")
    if code == 404:
        # Two different 404s wear the same clothes, and telling them apart is
        # the difference between "fix your link" and "that server is too old".
        # FastAPI answers an unmatched route with {"detail": "Not Found"};
        # Jamgraf Pro's own handler says "No such wiki". Guessing between them sent
        # two separate investigations down the wrong road, so: report what the
        # server said, first, and interpret second.
        said = _reason(resp)
        if said.strip().lower() in ("not found", "not_found"):
            return _err(
                f"{lk['base_url']} has no {action} route at "
                f"{_wiki_url(lk, '')} — that is the web framework's own "
                "\"Not Found\", not Jamgraf Pro saying the wiki is missing. This "
                "server is too old for the interchange API, or it isn't "
                "Jamgraf Pro. Nothing is wrong with the link or the wiki name.")
        hint = ""
        slugged = wikis.slugify(lk["remote"])
        if slugged != lk["remote"]:
            # Almost certainly this: the link holds a display name and the wire
            # wants a slug. Say it first, and say what to do about it.
            hint = (f" This link uses “{lk['remote']}”, which looks like a "
                    f"display name — Jamgraf Pro addresses wikis by slug, so it is "
                    f"probably “{slugged}”. Forget this link and make it again "
                    "with the slug from Jamgraf Pro's Wikis page.")
        return _err(f"Jamgraf Pro said “{said}” for “{lk['remote']}” on "
                    f"{lk['base_url']}.{hint} A push doesn't create the wiki: "
                    "if it isn't there yet, “Create it there” above makes it "
                    "(an older Jamgraf Pro needs it made on its Wikis page). "
                    "Jamgraf Pro also answers this way for a wiki in another "
                    "tenant (workspace), so check which account you signed "
                    "in as.")
    if code == 409:
        return _err("Jamgraf Pro refused the transfer as incompatible rather than "
                    f"merging it: {_reason(resp)}. Nothing changed on either "
                    "side. This means the two ends are on different "
                    "wiki-interchange versions.")
    if code in _GATEWAY_GAVE_UP:
        # The load balancer's answer, not the server's: it stopped waiting or
        # had nowhere healthy to send the request. The body is its HTML page.
        if uploaded:
            return _err(_unconfirmed(lk["base_url"], f"its gateway answered {code}"))
        return _err(f"{lk['base_url']} answered {code} to the {action}: the "
                    "server didn't respond in time or is restarting. Nothing "
                    "changed here, and trying again is safe.")
    return _err(f"Jamgraf Pro answered {code} to the {action}: {_reason(resp)}")


def _reason(resp) -> str:
    try:
        body = resp.json()
    except Exception:
        return (resp.text or "")[:200] or "no reason given"
    if isinstance(body, dict):
        return str(body.get("detail") or body.get("error") or body)[:200]
    return str(body)[:200]


def _json(resp) -> dict:
    try:
        body = resp.json()
    except Exception:
        return {}
    return body if isinstance(body, dict) else {}


def _counts(summary: dict) -> str:
    """A short "what landed" line from either side's import summary."""
    if not isinstance(summary, dict):
        return ""
    bits = []
    for key in ("pages", "images", "elements", "templates"):
        n = summary.get(key)
        if isinstance(n, int) and n:
            bits.append(f"{n} {key if n != 1 else key[:-1]}")
    skipped = summary.get("skipped")
    if isinstance(skipped, list) and skipped:
        bits.append(f"{len(skipped)} skipped")
    return ", ".join(bits)


# 502 Bad Gateway, 503 Service Unavailable, 504 Gateway Timeout: what a load
# balancer says when it gives up on the server. Google's answers 502 when its
# backend timeout runs out, which is how a long push used to read.
_GATEWAY_GAVE_UP = (502, 503, 504)


def _unconfirmed(base_url: str, why: str) -> str:
    """A push whose content was sent but whose result never came back.

    Jamgraf Pro imports a push inside the request and keeps going when the
    gateway stops waiting, so "refused" would be a false promise that nothing
    changed there. What is true: it may have landed, sending it again is safe
    because a push only merges, and this machine is untouched.
    """
    return (f"{base_url} didn't confirm the push ({why}). It may still have "
            "landed — Jamgraf Pro finishes an import even when the reply is "
            "lost. Pushing again is safe: a push only merges, so nothing is "
            "duplicated or deleted. Nothing changed here.")


def _unreachable(base_url: str, exc: Exception) -> str:
    return (f"Couldn't reach {base_url}: {exc.__class__.__name__}. Nothing was "
            "changed here.")


def _err(message: str) -> dict:
    return {"ok": False, "error": message}


def _fallback(reason: str) -> dict:
    """Not a failure: "the incremental path can't do this, use the bundle"."""
    return {"ok": False, "error": "", "fallback": reason}
