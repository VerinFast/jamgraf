"""Which Jamgraf Pro workspace a link lands in (issue #107).

A Jamgraf Pro account can belong to more than one workspace (a good-place
tenant), and the same wiki name can exist in each. The server picks the
workspace for a request from ``X-Jamgraf-Workspace`` -- but only when the
caller's own ``groups`` claim carries that slug, and otherwise it falls back,
silently, to the first workspace in the claim. So a push that names no
workspace, or one the account has since left, lands in *some* workspace's wiki
of that name, and nothing on either side says which. That is the bug.

Three rules follow, and this module holds the parts that are not network code:

* **A link records its workspace**, and every request made for that link sends
  it. Linking with an account in more than one workspace and no choice made is
  refused rather than guessed.
* **A transfer confirms before it sends.** The slug must still be in the
  account's groups, and when the account has more than one workspace the
  server's own answer to ``GET /api/wikis`` (which echoes the tenant it
  resolved) must name it -- that is what catches a server too old to read the
  header. Anything short of that is refused with nothing sent.
* **The token is read, not trusted.** The workspace list comes from the access
  token's ``groups`` claim, decoded without verifying the signature: it only
  decides what to *ask* for and what to offer in a picker. The server verifies
  the token and enforces membership on every request; nothing here widens
  access, and a token that cannot be read simply leaves the server to decide,
  as before.
"""
from __future__ import annotations

import base64
import json
import re

# The server's own group shape (jamgraf_pro.services.wiki_store._TENANT_GROUP):
# /tenants/<slug> optionally followed by a subgroup (/all, /admin, /agents).
_TENANT_GROUP = re.compile(r"^/tenants/([^/]+)(?:/.*)?$")

# A workspace is sent as a header value and shown on a page. Tenant slugs are
# plain; anything else is refused where it is entered rather than escaped.
_SLUG = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")

HEADER = "X-Jamgraf-Workspace"


def from_token(token: str | None) -> list[str]:
    """Every workspace slug the access token's ``groups`` claim carries.

    Claim order, first-seen, each once -- the order the server uses to pick its
    default. ``[]`` for anything that isn't a readable JWT with a list of
    groups: "unknown", which callers treat as "let the server decide".
    """
    if not token or token.count(".") != 2:
        return []
    part = token.split(".")[1]
    try:
        claims = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
    except (ValueError, TypeError):
        return []
    groups = claims.get("groups") if isinstance(claims, dict) else None
    if not isinstance(groups, list):
        return []
    seen: dict[str, None] = {}
    for g in groups:
        m = _TENANT_GROUP.match(g) if isinstance(g, str) else None
        if m and valid(m.group(1)):
            seen.setdefault(m.group(1), None)
    return list(seen)


def valid(workspace: str) -> bool:
    return bool(_SLUG.fullmatch(workspace or ""))


def header(workspace: str | None) -> dict:
    return {HEADER: workspace} if workspace else {}


def choose(wanted: str, mine: list[str]) -> tuple[str, str]:
    """Settle which workspace a new link records: ``(workspace, error)``.

    ``mine`` is what the token says the account is in (``[]`` = unknown or
    signed out). A choice outside it is refused; no choice is fine when there
    is nothing to choose between, and refused when there is.
    """
    wanted = (wanted or "").strip()
    if wanted and not valid(wanted):
        return "", f"“{wanted}” isn't a workspace name Jamgraf can use."
    if wanted:
        if mine and wanted not in mine:
            return "", (f"This account isn't in a workspace called “{wanted}” "
                        f"on Jamgraf Pro. It is in: {_names(mine)}.")
        return wanted, ""
    if len(mine) > 1:
        return "", ("This account is in more than one Jamgraf Pro workspace "
                    f"({_names(mine)}), so choose which one this wiki is in.")
    return (mine[0] if mine else ""), ""


def before_transfer(wanted: str, mine: list[str]) -> tuple[bool, str]:
    """``(needs_server_check, error)`` for a transfer about to start.

    The local half of "confirm before sending". With the token unreadable there
    is nothing to compare locally: a link that names a workspace is then
    confirmed with the server (its fallback would be invisible otherwise), and
    one that names none is left to the server, as it always was.
    """
    if not mine:
        return bool(wanted), ""
    if not wanted:
        if len(mine) > 1:
            return False, (
                "This link doesn't say which Jamgraf Pro workspace it is in, "
                f"and this account is in more than one ({_names(mine)}). "
                "Nothing was sent. Link it again and choose the workspace.")
        return False, ""
    if wanted not in mine:
        return False, (
            f"This wiki is linked in the workspace “{wanted}”, and this "
            f"account isn't in it any more (it is in: {_names(mine)}). "
            "Nothing was sent, so nothing landed in another workspace.")
    # One workspace: the server can only resolve to it. More: ask it.
    return len(mine) > 1, ""


def server_disagrees(wanted: str, resolved: str, base_url: str) -> str:
    """The error for a server that put the request somewhere else, or ""."""
    if resolved == wanted:
        return ""
    return (f"{base_url} put this request in the workspace "
            f"“{resolved or 'unknown'}”, not “{wanted}”, so nothing was sent. "
            "It may be a Jamgraf Pro too old to choose a workspace.")


def _names(slugs: list[str]) -> str:
    return ", ".join(f"“{s}”" for s in slugs)
