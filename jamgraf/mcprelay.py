"""The process Claude starts as "the Jamgraf MCP server": a relay to the real one.

Claude starts an MCP server once and keeps it for the life of the session, so a
server started before an upgrade goes on running the code it started with. That
is not a cosmetic problem here: an older server writes the wiki registry without
the lock the app now takes, and pushes and pulls without recording them, and
nothing in the new code can reach into a process that never loaded it.

So the command Claude runs is this relay, and the server is its child. The relay
passes JSON-RPC lines through untouched; before forwarding a request it asks
whether the installed code has changed since the child started, and if it has,
it stops the child, starts one on the new code and replays the client's
`initialize` handshake to it, so Claude carries on without noticing. That is the
only protocol knowledge here — the relay does not know a single tool. (The same
shape as Switchboard's `sbshim`, minus the daemon: Jamgraf's server is cheap to
start, and a child per session keeps every agent's active wiki its own.)

Five things are load-bearing:

* **A restart happens only when nothing is in flight**, in either direction. A
  tool call is part-way through a write until it answers, so a newer version
  waits for the next quiet moment rather than cutting one off. The one request
  that does not count is `subscriptions/listen` (protocol 2026-07-28): it is a
  stream that never answers, so counting it would mean never restarting. It is
  re-sent to the new child under the same id instead, the new child's second
  acknowledgement is swallowed (only for a stream the client already has one
  for), and the stream carries a `list_changed` for whatever the server agreed
  to send on it — which is how a client on that protocol learns the tools
  moved. On the older wire there is no stream; the `initialize` handshake is
  what gets replayed, and `list_changed` goes out bare, for the kinds the
  client was told at the start to expect. A request the child makes of the
  client travels under a relay id that names its child, so a late answer to a
  child that has gone never reaches its replacement.
* **The relay holds no wiki.** It never opens a database: a handle held here
  would be a handle `db.file_move` cannot close (rule 14), in a process that
  outlives every upgrade.
* **Everything the relay will ever run is imported before it starts.** The
  updater swaps the bundle and deletes the old one while this process is still
  running from it; a module imported lazily after that is a module that is no
  longer there. `tests/test_mcp_relay.py` checks a whole session, restart and
  crash included, imports nothing new.
* **`JAMGRAF_MCP_CHILD=1` is a permanent contract.** A relay from this release
  will start children from every later one, and it says "serve directly" with
  that variable. Renamed, every relay already running would start a second
  relay instead of a server.
* **A child that dies is reported, not hidden.** Requests it was handling get an
  error saying the change may or may not have landed, open listen streams are
  ended with a notice (a silent stream looks like one with nothing to say), and
  the next request starts a new child. The active wiki is not carried across — rule 4: the agent
  is told to `switch_wiki` again, never handed a guess.
"""
from __future__ import annotations

import collections
import hashlib
import json
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path

CHILD_ENV = "JAMGRAF_MCP_CHILD"

# JSON-RPC "server error" range. The client shows the message; it says what
# happened and what to do, because a bare code tells a model nothing.
_ERR = -32000
_DIED = ("Jamgraf's MCP server stopped while handling this request, so it may "
         "or may not have taken effect — check before repeating a change. The "
         "next call starts it again (call switch_wiki first: a new server has no "
         "active wiki).")
_NO_START = ("Jamgraf's MCP server could not be started: {}. The next call "
             "tries again.")

_CHANGED_KINDS = ("tools", "resources", "prompts")
_LISTEN = "subscriptions/listen"
_ACK = "notifications/subscriptions/acknowledged"
_SUB_ID = "io.modelcontextprotocol/subscriptionId"
_CHILD_ID = "jamgraf-relay:"    # prefix of a child's request id, as the client sees it
_STREAM_ENDED = ("Jamgraf's MCP server stopped, so this notification stream has "
                 "ended. Listen again to keep receiving notifications.")


def is_child() -> bool:
    """True in the process that should serve MCP itself, rather than relay."""
    return os.environ.get(CHILD_ENV) == "1"


def child_argv() -> list[str]:
    """How to start the real server on whatever code is installed *now*.

    `sys.executable` is a path, not a process: after the updater swaps the
    bundle, or pip replaces the package, the same path runs the new code.
    """
    if getattr(sys, "frozen", False):
        return [sys.executable]
    return [sys.executable, "-m", "jamgraf.mcp_server"]


def child_env() -> dict[str, str]:
    env = dict(os.environ)
    env[CHILD_ENV] = "1"
    if getattr(sys, "frozen", False):
        env["JAMGRAF_MCP"] = "1"   # the bundle's binary is also the window
    return env


def source_root() -> Path | None:
    """The package whose bytecode a restart must not trust, or None (frozen)."""
    if getattr(sys, "frozen", False):
        return None
    return Path(__file__).resolve().parent


def _drop_bytecode(root: Path) -> None:
    """Delete the package's cached ``.pyc`` files before a restart on new code.

    Python trusts a ``.pyc`` whose recorded source size and mtime (whole
    seconds) still match. An edit that keeps the size, saved in the same second
    — or a file put back with its old timestamp — leaves the old bytecode
    looking valid: the relay sees new contents (it hashes them), restarts, and
    the new child runs the old code anyway. Only this package is fingerprinted,
    so it is the only code a restart can promise is new; recompiling it is a
    fraction of a second. A file that won't go (a read-only install) is left —
    those are written by an installer, with fresh timestamps.
    """
    for pyc in root.rglob("__pycache__/*.pyc"):
        try:
            pyc.unlink()
        except OSError:
            pass


def _walk(root: Path, entry) -> str | None:
    """Hash `entry(path, rel)` over every file under `root`, in a stable order.

    Any error, or no files at all, is None: a directory that is missing or half
    written must read as "can't tell", never as a stable — and so "settled" —
    empty hash that would start a server on nothing.
    """
    if not root.is_dir():
        return None
    digest = hashlib.sha256()
    seen = 0

    def fail(exc):
        raise exc

    try:
        for dirpath, dirnames, filenames in os.walk(root, onerror=fail):
            dirnames[:] = sorted(d for d in dirnames if d != "__pycache__")
            for name in sorted(filenames):
                path = os.path.join(dirpath, name)
                part = entry(path, os.path.relpath(path, root))
                if part is not None:
                    digest.update(part)
                    seen += 1
    except OSError:
        return None
    return digest.hexdigest() if seen else None


def _source(path: str, rel: str) -> bytes | None:
    """A `.py` file's name and contents: a match on size and mtime is not
    proof the code is the same, and reading ~60 files is about 2ms."""
    if not rel.endswith(".py"):
        return None
    with open(path, "rb") as fh:
        return rel.encode() + b"\0" + hashlib.sha256(fh.read()).digest()


def _stat(path: str, rel: str) -> bytes:
    st = os.lstat(path)
    return f"{rel}:{st.st_size}:{st.st_mtime_ns}\n".encode()


def _bundle_root() -> Path:
    """The `.app` a frozen executable lives in (`…/X.app/Contents/MacOS/X`),
    or the folder it sits in anywhere else."""
    here = Path(sys.executable).parent
    return here.parent.parent if here.parent.name == "Contents" else here


def code_fingerprint() -> str | None:
    """Identify the installed code, or None while it cannot be read.

    Cheap enough to ask before every request. A bundle is replaced whole, so its
    executable's identity answers it; a package is hashed by content, which
    also makes a checkout pick up an edit. None (mid-swap, say) means "can't
    tell", never "changed".
    """
    if getattr(sys, "frozen", False):
        try:
            st = os.stat(sys.executable)
        except OSError:
            return None
        return f"{st.st_ino}:{st.st_mtime_ns}:{st.st_size}"
    return _walk(Path(__file__).resolve().parent, _source)


def install_snapshot() -> str | None:
    """The whole install, for deciding it has finished arriving.

    A changed fingerprint says an install started, not that it finished: the
    updater's copy can land the executable well before the frameworks beside
    it. So the relay waits until *this* — every file in the bundle — has held
    still. A package's snapshot is its fingerprint, since that already reads
    every source file.
    """
    if getattr(sys, "frozen", False):
        return _walk(_bundle_root(), _stat)
    return code_fingerprint()


def _parse(line: bytes) -> dict | None:
    try:
        msg = json.loads(line)
    except ValueError:
        return None
    return msg if isinstance(msg, dict) else None


def _key(msg_id) -> str:
    return json.dumps(msg_id, sort_keys=True)


def _line(msg: dict) -> bytes:
    return json.dumps(msg, separators=(",", ":")).encode() + b"\n"


class _Replay:
    def __init__(self, rid: str, gen: int):
        self.rid, self.gen = rid, gen
        self.done = threading.Event()
        self.result: dict | None = None


def _relay_id(gen: int, original) -> str:
    """The id a child's request travels under: unique across children, so an
    answer that arrives after its child has gone can't be taken for an answer
    to a newer child's request that happens to reuse the number."""
    return f"{_CHILD_ID}{gen}:{json.dumps(original)}"


def _from_relay_id(rid) -> tuple[int, object] | None:
    if not isinstance(rid, str) or not rid.startswith(_CHILD_ID):
        return None
    gen, _, original = rid[len(_CHILD_ID):].partition(":")
    try:
        return int(gen), json.loads(original)
    except ValueError:
        return None


class Relay:
    """One client session's relay. `run()` returns when the client hangs up."""

    def __init__(self, argv: list[str], env: dict[str, str], *,
                 fingerprint=code_fingerprint, snapshot=install_snapshot,
                 stdin=None, stdout=None, settle: float = 2.0,
                 init_timeout: float = 120.0, stop_timeout: float = 10.0,
                 source_root: Path | None = None, log=None):
        self._argv, self._env = argv, env
        self._fingerprint, self._snapshot = fingerprint, snapshot
        self._in = stdin if stdin is not None else sys.stdin.buffer
        self._out = stdout if stdout is not None else sys.stdout.buffer
        self._settle = settle
        self._source_root = source_root
        self._init_timeout, self._stop_timeout = init_timeout, stop_timeout
        self._log = log or (lambda s: sys.stderr.write(f"jamgraf mcp relay: {s}\n"))

        self._out_lock = threading.Lock()
        # Guards everything the child's reader thread also touches.
        self._lock = threading.Lock()
        self._child: subprocess.Popen | None = None
        self._live = False
        self._gen = 0
        self._pending_client: set[str] = set()   # our client's requests, unanswered
        self._pending_child: set[str] = set()    # the child's, by relay id, unanswered
        self._replay: _Replay | None = None
        self._listens: dict[str, dict] = {}      # open listen streams, by id
        self._acked: dict[str, dict] = {}        # ...and what the server agreed to send
        self._relistened: set[str] = set()       # acks the client already has
        self._init_result: dict | None = None    # what the client was told at the start
        # A request the client cancelled may still be running: the server
        # never answers it, so nothing will say when it stops.
        self._cancelled_running = False

        # Only the client thread touches these.
        self._child_fp: str | None = None
        self._init_msg: dict | None = None
        self._initialized = False
        self._seq = 0
        # The client's lines, read on a thread of their own so that waiting on a
        # new child's handshake never stops us hearing the client answer it.
        self._inbox: queue.Queue = queue.Queue()
        self._deferred: collections.deque = collections.deque()

    # -- the client's side ---------------------------------------------------

    def run(self) -> int:
        threading.Thread(target=self._read_client, daemon=True,
                         name="jamgraf-mcp-client").start()
        self._spawn()
        try:
            while (line := self._next_line()) is not None:
                self._from_client(line)
        except KeyboardInterrupt:
            pass
        self._stop_child()
        return 0

    def _read_client(self) -> None:
        try:
            for line in iter(self._in.readline, b""):
                self._inbox.put(line)
        finally:
            self._inbox.put(None)           # end of input

    def _next_line(self) -> bytes | None:
        if self._deferred:
            return self._deferred.popleft()
        return self._inbox.get()

    def _from_client(self, line: bytes) -> None:
        msg = _parse(line)
        method = msg.get("method") if msg else None
        has_id = msg is not None and "id" in msg
        is_request = method is not None and has_id

        if method == "initialize":
            self._init_msg, self._initialized = msg, False
        elif method == "notifications/initialized":
            self._initialized = True
        elif method == "notifications/cancelled":
            # The receiver of a cancel need not answer, so the request stops
            # counting as in flight here — or it would hold off every upgrade.
            k = _key((msg.get("params") or {}).get("requestId"))
            with self._lock:
                if k in self._pending_client:
                    self._cancelled_running = True
                self._pending_client.discard(k)
                self._listens.pop(k, None)
                self._acked.pop(k, None)

        if msg is not None and method is None and has_id:
            self._answer_child(msg)
            return

        if is_request and method != "initialize":
            self._maybe_upgrade()
        with self._lock:
            live = self._live
        if not live:
            if not is_request:
                return            # nobody to tell; the replay re-sends the handshake
            error = self._spawn(replay=method != "initialize")
            if error:
                self._reply_error(msg["id"], _NO_START.format(error))
                return

        if method == _LISTEN:
            # A stream, not a call: remembered so a new child can carry it on,
            # and never counted as in flight.
            k = _key(msg["id"])
            with self._lock:
                self._listens[k] = msg
                proc = self._child if self._live else None
            if proc is None or not self._write(proc, line):
                with self._lock:
                    self._listens.pop(k, None)
                self._reply_error(msg["id"], _DIED)
            return

        self._to_child(line, msg["id"] if is_request else None)

    def _answer_child(self, msg: dict) -> None:
        """The client answering a request the child made."""
        k = _key(msg["id"])
        with self._lock:
            mine = k in self._pending_child
            self._pending_child.discard(k)
            proc = self._child if self._live else None
            gen = self._gen
        origin = _from_relay_id(msg["id"])
        if not mine or proc is None or origin is None or origin[0] != gen:
            return                      # for a child that has gone
        self._write(proc, _line({**msg, "id": origin[1]}))

    def _to_child(self, line: bytes, request_id) -> None:
        k = _key(request_id) if request_id is not None else None
        with self._lock:
            proc = self._child if self._live else None
            if proc is not None and k is not None:
                self._pending_client.add(k)
        if proc is None:
            if k is not None:
                self._reply_error(request_id, _DIED)
            return
        if not self._write(proc, line) and k is not None:
            with self._lock:
                ours = k in self._pending_client
                self._pending_client.discard(k)
            if ours:
                self._reply_error(request_id, _DIED)

    def _idle_locked(self) -> bool:
        return not self._pending_client and not self._pending_child

    def _maybe_upgrade(self) -> None:
        """Restart onto new code, if there is new code and nothing is in flight.

        Idleness is checked again, in the same critical section that retires
        the child, after the install has settled — which can take seconds, and a
        request the child makes meanwhile must not be cut off by a decision
        taken before it existed.
        """
        with self._lock:
            if not self._live or not self._idle_locked():
                return
        reason = self._upgraded()
        if not reason:
            return
        with self._lock:
            if not self._live or not self._idle_locked():
                return                  # busy again; the next quiet request looks
            patient = self._cancelled_running
            proc = self._retire_locked()
        self._log(f"installed code changed; restarting the server ({reason})")
        self._finish_stop(proc, patient)

    def _upgraded(self) -> str | None:
        """Checked before every request: a check skipped "because we looked a
        moment ago" is a call served by the old code after the install."""
        seen = self._fingerprint()
        if seen is None or seen == self._child_fp:
            return None
        # Wait for the install to finish: a bundle mid-copy or a package
        # mid-pip is not code to start. Give up for now if it won't settle;
        # the next request looks again.
        snap = self._snapshot()
        if snap is None:
            return None
        since = time.monotonic()
        deadline = since + max(30.0, self._settle * 10)
        while time.monotonic() < deadline:
            time.sleep(min(0.2, self._settle / 4 or 0.05))
            again = self._snapshot()
            if again is None:
                return None
            if again != snap:
                snap, since = again, time.monotonic()
            elif time.monotonic() - since >= self._settle:
                return "new install settled"
        return None

    # -- the child's side ----------------------------------------------------

    def _spawn(self, replay: bool = False) -> str | None:
        """Start a child; with `replay`, hand it the client's session too.

        Returns None on success, else what went wrong in a few words.
        """
        fp = self._fingerprint()
        if (self._source_root is not None and self._child_fp is not None
                and fp != self._child_fp):
            _drop_bytecode(self._source_root)
        try:
            proc = subprocess.Popen(
                self._argv, env=self._env, stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=None,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except OSError as exc:
            self._log(f"could not start the server: {exc}")
            return str(exc)
        with self._lock:
            self._gen += 1
            gen = self._gen
            self._child, self._live = proc, True
            self._pending_client.clear()
            self._pending_child.clear()
            self._cancelled_running = False
        self._child_fp = fp
        # Claude's MCP log is where anyone debugging this will look, and the
        # build's smoke test reads this line to prove the relay is in front.
        self._log(f"started the server (pid {proc.pid})")
        threading.Thread(target=self._pump, args=(proc, gen), daemon=True,
                         name=f"jamgraf-mcp-child-{gen}").start()
        if not replay:
            return None
        if self._init_msg is not None:
            error = self._replay_handshake(proc, gen)
            if error:
                return error
        self._relisten(proc)
        return None

    def _relisten(self, proc: subprocess.Popen) -> None:
        """Carry the client's open listen streams over to the new child, and
        tell the client its lists may have changed — but only in ways it was
        told to expect."""
        with self._lock:
            listens = list(self._listens.items())
            acked = {k: self._acked[k] for k, _ in listens if k in self._acked}
            # Only a stream the client has an ack for gets the second one
            # swallowed; one still waiting for its first must receive it.
            self._relistened = set(acked)
            init = self._init_result
        for k, msg in listens:
            self._write(proc, _line(msg))
            honoured = acked.get(k)
            for kind in _CHANGED_KINDS:
                if honoured and honoured.get(f"{kind}ListChanged"):
                    self._emit({"jsonrpc": "2.0",
                                "method": f"notifications/{kind}/list_changed",
                                "params": {"_meta": {_SUB_ID: msg["id"]}}})
        if init is not None:            # the handshake wire: no stream to tag
            caps = init.get("capabilities") or {}
            for kind in _CHANGED_KINDS:
                if (caps.get(kind) or {}).get("listChanged"):
                    self._emit({"jsonrpc": "2.0",
                                "method": f"notifications/{kind}/list_changed"})

    def _replay_handshake(self, proc: subprocess.Popen, gen: int) -> str | None:
        self._seq += 1
        slot = _Replay(f"jamgraf-relay-{self._seq}", gen)
        with self._lock:
            self._replay = slot
        sent = self._write(proc, _line({**self._init_msg, "id": slot.rid}))
        answered = sent and self._await_replay(slot)
        with self._lock:
            self._replay = None
            first = self._init_result
        result = (slot.result or {}).get("result") if answered else None
        if not isinstance(result, dict):
            self._log("the new server did not complete the handshake")
            self._stop_child()
            return "it did not finish starting up"
        if self._initialized:
            self._write(proc, _line({"jsonrpc": "2.0",
                                     "method": "notifications/initialized"}))
        version = (result.get("serverInfo") or {}).get("version", "?")
        self._log(f"now serving Jamgraf {version}")
        if first is not None and any(result.get(f) != first.get(f)
                                     for f in ("instructions", "capabilities")):
            # MCP has no way to hand a client new instructions mid-session;
            # said here so a stale contract is at least visible in the log.
            self._log("its instructions or capabilities differ from what the "
                      "client was given at the start of this session; the "
                      "client sees the new ones once it reconnects")
        return None

    def _await_replay(self, slot: "_Replay") -> bool:
        """Wait for the new child's handshake, still serving the client.

        A server may ping the client before it answers `initialize`, and wait
        for the reply. That reply arrives on the client's input, so it is
        routed to the child here; anything else the client sends meanwhile is
        held, in order, until the handshake is done.
        """
        deadline = time.monotonic() + self._init_timeout
        while not slot.done.is_set():
            left = deadline - time.monotonic()
            if left <= 0:
                return False
            try:
                line = self._inbox.get(timeout=min(0.05, left))
            except queue.Empty:
                continue
            if line is None:                    # the client has gone
                self._deferred.append(None)
                return slot.done.is_set()
            msg = _parse(line)
            if msg is not None and msg.get("method") is None and "id" in msg:
                self._answer_child(msg)
            else:
                self._deferred.append(line)
        return True

    def _pump(self, proc: subprocess.Popen, gen: int) -> None:
        for line in iter(proc.stdout.readline, b""):
            msg = _parse(line)
            with self._lock:
                if gen != self._gen:
                    # A child being stopped. Nothing of the client's was in
                    # flight, and what it says while shutting down (a listen
                    # stream "ending gracefully", say) is not true of the
                    # stream, which carries on through its successor.
                    continue
                if msg is not None:
                    line = self._from_child_locked(msg, line, gen)
            if line is not None:
                self._emit_line(line)
        proc.wait()
        self._gone(gen)

    def _from_child_locked(self, msg: dict, line: bytes, gen: int) -> bytes | None:
        """Book-keeping for one line from the current child. Returns the line
        to pass on (perhaps rewritten), or None to swallow it."""
        method = msg.get("method")
        params = msg.get("params") or {}
        if "id" in msg and method is None:          # an answer
            slot = self._replay
            if slot is not None and slot.gen == gen and msg["id"] == slot.rid:
                slot.result = msg
                slot.done.set()
                return None
            k = _key(msg["id"])
            self._pending_client.discard(k)
            if self._listens.pop(k, None) is not None:
                self._acked.pop(k, None)            # the stream has ended
            if (self._init_result is None and self._init_msg is not None
                    and msg["id"] == self._init_msg.get("id")):
                self._init_result = msg.get("result") or {}
            return line
        if "id" in msg:                             # the child asking the client
            rid = _relay_id(gen, msg["id"])
            self._pending_child.add(_key(rid))
            return _line({**msg, "id": rid})
        if method == _ACK:
            k = _key((params.get("_meta") or {}).get(_SUB_ID))
            if k in self._listens:
                self._acked[k] = params.get("notifications") or {}
            if k in self._relistened:
                self._relistened.discard(k)
                return None                         # the client has this ack already
            return line
        if method == "notifications/cancelled" and "requestId" in params:
            rid = _relay_id(gen, params["requestId"])
            self._pending_child.discard(_key(rid))
            return _line({**msg, "params": {**params, "requestId": rid}})
        return line

    def _gone(self, gen: int) -> None:
        """The child's output ended. Expected after a stop; otherwise, a crash."""
        with self._lock:
            if gen != self._gen or not self._live:
                return
            self._live = False
            orphans = [json.loads(k) for k in self._pending_client]
            streams = [json.loads(k) for k in self._listens]
            self._pending_client.clear()
            self._pending_child.clear()
            self._listens.clear()
            self._acked.clear()
            self._relistened.clear()
            slot = self._replay
        if slot is not None and slot.gen == gen:
            slot.done.set()
        self._log("the server exited unexpectedly")
        for request_id in orphans:
            self._reply_error(request_id, _DIED)
        # A stream that goes quiet looks exactly like one with nothing to say.
        # Ending it is what tells the client to listen again.
        for request_id in streams:
            self._reply_error(request_id, _STREAM_ENDED)

    def _retire_locked(self) -> subprocess.Popen | None:
        proc = self._child
        self._child, self._live = None, False
        self._gen += 1                  # its end of output is now expected
        self._pending_client.clear()
        self._pending_child.clear()
        self._cancelled_running = False
        return proc

    def _stop_child(self) -> None:
        with self._lock:
            patient = (self._cancelled_running or bool(self._pending_client)
                       or bool(self._pending_child))
            proc = self._retire_locked()
        self._finish_stop(proc, patient)

    def _finish_stop(self, proc: subprocess.Popen | None,
                     patient: bool = False) -> None:
        """End a child. `patient`: it may still be doing work, so never kill it.

        End of input is how a stdio server is told to stop, and Jamgraf's
        finishes a running tool before it exits (FastMCP runs sync tools on
        anyio worker threads, which are waited for). Killing it after a timeout
        could cut an import or a pull off halfway — and a cancelled call is
        exactly that case, since the server never answers one and so nothing
        says when its work has stopped. Such a child is left to exit on its
        own; one with nothing in flight gets the timeout, so a wedged process
        does not linger.
        """
        if proc is None:
            return
        try:
            proc.stdin.close()      # end of input is how a stdio server is told
        except OSError:
            pass
        if patient:
            self._log(f"letting the old server (pid {proc.pid}) finish work in "
                      "progress before it exits")
            threading.Thread(target=proc.wait, daemon=True,
                             name=f"jamgraf-mcp-retired-{proc.pid}").start()
            return
        try:
            proc.wait(self._stop_timeout)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                proc.wait(5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()

    # -- writing -------------------------------------------------------------

    @staticmethod
    def _write(proc: subprocess.Popen, line: bytes) -> bool:
        try:
            proc.stdin.write(line if line.endswith(b"\n") else line + b"\n")
            proc.stdin.flush()
            return True
        except (OSError, ValueError):   # gone, or its pipe already closed
            return False

    def _emit_line(self, line: bytes) -> None:
        with self._out_lock:
            self._out.write(line if line.endswith(b"\n") else line + b"\n")
            self._out.flush()

    def _emit(self, msg: dict) -> None:
        self._emit_line(_line(msg))

    def _reply_error(self, request_id, message: str) -> None:
        self._emit({"jsonrpc": "2.0", "id": request_id,
                    "error": {"code": _ERR, "message": message}})


def main() -> int:
    return Relay(child_argv(), child_env(), source_root=source_root()).run()
