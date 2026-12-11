"""Signing in to Jamgraf Pro — OpenID Connect, authorization code + PKCE.

Jamgraf Pro authenticates against Keycloak natively (good-place decision D5), so
Jamgraf is an OIDC **public client**: ``good-place-waikiki``, standard flow with
PKCE S256 and no client secret. A desktop binary cannot keep a secret -- anyone
holding the .app holds it -- which is why the client is public and PKCE, not the
secret, is what binds the code to the app that asked for it.

The dance, and where each piece lives
-------------------------------------
1. :func:`begin` mints a verifier + state, remembers them **in memory only**,
   and returns Keycloak's authorize URL for the browser to open.
2. Keycloak redirects back to ``/kahala/callback`` on this app's own loopback
   port. That is deliberate: Jamgraf already runs an HTTP server on 127.0.0.1,
   so there is no second listener to start, no port race, and no window where an
   unrelated socket is open. RFC 8252 §7.3 prefers loopback for native apps for
   the same reason we can't use a custom scheme -- any other app on the machine
   can claim ``jamgraf://`` and intercept the code.
3. :func:`complete` exchanges the code (plus the verifier) for tokens.
4. The **refresh token** goes to the Keychain via :mod:`secretstore`; the access
   token is held in memory with its expiry and never written down at all.

Refusals that are on purpose
----------------------------
* **No secure store, no sign-in.** If :func:`secretstore.available` is False we
  refuse rather than keeping the refresh token in ``app_config.json``. A
  credential in a plaintext file is the thing we are avoiding; doing it quietly
  as a fallback would be worse than not shipping the feature.
* **https only**, except loopback for developing against a local Jamgraf Pro. The
  token is a bearer credential: over http, anything on the path can lift it.
* **Redirects are never followed.** ``httpx`` follows them by default, and a
  followed redirect re-sends the ``Authorization`` header to whatever host the
  response names -- which is how a bearer token leaks to a third party. Every
  request here and in :mod:`kahala` sets ``follow_redirects=False`` and treats a
  3xx as a failure.
* **A state that we did not mint is refused**, and each state is single-use, so
  a replayed or forged callback cannot complete a sign-in.
"""
from __future__ import annotations

import base64
import hashlib
import secrets
import threading
import time
from urllib.parse import urlencode, urlparse

import httpx

from . import appconfig, config, secretstore

# The hosted Jamgraf Pro's canonical realm: what its `JAMGRAF_PRO_OIDC_ISSUER`
# is set to, and so the `iss` it verifies every token against (#114).
DEFAULT_ISSUER = "https://delegate.verinfast.com/kc/realms/good-place"

# Earlier defaults. `app.kwirker.com/kc` is an alias of the same Keycloak, and
# every install that relied on the default signed in through it, so its refresh
# token sits in the Keychain under `kahala:<that issuer>`. Read as a fallback and
# moved, never written -- the same shape rule 13 gives the Waikiki names, for the
# same reason: a default that changes underneath a stored credential must not
# read as "you were signed out".
RETIRED_DEFAULT_ISSUERS = ("https://app.kwirker.com/kc/realms/good-place",)
DEFAULT_CLIENT_ID = "good-place-waikiki"

_TIMEOUT = 20.0
_FLOW_TTL = 600          # a sign-in the user never finishes expires quietly
_SKEW = 30               # refresh this many seconds before the token expires

# RFC 6749 §5.2: the token endpoint says `invalid_grant` when the credential it
# was handed is expired, revoked, or was issued to another client. It is the one
# refusal that tells us the stored refresh token is *gone* rather than that this
# attempt went wrong, so it is the only one that may delete a credential -- a
# malformed request earns `invalid_request` or `invalid_client`, which must not.
# Kept as a set because the decision is "is this code in the dead list", not
# "does it equal a string", and a second provider may yet justify a second code.
_DEAD_GRANT = frozenset({"invalid_grant"})


class GrantRejected(ValueError):
    """The sign-in server refused the credential, not the request.

    Separate from every other token-endpoint failure because the handling is
    opposite: a 5xx, a timeout or an unreachable host say nothing about the
    refresh token and want it kept for the next attempt, while this says it will
    never work again and keeping it strands the account (see `access_token`).
    """


# Pending sign-ins, keyed by state. In memory only: an interrupted flow should
# not survive a restart, and a verifier on disk is a credential on disk.
_pending: dict[str, dict] = {}

# Access tokens, keyed by issuer: {"token": str, "expires": float}. Also memory
# only -- the refresh token in the Keychain is what survives, by design.
_access: dict[str, dict] = {}


def issuer() -> str:
    """The install-wide sign-in server: what a link uses when nothing more
    specific is known about its Jamgraf Pro (see `jamgrafpro.issuer_for`)."""
    return (appconfig.get("kahala_issuer") or DEFAULT_ISSUER).rstrip("/")


def _iss(iss: str | None) -> str:
    """The realm a call is about. Every public function here takes one (#95):
    a link carries its own Jamgraf Pro, so it has to be able to carry that
    server's sign-in too. None means the install-wide default."""
    return (iss or issuer()).rstrip("/")


# What each Jamgraf Pro said its sign-in server is, by base URL: {base:
# (issuer, when)}. Memory only. A definite "nothing" is remembered briefly and a
# definite answer for an hour, so a server that starts advertising -- or moves
# to another realm -- is noticed without a restart. A request that never got an
# answer (unreachable, timed out) is not remembered at all: it says nothing.
_advertised: dict[str, tuple[str, float]] = {}
_ADVERTISED_MISS_TTL = 300
_ADVERTISED_HIT_TTL = 3600


def related_hosts(host: str, to: str) -> bool:
    """Whether ``host`` belongs with ``to``: the same host, or a sibling under
    its parent domain (``delegate.verinfast.com`` beside ``jamgraf.verinfast.com``).

    The trust rule for a sign-in server nobody configured: a Jamgraf Pro may
    name one for itself, but only one in its own neighbourhood -- never an IP
    address, never loopback, never somewhere else entirely. Anything else needs
    ``kahala_issuers``, i.e. the person saying so.
    """
    import ipaddress
    host, to = (host or "").lower().rstrip("."), (to or "").lower().rstrip(".")
    if host and host == to:
        return True           # nowhere new: the very host already trusted
    if not host or not to or host == "localhost" or host.endswith(".localhost"):
        return False
    try:
        ipaddress.ip_address(host.strip("[]"))
        return False
    except ValueError:
        pass
    labels = to.split(".")
    parent = ".".join(labels[1:]) if len(labels) > 2 else to
    return host == parent or host.endswith("." + parent)


def advertised_issuer(base_url: str, cached_only: bool = False) -> str:
    """The sign-in server a Jamgraf Pro names for itself, or "" if it names none.

    RFC 9728 protected-resource metadata: ``/.well-known/oauth-protected-resource``
    carries ``authorization_servers``. Jamgraf Pro serves it unauthenticated
    (good-place #1243); a server that predates it answers a redirect to its login
    page, which is "" here, never followed -- this request carries no token, but
    the rule is the same everywhere in this module.

    Three checks before an answer is believed: the document must describe *this*
    deployment (RFC 9728 §3.3 -- its ``resource`` is on the address asked,
    path included), the issuer must be https, and it must sit beside the server
    that named it (`related_hosts`) -- a server you link may choose your sign-in
    page, not aim this app at an internal address.

    ``cached_only`` answers from what this process already learned and never
    touches the network -- for the pane, which must agree with the sign-in a
    moment ago without making a request on every render.
    """
    base = base_url.rstrip("/")
    held = _advertised.get(base)
    if cached_only:
        return held[0] if held else ""
    if held and time.time() - held[1] < (_ADVERTISED_HIT_TTL if held[0]
                                         else _ADVERTISED_MISS_TTL):
        return held[0]
    try:
        with httpx.Client(timeout=_TIMEOUT, follow_redirects=False) as client:
            resp = client.get(f"{base}/.well-known/oauth-protected-resource")
    except httpx.HTTPError:
        return held[0] if held else ""     # no answer is not "nothing"
    found = ""
    try:
        meta = resp.json() if resp.status_code == 200 else {}
    except ValueError:
        meta = {}
    if isinstance(meta, dict):
        resource = str(meta.get("resource") or "").rstrip("/")
        asked = urlparse(base)
        servers = meta.get("authorization_servers") or []
        issuer = str(servers[0]).rstrip("/") if isinstance(servers, list) and servers else ""
        if ((resource == base or resource.startswith(base + "/"))
                and secure_url(issuer) and urlparse(issuer).scheme == "https"
                and related_hosts(urlparse(issuer).hostname, asked.hostname)):
            found = issuer
    _advertised[base] = (found, time.time())
    return found


def client_id() -> str:
    return appconfig.get("kahala_client_id") or DEFAULT_CLIENT_ID


def redirect_uri() -> str:
    """Always loopback, never ``config.HOST``.

    ``HOST`` becomes ``0.0.0.0`` when LAN sharing is on, which is not an address
    a browser can come back to and not one we would want registered. The port is
    the app's real port so the URI matches what the browser will actually reach.
    """
    return f"http://127.0.0.1:{config.PORT}/kahala/callback"


def secure_url(url: str) -> bool:
    """https, or http on loopback (developing against a local Jamgraf Pro)."""
    try:
        parts = urlparse(url)
    except Exception:
        return False
    if parts.scheme == "https":
        return bool(parts.hostname)
    return (parts.scheme == "http"
            and parts.hostname in ("127.0.0.1", "localhost", "::1"))


def can_sign_in(iss: str | None = None) -> tuple[bool, str]:
    """Whether a sign-in is possible at all, and why not when it isn't."""
    iss = _iss(iss)
    if not secretstore.available():
        return False, secretstore.unavailable_reason()
    if not secure_url(iss):
        return False, (f"The sign-in server address ({iss}) isn't https, "
                       "so a token sent to it could be read in transit.")
    return True, ""


def signed_in(iss: str | None = None) -> bool:
    """Whether a refresh token is stored -- NOT whether it still works.

    Proving it works means spending it against the sign-in server, which is a
    network round trip this is called too often to make. `access_token` is what
    finds out, and it clears the credential when the server rejects it, so the
    two only disagree until the next push or pull.
    """
    return bool(_stored_refresh(_iss(iss)))


def sign_out(iss: str | None = None) -> bool:
    """Forget the refresh token and any cached access token.

    Under the retired default issuers too, while relying on the default: a token
    left there would be moved straight back by the next `_stored_refresh`, and a
    sign-out that undoes itself is the bug rule 13 names for the Keychain
    service rename.
    """
    iss = _iss(iss)
    # A refresh in flight finishes first, so the token it saves is the one
    # deleted here -- not one written back after we were done.
    with _refreshing(iss), _move_lock:
        _access.pop(iss, None)
        gone = secretstore.delete_secret(_account(iss))
        for acct in _retired_accounts(iss):
            gone = secretstore.delete_secret(acct) or gone
    return gone


# --- the flow ----------------------------------------------------------------


def begin(next_url: str = "/kahala", external: bool = False,
          iss: str | None = None) -> tuple[str, str]:
    """Start a sign-in. Returns (authorize_url, state), or raises ValueError.

    ``external`` records that this flow will finish in a browser that is *not*
    the app's own window (the desktop shell hands the URL to the system
    browser). The callback needs to know, because redirecting into the app UI
    would then land in a stray tab rather than in the window the person is
    actually looking at.
    """
    iss = _iss(iss)
    ok, why = can_sign_in(iss)
    if not ok:
        raise ValueError(why)

    verifier = base64.urlsafe_b64encode(secrets.token_bytes(64)).decode().rstrip("=")
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    state = secrets.token_urlsafe(24)

    _sweep()
    _pending[state] = {"verifier": verifier, "born": time.time(),
                       "next": next_url, "external": external,
                       # The flow remembers its realm: the callback carries only
                       # a code and a state, and the code is only good at the
                       # server that issued it.
                       "iss": iss}

    meta = _discover(iss)
    query = urlencode({
        "client_id": client_id(),
        "response_type": "code",
        "redirect_uri": redirect_uri(),
        "scope": "openid profile email",
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    })
    return f"{meta['authorization_endpoint']}?{query}", state


def is_external(state: str) -> bool:
    """Whether ``state`` belongs to a flow started outside the app's window.

    Read without consuming the flow — ``complete`` still pops it — so the
    callback can decide how to answer before and after the exchange, including
    when the provider came back with an error and there is nothing to exchange.
    An unknown state is treated as external: a callback we did not start is not
    something to redirect the app's own UI on the strength of.
    """
    flow = _pending.get(state)
    return True if flow is None else bool(flow.get("external"))


def complete(code: str, state: str) -> dict:
    """Finish a sign-in. Returns {"ok": bool, "error": str, "next": str}."""
    _sweep()
    flow = _pending.pop(state, None)      # single use: pop, never peek
    if not flow:
        return {"ok": False, "next": "/kahala",
                "error": "That sign-in link has expired or was already used. "
                         "Start again from this page."}
    if not code:
        return {"ok": False, "next": flow["next"],
                "error": "The sign-in server did not send an authorization code back."}

    iss = flow.get("iss") or issuer()
    try:
        meta = _discover(iss)
        data = _post_token({
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri(),
            "client_id": client_id(),
            "code_verifier": flow["verifier"],
        }, meta)
    except Exception as exc:
        return {"ok": False, "next": flow["next"],
                "error": f"Signing in failed: {_clean(exc)}"}

    refresh = data.get("refresh_token")
    if not refresh:
        return {"ok": False, "next": flow["next"],
                "error": "The sign-in server returned no refresh token, so there is nothing "
                         "to stay signed in with."}
    if not secretstore.set_secret(_account(iss), refresh):
        return {"ok": False, "next": flow["next"],
                "error": f"Signed in, but the token could not be saved to "
                         f"{secretstore.store_name()} — so it was discarded "
                         f"rather than written somewhere less safe. Nothing was "
                         f"stored."}
    _remember_access(data, iss)
    return {"ok": True, "error": "", "next": flow["next"]}


def access_token(iss: str | None = None) -> str | None:
    """A usable access token, refreshed if needed. None when not signed in.

    Never raises: every caller of this is about to make a network request that
    has its own error path, and "we could not get a token" is the same outcome
    as "not signed in" from the caller's point of view.

    **Signs out** when the server rejects the stored refresh token, so that the
    reported state is the true one. A failure that says nothing about the
    credential -- unreachable, 5xx, timeout -- leaves it alone.
    """
    iss = _iss(iss)
    held = _access.get(iss)
    if held and held["expires"] - _SKEW > time.time():
        return held["token"]
    with _refreshing(iss):
        return _refresh(iss)


def _refresh(iss: str) -> str | None:
    """`access_token`'s slow path, one at a time per realm.

    Keycloak rotates the refresh token on every use, so two refreshes of the
    same stored token race: the second is turned down, and treating that as a
    dead credential would sign out a person whose new token had just been
    saved. Serialised, the second caller finds the first one's access token.
    """
    held = _access.get(iss)
    if held and held["expires"] - _SKEW > time.time():
        return held["token"]
    refresh = _stored_refresh(iss)
    if not refresh:
        return None
    try:
        data = _post_token({
            "grant_type": "refresh_token",
            "refresh_token": refresh,
            "client_id": client_id(),
        }, _discover(iss))
    except GrantRejected:
        # The stored token is dead and every later refresh will fail the same
        # way. Leaving it in the Keychain is what makes `signed_in` keep
        # answering True while push and pull fail -- an account that reads as
        # signed in, with nothing on screen the person can act on, and no way
        # out except a sign-out they have no reason to press. Drop it, so the
        # pane offers the sign-in that actually fixes this.
        sign_out(iss)
        return None
    except Exception:
        # Everything else -- a 5xx, a timeout, Jamgraf Pro unreachable, a discovery
        # document we could not fetch -- says nothing about the credential. Keep
        # it: signing someone out because their train went into a tunnel loses a
        # sign-in they still have.
        return None

    # Keycloak rotates refresh tokens by default, and the one just spent is dead
    # the moment this call succeeds. So the new one has to land: if the Keychain
    # write fails there is nothing left to stay signed in with, and keeping the
    # spent token would leave an account that reads as signed in while every
    # later refresh fails with a token the server was told to stop honouring.
    # Drop it and report signed out -- which is what has actually happened, and
    # is something the person can act on by signing in again.
    if data.get("refresh_token"):
        if not secretstore.set_secret(_account(iss), data["refresh_token"]):
            sign_out(iss)
            return None
    return _remember_access(data, iss)


# --- internals ---------------------------------------------------------------


def _retired_accounts(iss: str) -> list[str]:
    """Where an earlier default kept the token -- only while on the default.

    An install that names its issuer in `app_config.json` chose it; nothing
    about a changed default applies to it, and borrowing another realm's token
    would be signing in as someone it never asked to be. The same goes for a
    link on another realm: the retired names are aliases of *the default*.
    """
    if appconfig.get("kahala_issuer") or iss != DEFAULT_ISSUER.rstrip("/"):
        return []
    return [f"kahala:{old}" for old in RETIRED_DEFAULT_ISSUERS
            if old.rstrip("/") != iss]


# Held across reading a retired entry and writing it under the new account, and
# across sign-out: without it a sign-out landing between the read and the write
# would be undone by the write, and the person would be signed in again.
_move_lock = threading.Lock()

# One per realm, held across a refresh and across sign-out (re-entrant: a
# rejected refresh signs out while holding it). Always taken before
# `_move_lock`, never after.
_refresh_locks: dict[str, threading.RLock] = {}
_refresh_locks_guard = threading.Lock()


def _refreshing(iss: str) -> threading.RLock:
    with _refresh_locks_guard:
        return _refresh_locks.setdefault(iss, threading.RLock())


def _stored_refresh(iss: str) -> str | None:
    """The refresh token for the current issuer, moving a retired one across.

    A move whose write fails keeps the old entry and still answers with it, so
    a full Keychain costs a retry next time rather than the sign-in. If the
    realm turns the moved token down, `access_token` drops it exactly as it
    would any other rejected token, and the pane offers a fresh sign-in.
    """
    held = secretstore.get_secret(_account(iss))
    if held or not _retired_accounts(iss):
        return held or None
    with _move_lock:
        held = secretstore.get_secret(_account(iss))
        if held:
            return held
        for acct in _retired_accounts(iss):
            old = secretstore.get_secret(acct)
            if not old:
                continue
            if secretstore.set_secret(_account(iss), old):
                secretstore.delete_secret(acct)
            return old
    return None


def _account(iss: str | None = None) -> str:
    """Keychain account for the current realm.

    Keyed by issuer, not by Jamgraf Pro base URL: the realm is what mints the token,
    so two wikis on the same Jamgraf Pro share one sign-in, and signing out of one
    signs out of the identity rather than of a single link.
    """
    return f"kahala:{_iss(iss)}"


def _discover(iss: str | None = None) -> dict:
    """The realm's OIDC metadata. Raises on anything that isn't usable."""
    url = f"{_iss(iss)}/.well-known/openid-configuration"
    if not secure_url(url):
        raise ValueError("the sign-in server address is not https")
    with httpx.Client(timeout=_TIMEOUT, follow_redirects=False) as client:
        resp = client.get(url)
    if resp.status_code != 200:
        raise ValueError(f"the sign-in server answered {resp.status_code}")
    meta = resp.json()
    if not isinstance(meta, dict):
        raise ValueError("the sign-in server's metadata isn't usable")
    home = urlparse(_iss(iss)).hostname
    for key in ("authorization_endpoint", "token_endpoint"):
        where = str(meta.get(key, ""))
        if not secure_url(where):
            raise ValueError(f"the sign-in server's {key} is missing or not https")
        # The code and the refresh token go to these. A realm's own metadata
        # may not send them off to some other host -- an internal one least
        # of all -- so they must sit with the realm that published them.
        if not related_hosts(urlparse(where).hostname, home):
            raise ValueError(f"the sign-in server's {key} is on another host "
                             f"({urlparse(where).hostname}), so nothing was sent")
    return meta


def _post_token(form: dict, meta: dict) -> dict:
    with httpx.Client(timeout=_TIMEOUT, follow_redirects=False) as client:
        resp = client.post(meta["token_endpoint"], data=form)
    if resp.status_code != 200:
        # Keycloak puts a machine-readable reason in the body; surface that
        # rather than the body itself, which can echo the code back.
        try:
            body = resp.json()
        except Exception:
            body = {}
        # Valid JSON that isn't an object -- a bare string or array from a proxy
        # rather than the IdP -- would make `.get` raise out of here, and this
        # function's contract is that a non-200 always arrives as a written
        # reason (`_clean` says as much, and `complete` puts it on screen).
        if not isinstance(body, dict):
            body = {}
        code = body.get("error") or ""
        reason = body.get("error_description") or code
        message = (f"the sign-in server answered {resp.status_code}"
                   + (f" ({reason})" if reason else ""))
        # The machine-readable code, not the status: Keycloak answers 400 both
        # for a dead refresh token and for a request we built wrong, and only
        # the first of those should cost the person their sign-in.
        if code in _DEAD_GRANT:
            raise GrantRejected(message)
        raise ValueError(message)
    return resp.json()


def _remember_access(data: dict, iss: str | None = None) -> str | None:
    token = data.get("access_token")
    if not token:
        return None
    try:
        ttl = float(data.get("expires_in") or 300)
    except (TypeError, ValueError):
        ttl = 300.0
    _access[_iss(iss)] = {"token": token, "expires": time.time() + ttl}
    return token


def _sweep() -> None:
    cutoff = time.time() - _FLOW_TTL
    for state in [s for s, f in _pending.items() if f["born"] < cutoff]:
        _pending.pop(state, None)


def _clean(exc: Exception) -> str:
    """An exception's message with no token material in it.

    Only ever called on exceptions this module raised itself (which carry
    written reasons) or on httpx transport errors (which carry addresses, not
    credentials) -- but the guard is cheap and the cost of being wrong is a
    credential in a rendered error page.
    """
    text = str(exc) or exc.__class__.__name__
    return text if len(text) < 200 else text[:200] + "…"


def forget() -> None:
    """Drop in-memory state. For tests and for sign-out."""
    _pending.clear()
    _access.clear()
    _advertised.clear()
