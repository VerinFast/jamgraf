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
  acknowledgement is swallowed, and the stream carries a `list_changed` for
  whatever the client asked to hear about — which is how a client on that
  protocol learns the tools moved. On the older wire there is no stream; the
  `initialize` handshake is what gets replayed, and `list_changed` goes out
  bare.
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
  error saying the change may or may not have landed, and the next request
  starts a new child. The active wiki is not carried across — rule 4: the agent
  is told to `switch_wiki` again, never handed a guess.
"""
from __future__ import annotations

import hashlib
import json
import os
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


def code_fingerprint() -> str | None:
    """Identify the installed code, or None while it cannot be read.

    A bundle is replaced whole, so its executable's inode is enough. A package
    is compared file by file, which also makes a checkout pick up an edit.
    None (mid-swap, say) means "can't tell", never "changed".
    """
    try:
        if getattr(sys, "frozen", False):
            st = os.stat(sys.executable)
            return f"{st.st_ino}:{st.st_mtime_ns}:{st.st_size}"
        root = Path(__file__).resolve().parent
        digest = hashlib.sha256()
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(d for d in dirnames if d != "__pycache__")
            for name in sorted(filenames):
                if name.endswith(".py"):
                    path = os.path.join(dirpath, name)
                    st = os.stat(path)
                    rel = os.path.relpath(path, root)
                    digest.update(f"{rel}:{st.st_mtime_ns}:{st.st_size}\n".encode())
        return digest.hexdigest()
    except OSError:
        return None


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


class Relay:
    """One client session's relay. `run()` returns when the client hangs up."""

    def __init__(self, argv: list[str], env: dict[str, str], *,
                 fingerprint=code_fingerprint, stdin=None, stdout=None,
                 settle: float = 2.0, check_every: float = 1.0,
                 init_timeout: float = 120.0, stop_timeout: float = 10.0,
                 log=None):
        self._argv, self._env = argv, env
        self._fingerprint = fingerprint
        self._in = stdin if stdin is not None else sys.stdin.buffer
        self._out = stdout if stdout is not None else sys.stdout.buffer
        self._settle, self._check_every = settle, check_every
        self._init_timeout, self._stop_timeout = init_timeout, stop_timeout
        self._log = log or (lambda s: sys.stderr.write(f"jamgraf mcp relay: {s}\n"))

        self._out_lock = threading.Lock()
        # Guards everything the child's reader thread also touches.
        self._lock = threading.Lock()
        self._child: subprocess.Popen | None = None
        self._live = False
        self._gen = 0
        self._pending_client: set[str] = set()   # our client's requests, unanswered
        self._pending_child: set[str] = set()    # the child's requests, unanswered
        self._replay: _Replay | None = None
        self._listens: dict[str, dict] = {}      # open listen streams, by id
        self._relistened: set[str] = set()       # their acks still to swallow

        # Only the client thread touches these.
        self._child_fp: str | None = None
        self._init_msg: dict | None = None
        self._initialized = False
        self._checked_at = 0.0
        self._seq = 0

    # -- the client's side ---------------------------------------------------

    def run(self) -> int:
        self._spawn()
        try:
            for line in iter(self._in.readline, b""):
                self._from_client(line)
        except KeyboardInterrupt:
            pass
        self._stop_child()
        return 0

    def _from_client(self, line: bytes) -> None:
        msg = _parse(line)
        method = msg.get("method") if msg else None
        has_id = bool(msg) and "id" in msg
        is_request = method is not None and has_id

        if method == "initialize":
            self._init_msg, self._initialized = msg, False
        elif method == "notifications/initialized":
            self._initialized = True
        elif method == "notifications/cancelled":
            cancelled = (msg.get("params") or {}).get("requestId")
            with self._lock:
                self._listens.pop(_key(cancelled), None)

        if msg is not None and method is None and has_id:
            self._answer_child(msg, line)
            return

        with self._lock:
            live = self._live
        if live and is_request and method != "initialize" and self._idle():
            reason = self._upgraded()
            if reason:
                self._log(f"installed code changed; restarting the server ({reason})")
                self._stop_child()
                live = False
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
            with self._lock:
                self._listens[_key(msg["id"])] = msg
            with self._lock:
                proc = self._child if self._live else None
            if proc is None or not self._write(proc, line):
                with self._lock:
                    self._listens.pop(_key(msg["id"]), None)
                self._reply_error(msg["id"], _DIED)
            return

        self._to_child(line, msg["id"] if is_request else None)

    def _answer_child(self, msg: dict, line: bytes) -> None:
        """The client answering a request the child made."""
        k = _key(msg["id"])
        with self._lock:
            proc = self._child if self._live else None
            mine = k in self._pending_child
            self._pending_child.discard(k)
        if proc is not None and mine:   # else: for a child that has gone
            self._write(proc, line)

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

    def _idle(self) -> bool:
        with self._lock:
            return not self._pending_client and not self._pending_child

    def _upgraded(self) -> str | None:
        now = time.monotonic()
        if now - self._checked_at < self._check_every:
            return None
        self._checked_at = now
        seen = self._fingerprint()
        if seen is None or seen == self._child_fp:
            return None
        # Wait for the install to finish: a bundle mid-copy or a package
        # mid-pip is not code to start. Give up for now if it won't settle;
        # the next request looks again.
        deadline = now + max(30.0, self._settle * 10)
        since = time.monotonic()
        while time.monotonic() < deadline:
            time.sleep(min(0.2, self._settle / 4 or 0.05))
            again = self._fingerprint()
            if again is None:
                return None
            if again != seen:
                seen, since = again, time.monotonic()
            elif time.monotonic() - since >= self._settle:
                return "new install settled"
        return None

    # -- the child's side ----------------------------------------------------

    def _spawn(self, replay: bool = False) -> str | None:
        """Start a child; with `replay`, hand it the client's handshake too.

        Returns None on success, else what went wrong in a few words.
        """
        fp = self._fingerprint()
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
        self._child_fp = fp
        # Claude's MCP log is where anyone debugging this will look, and the
        # build's smoke test reads this line to prove the relay is in front.
        self._log(f"started the server (pid {proc.pid})")
        threading.Thread(target=self._pump, args=(proc, gen), daemon=True,
                         name=f"jamgraf-mcp-child-{gen}").start()
        if not replay:
            return None
        caps = None
        if self._init_msg is not None:
            error, caps = self._replay_handshake(proc, gen)
            if error:
                return error
        self._relisten(proc, caps)
        return None

    def _relisten(self, proc: subprocess.Popen, caps: dict | None) -> None:
        """Carry the client's open listen streams over to the new child, and
        tell the client its lists may have changed."""
        with self._lock:
            listens = list(self._listens.values())
            self._relistened = {_key(m["id"]) for m in listens}
        for msg in listens:
            self._write(proc, _line(msg))
            wanted = (msg.get("params") or {}).get("notifications") or {}
            for kind in _CHANGED_KINDS:
                if wanted.get(f"{kind}ListChanged"):
                    self._emit({"jsonrpc": "2.0",
                                "method": f"notifications/{kind}/list_changed",
                                "params": {"_meta": {_SUB_ID: msg["id"]}}})
        if caps is not None:        # the handshake wire: no stream to tag
            for kind in _CHANGED_KINDS:
                if kind in caps:
                    self._emit({"jsonrpc": "2.0",
                                "method": f"notifications/{kind}/list_changed"})

    def _replay_handshake(self, proc: subprocess.Popen,
                          gen: int) -> tuple[str | None, dict | None]:
        self._seq += 1
        slot = _Replay(f"jamgraf-relay-{self._seq}", gen)
        with self._lock:
            self._replay = slot
        sent = self._write(proc, _line({**self._init_msg, "id": slot.rid}))
        answered = sent and slot.done.wait(self._init_timeout)
        with self._lock:
            self._replay = None
        result = (slot.result or {}).get("result") if answered else None
        if not isinstance(result, dict):
            self._log("the new server did not complete the handshake")
            self._stop_child()
            return "it did not finish starting up", None
        if self._initialized:
            self._write(proc, _line({"jsonrpc": "2.0",
                                     "method": "notifications/initialized"}))
        version = (result.get("serverInfo") or {}).get("version", "?")
        self._log(f"now serving Jamgraf {version}")
        return None, result.get("capabilities") or {}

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
                if msg is not None and "id" in msg:
                    slot = self._replay
                    if (msg.get("method") is None and slot is not None
                            and slot.gen == gen and msg["id"] == slot.rid):
                        slot.result = msg
                        slot.done.set()
                        continue
                    if msg.get("method") is None:
                        self._pending_client.discard(_key(msg["id"]))
                        self._listens.pop(_key(msg["id"]), None)
                    else:
                        self._pending_child.add(_key(msg["id"]))
                elif msg is not None and msg.get("method") == _ACK:
                    meta = (msg.get("params") or {}).get("_meta") or {}
                    k = _key(meta.get(_SUB_ID))
                    if k in self._relistened:
                        self._relistened.discard(k)
                        continue    # the client has this stream's ack already
            self._emit_line(line)
        proc.wait()
        self._gone(gen)

    def _gone(self, gen: int) -> None:
        """The child's output ended. Expected after a stop; otherwise, a crash."""
        with self._lock:
            if gen != self._gen or not self._live:
                return
            self._live = False
            orphans = [json.loads(k) for k in self._pending_client]
            self._pending_client.clear()
            self._pending_child.clear()
            slot = self._replay
        if slot is not None and slot.gen == gen:
            slot.done.set()
        self._log("the server exited unexpectedly")
        for request_id in orphans:
            self._reply_error(request_id, _DIED)

    def _stop_child(self) -> None:
        with self._lock:
            proc = self._child
            self._child, self._live = None, False
            self._gen += 1          # its end of output is now expected
            self._pending_client.clear()
            self._pending_child.clear()
        if proc is None:
            return
        try:
            proc.stdin.close()      # end of input is how a stdio server is told
        except OSError:
            pass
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
    return Relay(child_argv(), child_env()).run()
