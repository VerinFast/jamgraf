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
them. Before forwarding *every* request, it asks one question: *has the
installed code changed since this child started?* It never skips the check
because it asked a moment ago, since that call would then run on the old code
after the install.

- **A bundle** is replaced whole by the updater, so its executable's inode
  answers that.
- **A package** (`pip install -U`, or a checkout after `git pull`) is hashed by
  the *contents* of its `.py` sources. Matching size and mtime are not proof the
  code is the same, and reading about 60 files takes about 2 ms.

A fingerprint it can't read means "can't tell" and never "changed". Examples are
an executable that is missing mid-swap, a package directory that is missing or
empty, or a walk that hits an error. A changed fingerprint only says an install
*started*. The relay then waits until the whole install has held still for a
couple of seconds. For a bundle that means every file in the `.app`, because the
copy can land the executable well before the frameworks beside it.

If the code has changed, the relay:

1. waits until nothing is in flight in either direction. Claude's tool calls
   count, and so do requests the server made of Claude (sampling,
   elicitation), because the answer has to reach the server that asked. It
   checks again after the install settles, in the same step that retires the
   child, because the server may have asked something during the wait. A
   cancelled request stops counting, since its answer may never come;
2. stops the child by closing its input, which is how a stdio server is told to
   exit, then terminates it if it ignores that;
3. starts a new child from the same path (`sys.executable` is a path, not a
   process, so after the swap it is the new app);
4. replays Claude's `initialize` under an id of its own, swallows the reply, and
   sends `notifications/initialized`;
5. tells Claude the tools may have changed (`notifications/tools/list_changed`),
   so it refetches them. It does this only for the kinds the first server said
   it would announce (`listChanged: true`); Jamgraf announces tools.

A request the server makes of Claude carries the server's own id, and a new
server can reuse one. So the relay passes it on under an id that names its child
(`jamgraf-relay:<generation>:<id>`) and translates the answer back. An answer
that arrives for a child that has since gone is dropped rather than taken as the
answer to a newer question.

### The 2026-07-28 protocol

The newer protocol has no `initialize`. Change notifications arrive on a
`subscriptions/listen` request, a stream that never gets an answer. Two things
follow from that.

- **A listen stream does not count as in flight.** If it did, a client that
  listens would never be restarted at all.
- **The stream carries on through the new child.** The relay re-sends the
  stream to the new child under the same id and drops what the old child says
  while it shuts down. That includes "this stream ended gracefully", which is not
  true of a stream that continues. The new child's acknowledgement is swallowed
  only if Claude already has one; a stream still waiting for its first must get
  it. The `list_changed` notification goes out on that stream, tagged with its
  id, and only for the kinds the server agreed to send.

A stream the client cancelled is forgotten, not revived. A stream open when the
child *crashes* is ended with an error saying so. A stream that goes quiet looks
exactly like one with nothing to say, and ending it is what tells Claude to
listen again.

## Why not serve MCP from the app (issue #93)

Issue #93 proposed the other shape: mount the MCP tools inside the running app,
reach them over a unix socket (a named pipe on Windows), and make the command
Claude runs a thin shim in front of that. The relay solves the same problem —
an agent stranded on old code — without what that design costs:

- **MCP keeps working with the app closed.** The child opens the wiki files
  itself, as the server always has. Behind a socket, a closed app means a dead
  MCP surface unless the shim learns to launch it, which is per-platform work
  (`open -a`, `ShellExecute`, a desktop entry) with no launchd to lean on.
- **There is no channel to secure.** A socket is not owner-only by default
  (uvicorn binds `--uds` at `0o666`), and a named pipe's default security
  descriptor is looser still. stdio between Claude and a process it spawned is
  private already, and the relay adds nothing that listens.
- **Windows gets the same design, not a sibling.** CPython has no `AF_UNIX` on
  Windows and asyncio has no unix server there, so #93 needed two channel
  implementations. The relay is stdio and a child process on every platform.
  It reads and writes the raw byte streams (`sys.stdin.buffer`), so Windows'
  text-mode `\n` → `\r\n` translation never touches a frame, and it restarts
  by starting a new child — never by `execv`, which does not replace the process
  on Windows. `tests/test_mcp_relay.py` runs in the Windows CI job to hold that.
- **MCP work stays out of the app's event loop.** A blocking tool can't stall
  the window, because it isn't in the window's process.

What #93 would have bought that this does not: one process for the window and
the agent. The two are still separate, but both run the installed code, so they
differ only in the seconds between an install and the next request. And a
mismatched `JAMGRAF_DATA` (README) is still possible, because the child has a
data directory of its own.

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
- **New instructions.** MCP gives a server no way to hand a client new
  instructions or capabilities mid-session. If an upgrade changes them, the
  relay logs that, and Claude sees the new ones when it next connects.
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
- **A server that may still be working is never killed.** A call the client
  cancelled is never answered (the MCP SDK drops its result), so nothing says
  when its work has stopped, and a sync tool such as an import or a pull keeps
  running after the cancel. When such a server is replaced, or the client hangs
  up mid-call, the relay closes its input and leaves it to exit on its own: a
  Jamgraf server finishes a running tool before it exits (FastMCP runs sync
  tools on anyio worker threads, which are not daemons). Only a server with
  nothing in flight is killed after the stop timeout, so a wedged one does not
  linger.
- **A restart on new code runs the new code.** Python trusts a `.pyc` whose
  recorded source size and whole-second mtime still match, so an edit that
  keeps the size, saved within the same second, kept the old bytecode while the
  relay — which hashes contents — restarted onto it. Before restarting a
  source-mode child because the code changed, the relay deletes the package's
  cached `.pyc` files (`_drop_bytecode`). A bundle has none to go stale.
- **Waiting for a new server still serves the client.** The client's input is
  read on its own thread. While the replayed `initialize` is pending, the
  client's answers to the new server (a startup ping, say) are passed through,
  and anything else it sends is held, in order, until the handshake is done.
  Waiting on the same thread that reads the client would leave that answer
  unread until the handshake timed out and the restart failed.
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
