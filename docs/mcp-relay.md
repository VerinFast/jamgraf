# The MCP relay

Claude starts an MCP server once and keeps the process for the whole session,
which for Claude Desktop is often days. Before the relay, that process *was*
Jamgraf's MCP server, so it went on running the code it started with long after
the app had been updated. Here is what that cost:

- An older server writes the wiki registry (`wikis.json`) without the
  cross-process lock the app takes, so either side can erase the other's change.
- An older server pushes and pulls without recording them, so the Jamgraf Pro
  pane says "never pulled" about a wiki an agent pulled an hour ago.
- Whatever a release fixed in the MCP tools is not fixed for any agent that was
  already connected.

None of that can be fixed from new code, because the process in question never
loads new code. So the command Claude runs is now a relay
(`jamgraf/mcprelay.py`), and the server is its child.

The design is Switchboard's `sbshim`, without the daemon. Jamgraf's server is
cheap to start, and a child per session keeps every agent's active wiki its own
(rule 4).

## What it does

The relay passes JSON-RPC lines between Claude and the child without changing
them. Before forwarding a request, it asks one question: *has the installed code
changed since this child started?*

- **A bundle** is replaced whole by the updater, so its executable's inode
  answers that.
- **A package** (`pip install -U`, or a checkout after `git pull`) is compared
  file by file over its `.py` sources.

A fingerprint it can't read, such as an executable that is missing mid-swap,
means "can't tell" and never "changed". A changed fingerprint must also hold
still for a couple of seconds, because a bundle mid-copy is not code to start.

If the code has changed, the relay:

1. waits until nothing is in flight in either direction. Claude's tool calls
   count, and so do requests the server made of Claude (sampling,
   elicitation), because the answer has to reach the server that asked;
2. stops the child by closing its input, which is how a stdio server is told to
   exit, then terminates it if it ignores that;
3. starts a new child from the same path (`sys.executable` is a path, not a
   process, so after the swap it is the new app);
4. replays Claude's `initialize` under an id of its own, swallows the reply, and
   sends `notifications/initialized`;
5. tells Claude the tools may have changed (`notifications/tools/list_changed`),
   so it refetches them.

### The 2026-07-28 protocol

The newer protocol has no `initialize`. Change notifications arrive on a
`subscriptions/listen` request, a stream that never gets an answer. Two things
follow from that.

- **A listen stream does not count as in flight.** If it did, a client that
  listens would never be restarted at all.
- **The stream carries on through the new child.** The relay re-sends the
  stream to the new child under the same id, swallows the new child's second
  acknowledgement (Claude already has one), and drops what the old child says
  while it shuts down. That includes "this stream ended gracefully", which is not
  true of a stream that continues. The `list_changed` notification goes out on
  that stream, tagged with its id, and only for the kinds the client asked for.

A stream the client cancelled is forgotten, not revived.

## What it does not paper over

- **The active wiki.** A new child has none. Carrying it across would mean the
  relay remembering a tool call and replaying it. That is the shape of issue
  #11, where one agent was handed another's wiki, even though here it would be
  the same session. The MCP server's instructions already tell agents that
  "No active wiki" means the server restarted and they should `switch_wiki`
  again.
- **A crash.** If the child dies mid-call, that call gets an error saying it
  *may or may not* have taken effect, because nobody knows. The next call starts
  a new child. A child that won't start is reported as such and tried again on
  the next call.
- **Servers started before the relay existed.** The process Claude is holding
  is the old server itself, with no relay in front of it, so it needs one
  Claude restart. That is the last time.

## What has to stay true

- **The relay opens no wiki.** `mcp_server.main` decides whether to relay before
  `db.init_db()`. A handle held by the relay is one `db.file_move` can never
  close (rule 14), in a process that outlives every upgrade.
- **The relay imports everything before it starts.** The updater deletes the
  old bundle while the relay is still running from it, so a module first
  imported after that is a module that is no longer there.
  `tests/test_mcp_relay.py` runs a whole session, with an upgrade, a crash and a
  server that won't start, and asserts nothing new was imported.
- **`JAMGRAF_MCP_CHILD=1` is permanent.** It is how a relay tells the child to
  serve directly, and a relay from this release will start children from every
  later one. Renamed, every relay already running would start a second relay
  instead of a server, and every message would pass through both.
- **The bundled path is checked at build time.** Only a frozen bundle restarts
  its own executable, so the suite can't reach that path.
  `scripts/mcp_smoke.py` starts the built `.app` in MCP mode under both names
  (`JAMGRAF_` and the old `WAIKIKI_`). It checks the handshake and the tool list,
  checks that the relay reported starting a server in a process of its own, and
  checks that hanging up leaves nothing running. The suite runs the same script
  against a checkout, and also against a server serving directly, which it must
  refuse.
