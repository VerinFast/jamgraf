# Syncing with Jamgraf Pro

> **The name.** Everything here — what a person reads, this app's files
> (`jamgraf/jamgrafpro.py`, `jamgrafproauth.py`, `jamgrafproworkspace.py`,
> `templates/jamgraf_pro.html`) and this doc — says **Jamgraf Pro** (issue
> #116). The one place the server's build-time code name survives is in
> addresses other things hold, which keep their value as rule 13's old names
> do: the routes `/kahala/*`, the MCP tools `kahala_status` / `kahala_push` /
> `kahala_pull` (agents' allow-lists name them), the `kahala` key in
> `wikis.json`, and the config keys `kahala_issuer` / `kahala_issuers` /
> `kahala_client_id`. (good-place's service was `services/kahala`; it is now
> `services/jamgraf-pro`.) Where those appear below, they are addresses.

Jamgraf Pro is the multi-tenant, server-side half of the same wiki (good-place
`services/jamgraf-pro`). Jamgraf can **link** a local wiki to one there, **push** it
up, **pull** it back down, or **clone** a remote wiki into a new local one.

Both ends speak the shared, version-gated `wiki-interchange` format — Jamgraf Pro
through `packages/wiki-interchange`, Jamgraf through its
[vendored copy](vendoring.md) — so nothing here invents a protocol. This is only
the wire and the credential.

* `jamgraf/jamgrafpro.py` — the link record and the transfers.
* `jamgraf/jamgrafproauth.py` — OpenID Connect, authorization code + PKCE.
* `jamgraf/secretstore.py` — the OS credential store, and the refusal to use
  anything else. `jamgraf/wincreds.py` is its Windows backend.

## What travels

Content, and only content (CLAUDE.md rule 7): pages as canonical Y.Docs, the
hierarchy **by slug**, manual order and starred flags, custom elements,
templates with their metadata schemas, and one copy of each distinct image blob.

Never `tenant_id` or `wiki_id`. Jamgraf Pro re-attaches those from the caller's own
server-resolved scope, and the format's `ServerFieldLeakError` guard refuses a
payload carrying them — so a local push cannot steer where it lands or escalate
into another tenant's wiki. Embeddings are never shipped either: they are
derived data, regenerated locally on import.

## Push and pull both merge. Neither deletes.

This is the single most important thing to understand about the feature, and the
UI says it next to the buttons rather than only here.

A snapshot round-trip merges by slug on both ends. A push adds and updates pages
on Jamgraf Pro and removes nothing there; a pull does the same locally. So:

* a page you deleted locally is **still on Jamgraf Pro** after a push, and
* the next pull **brings it back**.

Calling this "upload" or "sync" would set up exactly the surprise issue #58
warned about, so it isn't called that anywhere in the interface. Deleting a page
on both sides is a deliberate act on both sides.

## Incremental by default

A push or a pull sends **only what changed**. Jamgraf publishes a state vector —
a per-page Yjs summary, plus digests of the elements, templates and images it
holds — and the far end replies with just the missing bytes. Re-syncing a
215-page wiki that differs by a paragraph is a few kilobytes rather than ~57MB.

Definitions travel with the pages (interchange spec v3), so a page never arrives
referring to a custom element the peer has never seen. That was not always true:
before v3 the incremental path carried pages *only*, so a peer's pages stayed
current while its definitions silently went stale — and nothing reported it.

### When a sync goes full

Two situations make Jamgraf transfer the whole wiki instead. Both are automatic,
and both **say so in the result** — a fallback nobody can see is one nobody can
question.

* **The far end predates spec v3.** Detected by the *absence* of the definition
  sections in its envelope, not by a version number: both v3 envelope kinds
  always emit `elements`/`templates`/`images`, empty or not, so a missing key
  identifies an older peer. That distinction is the whole trick — a v3 peer with
  nothing new to send and an old peer that *cannot* send definitions produce
  byte-identical content, and only one of them is safe to sync incrementally.
* **An image did not survive the trip.** A per-page changelog is a Yjs update
  naming the *sender's* image ids. `store.apply_wiki_changelog` remaps them from
  the envelope's `image_ids` once the merge lands — a normal local edit, never a
  rewrite inside the CRDT payload, which would corrupt it. If any page still
  points at an image this wiki does not have, the pull repairs itself with a full
  bundle rather than leaving a page that renders a broken image and says nothing.

A genuine error — 403, 404, an unreachable host — is **reported, not retried**
as a full transfer. Falling back on a real failure just fails again, slower.

*Transfer the whole wiki instead* in the Jamgraf Pro pane forces the full path by
hand, and the MCP tools take `full=True` for the same reason.

## Signing in

Jamgraf Pro authenticates against Keycloak natively (good-place decision D5), so
Jamgraf is an OIDC **public client**: `good-place-waikiki`, standard flow with
PKCE S256 and **no client secret**. A desktop binary cannot keep a secret —
anyone holding the `.app` holds it — so PKCE, not a secret, is what binds an
authorization code to the app that asked for it.

The redirect comes back to **`http://127.0.0.1:<port>/kahala/callback`**, a
route on Jamgraf's own server. Two reasons:

* There is no second listener to start, no port race, and no window in which an
  unrelated socket is open.
* RFC 8252 §7.2 warns that any other app on the machine can claim a custom URL
  scheme and intercept the code. Jamgraf's `jamgraf://` scheme is an
  [allow-list of page destinations](deep-links.md) precisely because it is an
  unauthenticated external input; an auth callback has no business going through
  it, and an early draft of the Jamgraf Pro-side chart registered a
  `goodplace-jamgraf://` scheme that no build of this app has ever claimed.

The redirect URI always uses `127.0.0.1`, never `config.HOST`, which becomes
`0.0.0.0` when LAN sharing is on — not an address a browser can return to.

### Signing in from the packaged app

In the desktop shell the sign-in opens in the **system browser**, not in
Jamgraf's own window. RFC 8252 §8.12 says a native app must not run OAuth in an
embedded user-agent, and WKWebView is one — the app could read what is typed
into it, which is the trust problem the rule exists for. The practical cost has
the same shape as the principle: inside our window there is no Keycloak session
to reuse, no password manager, and no second factor that depends on either.

So `/kahala/signin?shell=desktop` returns the authorize URL as JSON and the pane
hands it to `pywebview.api.open_url`. The code still comes back to
`http://127.0.0.1:<port>/kahala/callback`, which *this* process serves — which
browser made the request does not matter.

Because that flow finishes in another application, two things follow. The
callback renders a short "you can close this tab" page rather than redirecting
into the app UI, which would otherwise leave the person looking at Jamgraf in a
stray browser tab. And the pane **polls** `/kahala/state`, because a window whose
sign-in completed elsewhere gets no event and would otherwise sit showing "not
signed in" until someone thought to reload. A flow whose `state` we did not mint
is treated as external: a callback we never started is not something to steer the
app's own window on.

## Where the refresh token lives, and why not anywhere else

In the operating system's own credential store, under service `Jamgraf`, keyed
by the realm's issuer: the **macOS Keychain**, or the **Windows Credential
Manager** (`jamgraf/wincreds.py`). A platform with a real store gets a backend
rather than an exception to the rule below; a platform without one refuses to
sign in and says so. There is no file backend, not even a hidden one.

The two obvious alternatives are both wrong:

* **The wiki's `settings` table.** The wiki file *is* the export — "Save wiki"
  copies that database and `store.export_wiki_bundle` reads from it — so a token
  there is handed to whoever you share a wiki with.
* **`app_config.json`.** It never leaves on its own, but it is plaintext in the
  data directory and lands in Time Machine and any folder backup.

The link record (address + remote wiki name) is not secret and lives in
`data/wikis.json`, in the registry entry for the wiki. That is still *outside*
the wiki file, so a shared wiki does not carry a pointer at your Jamgraf Pro.

### What the Keychain actually buys

Stated plainly, because overclaiming here would be its own bug: it protects the
token **at rest and off the machine**. It is not in a file you can accidentally
export, mail, or commit, and a stolen copy of the data directory contains nothing
to sign in with.

It does **not** protect against code already running as you — a same-user
process can shell out to `security`, or call `CredRead`, exactly as we do. That
is the same trust
boundary the rest of the app sits on (`auth.py` grants loopback callers owner
rights), so it is not a new exposure.

The secret never appears in `argv`: `security -i` takes its commands on stdin,
so the token is not visible in `ps` while it is written.

### No silent fallback

If there is no secure store — a future Linux or Windows build, or a Mac without
`security` — signing in is **refused and reported**, and the capabilities pane
says so. There is no file backend to fall back to, not even a hidden one:
writing a credential to a plain file "just for now" is the outcome this design
exists to prevent.

## The slug, not the display name

Jamgraf Pro's *Wikis* page shows both — `StartupOS /startupos` — and the interchange
wire addresses a wiki by its **slug**. Link to the display name and the push
404s, which reads like a permissions problem and arrives long after the mistake
was made.

Both sides derive slugs with the same `slugify`, so `jamgrafpro.link` refuses a
non-slug name *where it is typed* and names the slug it will be. The push 404
carries the same hint, for links made before that check existed. Neither
auto-corrects: if the wiki's slug collided when it was created, Jamgraf Pro's is
`startupos-2` and guessing would send the push somewhere real and wrong.

## Linked is not synced

`jamgrafpro.link` validates the address and the name and writes them to
`wikis.json`. Unless it was asked to create the remote wiki (below), it never
contacts the server, and neither does signing in. So
"linked" is a statement about this machine's configuration — and when it was the
whole status line, a wiki linked an hour ago and one synced for months read
identically. An empty local wiki with a link read as "linked, therefore synced,
therefore the remote is empty too" (issue #101). Nothing had ever been pulled.

The link record now carries three stamps, all UTC ISO strings:

* `linked_at` — written by `wikis.set_link`;
* `last_pull` / `last_push` — written by `wikis.record_sync`, which `jamgrafpro.push`
  / `jamgrafpro.pull` call **only after the transfer reports ok** (a clone counts as
  a first pull). A refusal, an unreachable host or a *partly merged* transfer
  stamps nothing.

`jamgrafpro.status()` exposes all three plus `tracked`, and the pane says **never
pulled** outright when there is no `last_pull`. `tracked` exists because there
are two kinds of empty: a link made by this version with no `last_pull` was never
pulled, while a link made *before* Jamgraf kept a record may have been pulled a
hundred times — calling that "never" would replace one false statement with
another, so the pane says *no pull on record* instead.

Re-linking to the **same** remote keeps the history; pointing the link at a
different remote drops it, because a pull of one wiki says nothing about another.
If recording the stamp fails after a transfer succeeded, the transfer is still
reported as a success with a note — failing it would invite a retry of a push
that worked.

* `pull_started` / `push_started` — written by `wikis.begin_sync` **before** any
  data moves and cleared when the transfer reports back either way. One still
  present means the transfer is running (here or in the MCP server), or the
  process stopped after the data moved and before the stamp was written. The
  pane says it "hasn't reported back" and may have landed, never "never".

The registry is one JSON file written by two processes — the app and the MCP
server Claude starts — each loading it whole, changing one entry and writing it
back. `wikis._registry()` holds a file lock beside it (`wikis.json.lock`) as
well as the thread lock, so neither process's save erases the other's. A copy
of the MCP server started before this version runs the old code until Claude
restarts it, and its transfers are not stamped meanwhile; that cannot be fixed
from here.

## Each link signs in to its own server

A link is per wiki and names its own Jamgraf Pro, so it also names that
server's **sign-in** (issue #95): choosing where to push would otherwise come
with "but only as the one identity this install has". Sign-ins are kept by
**issuer** (`kahala:{issuer}` in the credential store), so several live side by
side, and every function in `jamgrafproauth` takes the issuer it is about.

Which sign-in a Jamgraf Pro address needs, most specific first
(`jamgrafpro.issuer_for`):

1. **`kahala_issuers`** in `app_config.json` — `{address: issuer}`, for a server
   that doesn't say, or to override one that does.
2. **What the link recorded** when it was made.
3. **What the server advertises** — RFC 9728 protected-resource metadata,
   `/.well-known/oauth-protected-resource`, whose `authorization_servers` names
   its realm. Jamgraf Pro serves it unauthenticated (good-place #1243). It is
   believed only if its `resource` describes this deployment (the address
   asked, path included — two deployments can share a host), its issuer is
   https, and that issuer sits **beside the server that named it**: the same
   host or a sibling under its parent domain (`delegate.verinfast.com` for
   `jamgraf.verinfast.com`), never an IP address or `localhost`. A server you
   link may choose your sign-in page; it may not aim this app at an internal
   address or somewhere else entirely — that takes `kahala_issuers`, i.e. you
   saying so. The realm's own OIDC metadata is held to the same rule: its
   authorization and token endpoints must sit with the realm, because the code
   and the refresh token go to them. A redirect (what a server that predates
   it answers) is "nothing advertised", never followed. A definite answer is
   remembered for an hour and a definite "nothing" for five minutes, so a
   server that moves realm is noticed without a restart; a request that got no
   answer at all is not remembered. Asked only on actions that go to the
   network anyway — linking, cloning, listing a server's wikis — never on a
   page render.
4. **The install-wide `kahala_issuer`** — what every link used before, so a
   link made then keeps working unchanged.

The guarantee that matters: **a token minted by one realm is only ever sent to
a Jamgraf Pro whose link names that realm.** Before this, the one token went
to every linked server. Push and pull use the link's recorded or configured
issuer without asking the server again; a link made before #95 keeps the
install-wide sign-in until it is linked again. A link records the realm it was
*made with* — one advertised, or one learned from another link to the same
address (so unlinking that other wiki doesn't quietly move this one to the
default) — never a second lookup that might answer differently, and never a
configured or install-wide one, which stay live.

Refreshing is one at a time per realm, and sign-out waits for a refresh in
flight: Keycloak rotates the refresh token on every use, so two refreshes of
one token would have the second rejected and sign out a person whose new token
had just been saved, and a refresh finishing after a sign-out would write the
sign-in back.

The pane's Account section is about the wiki being viewed: it names that
link's sign-in server, says whether that is the install-wide one, and signs in
or out of that one only. When the address typed into the link form needs a
sign-in the account doesn't have, the wiki picker offers that one by name.
`/kahala/signin` is a GET, which the same-origin check doesn't cover, so an
address it is given that this install hasn't used is never *asked* from there —
only the picker's POST, behind its "List wikis on …" confirmation, discovers a
new address. Otherwise it would be a second route fetching a caller-chosen
address (rule 10).

What is still install-wide: `kahala_client_id`. Every realm so far registers
the same public client (`good-place-waikiki`); a realm that names it otherwise
would need that per server too.

## Creating the wiki there, and finding the ones that exist

A push imports into a wiki that must already exist. Until Jamgraf Pro grew
`PUT /api/interchange/wikis/{wiki}` (good-place #176) the only way to make one
was `POST /wikis/create`, a session-authenticated browser form our bearer token
can't reach, so the pane sent people off to do it by hand — and a link to a
wiki that wasn't there surfaced hours later as a push 404 (issue #114).

Now `jamgrafpro.create_remote` and `jamgrafpro.link(..., create=True)` make it:

* **Idempotent.** 201 when it made one, 200 when it was already there; the pane
  says which. Pressing *Create it there* on a wiki that exists is harmless.
* **The link is recorded only once the server says the wiki is there.** A
  refused create (403: only an owner or admin of the workspace may; 400: not a
  slug) links nothing, which is the whole point.
* **The server's slug wins.** It is used verbatim and named in the reply, and
  that is what gets recorded. A reply naming something we couldn't address is
  refused rather than stored.
* **An older server says so.** No route there answers with the framework's own
  `Not Found` / `Method Not Allowed`, and the error points at its *Wikis* page,
  which *Open Jamgraf Pro…* still opens.

**The picker** (issue #117) is `jamgrafpro.remote_wikis`, reading `GET /api/wikis`.
It answers for the caller's **workspace** (tenant) and names it, so the pane says
*where* a link will land instead of leaving people to guess (issue #107 asked
for exactly that indication); each entry says which local wiki is already linked
to it, so the picker offers *Linked to …* rather than a second clone. Two things
are load-bearing:

* **The route is a POST.** The address is the caller's and the request carries
  our bearer token. Only POSTs under `/kahala` get the middleware's same-origin
  check, so a GET would let any web page aim the token at a host it names —
  the request is the damage, whether or not CORS hides the reply.
* **Same-origin says who may ask, not where the token goes.** The pane looks a
  list up as an address is typed, so an address that isn't `jamgrafpro.known_base`
  (the default, or one some local wiki is already linked to) gets **no request**:
  the answer is `confirm: true`, and the pane shows a button naming that host.
  Only that click sends `confirm=1`. Without it, a pasted or mistyped address
  would receive the token on a `change` event before anybody pressed Link.
* **Names arrive as data.** The pane builds the list with `textContent`, and a
  slug that `_bad_remote` would refuse is dropped rather than offered. Only the
  newest lookup may draw, so a slow answer from an address typed earlier can't
  replace the list for the one typed since.

## Which workspace a link lands in

A Jamgraf Pro account can be in more than one **workspace** (a good-place
tenant), and the same wiki name can exist in each (issue #107). The server picks
a request's workspace from `X-Jamgraf-Workspace` — honoured only when the
caller's own `groups` claim carries that slug — and otherwise falls back,
silently, to the account's **first** workspace. So the failure here is not an
error anywhere: it is a push that succeeds, into another workspace's wiki of the
same name. `jamgraf/jamgrafproworkspace.py` holds the rules; `kahala` sends.

* **A link records its workspace**, and every request made for it — the picker,
  create, the state-vector probe, push, pull, clone — sends
  `X-Jamgraf-Workspace` (never the retired `X-Kahala-` spelling, rule 13). An
  account in one workspace has it recorded without being asked, so a later
  invitation into a second one can't move the link; an account in several must
  choose, and linking without a choice is refused rather than guessed.
* **A transfer confirms before it sends.** The slug must still be in the
  account's groups (someone removed from a workspace is told so, and nothing is
  sent). With more than one workspace, `GET /api/wikis` — which echoes the
  tenant the server resolved — must name it, and a server that answers for
  another (one too old to read the header) or can't say (404) gets nothing.
  With exactly one workspace the server can only resolve to it, so the check
  costs no request.
* **A link from before this record** pointed at whichever workspace the server
  defaulted to, which nobody can now say. For a one-workspace account nothing
  changes. For a multi-workspace account push and pull refuse it, and the pane
  offers *Use this workspace*; recording one keeps the link **untracked** and
  drops its sync history ("no record"), because "never pulled" and the old pull
  time would both be guesses (issue #101's rule). Another workspace is another
  wiki, so changing it on a tracked link starts a fresh history too, and a
  transfer is never stamped on a link moved to another workspace mid-flight.
* **The token is read, not trusted.** The workspace list comes from the access
  token's `groups` claim, decoded without checking the signature: it decides
  only what to *ask* for and what the picker offers. The server verifies the
  token and enforces membership on every request, so nothing here widens access.
  A token that isn't a readable JWT has nothing to compare locally, so a link
  that names a workspace is confirmed with the server every time, and one that
  names none is left to the server as before. Re-saving a link without a
  choice keeps the workspace it already had, and a link saved after a slower
  one started (a create still in flight) is never overwritten by it. A
  workspace typed or posted is held to a plain slug shape before it can become a
  header value.

The picker shows a workspace chooser once the account turns out to be in more
than one. It starts **blank** — the server's default is not a choice, and
preselecting it would be the silent fallback again — and lists nothing until a
workspace is picked; then it lists that workspace's wikis and carries the
choice into *Link* and *Clone*. A link recording no workspace is shown as
"already here" only for an account with a single workspace. `tests/test_jamgraf_pro_workspace.py` pins each rule; every guard there
fails its test when removed.

## Refusals

Every one of these is a normal state that reports itself and changes nothing
locally. They are deliberately *different messages*, because they need different
actions from the reader.

| What happened | What Jamgraf says |
|---|---|
| Not linked / not signed in | Which of the two it is, before any request is made |
| **3xx redirect** | Reported, **never followed** — see below |
| 401 | The sign-in was not accepted, and may have expired |
| 403 | Signed in, but not an owner/admin of that wiki on Jamgraf Pro |
| 404 | No such wiki *that this account can see* — Jamgraf Pro answers identically for a wiki that doesn't exist and one in another tenant, so the message names both possibilities |
| 409 | Refused as incompatible rather than merged; the two ends are on different interchange versions |
| Unreachable host | Named, with "nothing was changed here" |
| 502/503/504 on a pull or before anything was sent | The server's gateway gave up or it is restarting; nothing changed, trying again is safe — never the load balancer's HTML page |
| 502/503/504, or no answer in time, **after a push was sent** | "Didn't confirm the push … it may still have landed … pushing again is safe" — see below |
| A bundle that fails its gates | "Refused rather than merged" — the dry run reads the whole payload first, so nothing local changed |
| A bundle whose **local writes** fail | "Only partly merged … running the same transfer again finishes it" — see below |

A part-written pull is the one refusal that is not a promise that nothing
happened. The import is deliberately not staged-and-swapped (`docs/data-safety.md`
question 4), so a full disk or a lost lock part-way through leaves pages merged —
never deleted, each one an ordinary versioned page, and re-running the same
transfer completes it. `store.import_wiki_bundle` reports when it begins writing
so the two cases can say different things; calling both of them "refused" would
be the comforting sentence rather than the true one.

A push whose reply never came is the other. Jamgraf Pro imports a push inside
the request, behind Google's load balancer, and the balancer answers 502 when it
stops waiting — while the server carries on importing. So a gateway error (or a
read timeout) on the request that *carried the content* is reported as
unconfirmed, not refused: it may have landed, nothing here changed, and pushing
again is safe because a push only merges. The same status on a pull, or on the
state-vector probe before anything was sent, really does mean nothing happened,
and says so. The client's read timeout (660s) sits just past the hosted
balancer's 600s (good-place `jamgraf-pro-backendconfig.yaml`), so the slow end is
the server's answer rather than our patience. Before that BackendConfig the
balancer used GCE's 30s default, which is why a real wiki's push reported 502.
`tests/test_push_gateway_errors.py` pins each case.

### A wiki's name on Jamgraf Pro is one path segment

The name is typed by the owner and goes straight into the interchange URL, so a
name containing `/`, `\`, `?`, `#` or `%` — or `..` — is **refused when it is
entered**, and escaped again on the way out. Unescaped, `..` doesn't address a
wiki at all: `httpx` resolves it and the request arrives at a different route on
that host, with the bearer token attached. A typo must be reported, not sent.

### Redirects are never followed

`httpx` follows redirects by default, and a followed redirect **re-sends the
`Authorization` header** to whatever host the response names. Since every
request here carries a bearer token, that is a credential handed to a third
party. Every client in `jamgrafpro.py` and `jamgrafproauth.py` sets
`follow_redirects=False` and treats a 3xx as a refusal naming the location.

**The retired `kahala.<apex>` hosts** answer everything with a 301/308 to their
`jamgraf.<apex>` twin, which used to mean every old link failed (issue #114).
They are rewritten in `jamgrafpro.canonical_base` **before** a request exists, from
the fixed table `jamgrafpro.LEGACY_HOSTS` — the same pairs as Jamgraf Pro's own
`legacyHostRedirects` — and only on an exact https host match, so
`kahala.verinfast.com.evil.com` is left alone. A link stored against an old host
is rewritten on every read rather than in the registry. That table is the
difference between "we know where this host went" and "a response told us to go
somewhere", so widening it is a security decision, like
`calendarfeed.ALLOWED_HOSTS`: the token goes wherever its right-hand side says.

`tests/test_jamgraf_pro_sync.py` pins this by asserting the token never reaches the
redirect target — flip that argument to `True` and the test goes red.

## Who may do what

* **The person at the machine** may do everything, from the Jamgraf Pro pane.
* **A LAN guest may do none of it.** `/kahala` is in `auth._GUEST_DENY_PREFIX`.
  A guest who could reach `/kahala/link` or `/kahala/clone` could aim this
  machine at a Jamgraf Pro *they* name and push the owner's wiki to it — exfiltration,
  not misconfiguration.
* **An agent (MCP)** gets `kahala_status`, `kahala_push` and `kahala_pull` (both
  taking `full`), and
  deliberately *not* linking, cloning or signing in. Those three establish a
  destination or a credential, which is the owner's call — and signing in needs
  their browser regardless. An agent may move content along a route the owner
  set up; it may not create one.

* **A web page you happen to be visiting** may not either. Jamgraf has no CSRF
  tokens — loopback callers are owner, so any site can POST to `127.0.0.1` and be
  obeyed. Across the rest of the app the worst that does is local damage, which
  is a known accepted risk. Here it is not the same risk: a forged
  `/kahala/link` followed by a forged `/kahala/push` would send the whole wiki to
  a server the attacker names. So every mutating `/kahala` POST is checked for
  `Sec-Fetch-Site` (falling back to `Origin` vs `Host`) and refused when it did
  not come from Jamgraf's own pages. The check lives in the ASGI middleware, not
  in each route, so a route added later cannot forget it — and
  `tests/test_jamgraf_pro_sync.py` enumerates the routes off the app rather than by
  hand for the same reason.

  The general gap is worth closing on its own terms; this PR guards the surface
  that turns it from local damage into exfiltration, and does not silently
  change how every other route behaves.

Push and pull go through the same `jamgrafpro` module for both surfaces, per rule 5,
so a human and an agent get the same transfer, the same gates and the same words.

## Configuration

These default to the hosted Jamgraf Pro and are overridable in
`app_config.json` for another deployment:

| Key | Default |
|---|---|
| `kahala_issuer` | `https://delegate.verinfast.com/kc/realms/good-place` |
| `kahala_issuers` | none — `{"https://pro.example": "https://kc.example/realms/x"}` names the sign-in server for one Jamgraf Pro (#95) |
| `kahala_client_id` | `good-place-waikiki` |
| `kahala_base_url` | `https://jamgraf.verinfast.com` (only prefills the link form) |

The Jamgraf Pro address and remote wiki name are per-wiki and set in the UI.

**The issuer default changed** (issue #114). It used to be
`app.kwirker.com/kc/realms/good-place`, an alias of the same Keycloak; the
hosted Jamgraf Pro verifies `iss` against `delegate.verinfast.com/kc`, its
canonical realm. Because the Keychain account is `kahala:{issuer}`, a bare change
would have read as "everybody was signed out". So `jamgrafproauth._stored_refresh`
reads the old default's entry as a fallback and **moves** it — rule 13's shape:
read the old name, never write it. Three details: it only applies while relying
on the default (a chosen `kahala_issuer` never borrows another realm's token); a
move whose write fails keeps the old entry and still signs in; and **sign-out
deletes under both**, or the next read would move the token straight back. If
the realm turns the moved token down, `access_token` drops it like any other
rejected token and the pane offers a fresh sign-in.

**Not verified against production.** Whether the canonical realm accepts a
refresh token that was issued through the alias has not been established. The
one real attempt so far (a developer's own sign-in, 2026-12-03) was rejected,
and that token may simply have expired. If the realm does reject alias-issued
tokens, upgrading costs everyone one sign-in, the same as having no migration at
all. Nothing worse happens, because a rejected token is dropped rather than
retried.

## The far end

Jamgraf Pro's routes are in `services/jamgraf-pro/jamgraf_pro/routes/interchange.py`
(good-place; the service was `services/kahala` before its rename):

* `PUT  /api/interchange/wikis/{wiki}` — create the push target (OWNER/ADMIN,
  idempotent)
* `GET  /api/interchange/wikis/{wiki}/snapshot` — clone/pull (streamed)
* `POST /api/interchange/wikis/{wiki}/snapshot` — push (multipart, OWNER/ADMIN)
* `GET/POST .../wiki-state-vector`, `.../wiki-changelog`, `.../wiki-updates` —
  the incremental path
* `GET  /api/wikis` (`routes/api_json.py`) — the picker's list, for the
  caller's resolved workspace

It enforces scope translation, the admin gate on bulk push, and the version gate
server-side, because a peer cannot enforce them. The desktop client it admits —
the public `good-place-waikiki` Keycloak client, whose audience mapper stamps
`good-place-kahala` so Jamgraf Pro's existing bearer acceptor takes it — is
good-place/platform issue #63.
