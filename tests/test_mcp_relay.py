"""The MCP relay: Claude keeps one process, and that process must not keep old code.

Claude starts an MCP server once per session. Before the relay, that process
*was* the server, so an upgrade left it running the code it started with — the
gap that let an older server write the registry without the new lock and push
without recording it. These tests drive the real stdio path: a client talks to
the relay over pipes, the relay runs a child, and the installed "version" is
changed underneath it.

Most use a small fake server, because the cases that matter — a call in flight,
a crash, a server that won't start, a listen stream — are about the relay, and a
fake can be made to do each on cue. The last ones run the real Jamgraf server,
because the replayed handshake has to satisfy the real MCP library, not a fake's
idea of it.
"""
from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from jamgraf import mcprelay

ROOT = Path(__file__).resolve().parent.parent

FAKE_SERVER = r'''
import json, os, sys, time
version = open(os.environ["FAKE_VERSION_FILE"]).read().strip()
if version == "broken":
    sys.exit(3)
log = open(os.environ["FAKE_LOG"], "a")
modern = os.environ.get("FAKE_MODERN") == "1"
pid = os.getpid()
inited = modern
listens = []

def note(text):
    log.write(f"{pid} {version} {text}\n"); log.flush()

def send(m):
    sys.stdout.write(json.dumps(m) + "\n"); sys.stdout.flush()

for line in sys.stdin:
    m = json.loads(line)
    meth, mid = m.get("method"), m.get("id")
    note(f"got {meth or 'response'} {json.dumps(mid)}")
    if meth == "initialize":
        send({"jsonrpc": "2.0", "id": mid, "result": {
            "protocolVersion": "2025-06-18",
            "capabilities": {"tools": {"listChanged": True}},
            "serverInfo": {"name": "fake", "version": version}}})
        continue
    if meth == "notifications/initialized":
        inited = True
        continue
    if mid is None:
        continue
    if not inited:
        send({"jsonrpc": "2.0", "id": mid,
              "error": {"code": -32602, "message": "not initialized"}})
        continue
    if meth == "subscriptions/listen":
        listens.append(mid)
        send({"jsonrpc": "2.0", "method": "notifications/subscriptions/acknowledged",
              "params": {"_meta": {"io.modelcontextprotocol/subscriptionId": mid},
                         "notifications": m["params"]["notifications"]}})
        continue
    if meth == "whoami":
        send({"jsonrpc": "2.0", "id": mid, "result": {"pid": pid, "version": version}})
    elif meth == "slow":
        time.sleep(m["params"]["secs"])
        send({"jsonrpc": "2.0", "id": mid, "result": {"pid": pid, "version": version}})
    elif meth == "crash":
        os._exit(1)
    elif meth == "ask":
        send({"jsonrpc": "2.0", "id": "srv-1", "method": "sampling/createMessage",
              "params": {}})
        answer = json.loads(sys.stdin.readline())
        note(f"answered {json.dumps(answer.get('result'))}")
        send({"jsonrpc": "2.0", "id": mid,
              "result": {"answer": answer.get("result"), "version": version}})

# Shutting down gracefully: a real server ends its listen streams.
for lid in listens:
    send({"jsonrpc": "2.0", "id": lid,
          "result": {"_meta": {"io.modelcontextprotocol/subscriptionId": lid}}})
note("exit")
'''

DRIVER = r'''
import json, os, pathlib, sys
from jamgraf import mcprelay
vf = pathlib.Path(os.environ["FAKE_VERSION_FILE"])

def fingerprint():
    try:
        return vf.read_text()
    except OSError:
        return None

argv = json.loads(os.environ["RELAY_CHILD_ARGV"])
relay = mcprelay.Relay(argv, dict(os.environ), fingerprint=fingerprint,
                       settle=0.2, check_every=0.0, init_timeout=60,
                       stop_timeout=10)
before = set(sys.modules)
code = relay.run()
pathlib.Path(os.environ["RELAY_IMPORTS"]).write_text(
    json.dumps(sorted(set(sys.modules) - before)))
sys.exit(code)
'''


class Client:
    """Claude, as far as the relay can tell: lines in, lines out."""

    def __init__(self, proc: subprocess.Popen):
        self.proc = proc
        self.lines: queue.Queue = queue.Queue()
        self.seen: list[dict] = []
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        for line in iter(self.proc.stdout.readline, b""):
            self.lines.put(json.loads(line))
        self.lines.put(None)

    def send(self, msg: dict) -> None:
        self.proc.stdin.write((json.dumps({"jsonrpc": "2.0", **msg}) + "\n").encode())
        self.proc.stdin.flush()

    def next(self, timeout: float = 30) -> dict:
        msg = self.lines.get(timeout=timeout)
        assert msg is not None, "the relay closed its output"
        self.seen.append(msg)
        return msg

    def wait_for(self, pred, timeout: float = 30) -> dict:
        deadline = time.monotonic() + timeout
        while True:
            msg = self.next(max(0.1, deadline - time.monotonic()))
            if pred(msg):
                return msg

    def call(self, rid, method: str, params: dict | None = None,
             timeout: float = 30) -> dict:
        self.send({"id": rid, "method": method, "params": params or {}})
        return self.reply(rid, timeout)

    def reply(self, rid, timeout: float = 30) -> dict:
        return self.wait_for(lambda m: m.get("id") == rid and "method" not in m,
                             timeout)

    def handshake(self) -> dict:
        r = self.call(0, "initialize", {"protocolVersion": "2025-06-18",
                                        "capabilities": {},
                                        "clientInfo": {"name": "t", "version": "0"}})
        self.send({"method": "notifications/initialized"})
        return r

    def notifications(self, method: str) -> list[dict]:
        return [m for m in self.seen if m.get("method") == method]

    def hang_up(self, timeout: float = 30) -> int:
        self.proc.stdin.close()
        return self.proc.wait(timeout)


@pytest.fixture
def fake(tmp_path):
    """A relay over the fake server, plus the knobs to upgrade it."""
    server = tmp_path / "fake_server.py"
    server.write_text(FAKE_SERVER)
    driver = tmp_path / "driver.py"
    driver.write_text(DRIVER)
    version = tmp_path / "VERSION"
    version.write_text("1")
    log = tmp_path / "server.log"
    log.touch()
    imports = tmp_path / "imports.json"
    started = []

    def start(modern: bool = False, child=None, extra_env=None) -> Client:
        env = dict(extra_env or os.environ,
                   PYTHONPATH=str(ROOT),
                   FAKE_VERSION_FILE=str(version),
                   FAKE_LOG=str(log),
                   RELAY_IMPORTS=str(imports),
                   RELAY_CHILD_ARGV=json.dumps(child or [sys.executable, str(server)]))
        if modern:
            env["FAKE_MODERN"] = "1"
        proc = subprocess.Popen([sys.executable, str(driver)], env=env, cwd=ROOT,
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        started.append(proc)
        return Client(proc)

    class Knobs:
        pass

    k = Knobs()
    k.start = start
    k.upgrade = lambda v: version.write_text(v)
    k.log = lambda: log.read_text().splitlines()
    k.imports = lambda: json.loads(imports.read_text())
    k.data = tmp_path
    yield k
    for proc in started:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def _lines_for(log: list[str], pid: int) -> list[str]:
    return [line.split(" ", 2)[2] for line in log if line.startswith(f"{pid} ")]


# --- the ordinary session -------------------------------------------------------

def test_a_session_with_no_upgrade_passes_straight_through(fake):
    c = fake.start()
    init = c.handshake()
    assert init["result"]["serverInfo"]["version"] == "1"
    a = c.call(1, "whoami")["result"]
    b = c.call(2, "whoami")["result"]
    assert a == b, "the relay restarted a server nothing had changed under"
    assert c.notifications("notifications/tools/list_changed") == []
    assert c.hang_up() == 0


def test_hanging_up_stops_the_server_too(fake):
    """The relay must not leave a server running after Claude has gone."""
    c = fake.start()
    c.handshake()
    pid = c.call(1, "whoami")["result"]["pid"]
    assert c.hang_up() == 0
    assert _lines_for(fake.log(), pid)[-1] == "exit"


# --- the upgrade ----------------------------------------------------------------

def test_an_upgrade_is_picked_up_at_the_next_call(fake):
    """The point of the relay. The client sees the new version answer, no second
    `initialize` reply, and a `list_changed` so it refetches the tools."""
    c = fake.start()
    c.handshake()
    old = c.call(1, "whoami")["result"]
    assert old["version"] == "1"

    fake.upgrade("2")
    new = c.call(2, "whoami")["result"]

    assert new["version"] == "2"
    assert new["pid"] != old["pid"]
    # The fake refuses anything before a handshake, so "2" answering at all is
    # proof the relay replayed one — and here is the order it arrived in.
    assert _lines_for(fake.log(), new["pid"])[:3] == [
        'got initialize "jamgraf-relay-1"',
        "got notifications/initialized null",
        "got whoami 2"]
    assert _lines_for(fake.log(), old["pid"])[-1] == "exit", (
        "the old server was left running")
    assert [m for m in c.seen if m.get("id") == "jamgraf-relay-1"] == [], (
        "the replayed handshake's reply reached a client that never sent it")
    assert len(c.notifications("notifications/tools/list_changed")) == 1
    assert c.hang_up() == 0


def test_a_call_in_flight_is_never_cut_off_by_an_upgrade(fake):
    """A tool call is part-way through a write until it answers. The upgrade
    waits for the next quiet moment — even a call queued behind it stays on the
    old server, because the first is still running."""
    c = fake.start()
    c.handshake()
    c.send({"id": 10, "method": "slow", "params": {"secs": 1.0}})
    time.sleep(0.3)
    fake.upgrade("2")
    c.send({"id": 11, "method": "whoami", "params": {}})

    slow = c.reply(10)["result"]
    queued = c.reply(11)["result"]
    assert slow["version"] == queued["version"] == "1"
    assert slow["pid"] == queued["pid"]

    after = c.call(12, "whoami")["result"]
    assert after["version"] == "2", "the upgrade never happened once things were quiet"
    assert c.hang_up() == 0


def test_a_request_from_the_server_holds_the_old_server_until_answered(fake):
    """Servers ask clients things too (sampling, elicitation). The answer has to
    reach the server that asked, not its replacement."""
    c = fake.start()
    c.handshake()
    c.send({"id": 20, "method": "ask", "params": {}})
    asked = c.wait_for(lambda m: m.get("method") == "sampling/createMessage")
    fake.upgrade("2")
    c.send({"id": asked["id"], "result": {"text": "yes"}})
    done = c.reply(20)["result"]
    assert done == {"answer": {"text": "yes"}, "version": "1"}
    assert c.call(21, "whoami")["result"]["version"] == "2"
    assert c.hang_up() == 0


def test_an_install_still_being_written_is_not_started(fake):
    """A bundle mid-copy or a package mid-pip is not code to run. A fingerprint
    that can't be read means "can't tell", never "changed"."""
    c = fake.start()
    c.handshake()
    first = c.call(1, "whoami")["result"]
    (fake.data / "VERSION").unlink()
    assert c.call(2, "whoami")["result"] == first
    fake.upgrade("2")
    assert c.call(3, "whoami")["result"]["version"] == "2"
    assert c.hang_up() == 0


# --- when it goes wrong ---------------------------------------------------------

def test_a_crash_is_reported_and_the_next_call_recovers(fake):
    """The call that was running gets an error that does not pretend to know
    whether it landed; the next call gets a new server, handshake replayed."""
    c = fake.start()
    c.handshake()
    first = c.call(1, "whoami")["result"]
    err = c.call(2, "crash")["error"]
    assert "may or may not have taken effect" in err["message"]
    assert "switch_wiki" in err["message"]
    again = c.call(3, "whoami")["result"]
    assert again["pid"] != first["pid"]
    assert again["version"] == "1"
    assert c.hang_up() == 0


def test_a_server_that_wont_start_is_reported_and_tried_again(fake):
    c = fake.start()
    c.handshake()
    c.call(1, "whoami")
    fake.upgrade("broken")
    err = c.call(2, "whoami")["error"]
    assert "could not be started" in err["message"]
    fake.upgrade("3")
    assert c.call(3, "whoami")["result"]["version"] == "3"
    assert c.hang_up() == 0


def test_the_relay_imports_nothing_once_it_is_running(fake):
    """The updater deletes the old bundle while this process still runs from it,
    so a module first imported after that is a module that is not there. A whole
    session — upgrade, crash, a server that won't start — must need nothing new."""
    c = fake.start()
    c.handshake()
    c.call(1, "whoami")
    fake.upgrade("2")
    c.call(2, "whoami")
    c.call(3, "crash")
    fake.upgrade("broken")
    c.call(4, "whoami")
    fake.upgrade("4")
    c.call(5, "whoami")
    c.send({"id": 6, "method": "subscriptions/listen",
            "params": {"notifications": {"toolsListChanged": True}}})
    c.send({"method": "notifications/cancelled", "params": {"requestId": 6}})
    assert c.hang_up() == 0
    assert fake.imports() == []


# --- the 2026-07-28 wire: no handshake, and a stream that never answers --------

def _listen(c: Client, rid) -> dict:
    c.send({"id": rid, "method": "subscriptions/listen",
            "params": {"notifications": {"toolsListChanged": True}}})
    return c.wait_for(lambda m: m.get("method") ==
                      "notifications/subscriptions/acknowledged")


def test_an_open_listen_stream_does_not_block_an_upgrade(fake):
    """It never answers, so counting it as in flight would mean never restarting.
    It carries on through the new server: re-sent under the same id, its second
    acknowledgement swallowed, and a tools change announced on it."""
    c = fake.start(modern=True)
    _listen(c, "L")
    old = c.call(1, "whoami")["result"]

    fake.upgrade("2")
    new = c.call(2, "whoami")["result"]

    assert new["version"] == "2"
    assert _lines_for(fake.log(), new["pid"])[:2] == [
        'got subscriptions/listen "L"', "got whoami 2"], (
        "the stream was not carried over, or no handshake should have been sent")
    assert len(c.notifications("notifications/subscriptions/acknowledged")) == 1
    changed = c.notifications("notifications/tools/list_changed")
    assert [m["params"]["_meta"]["io.modelcontextprotocol/subscriptionId"]
            for m in changed] == ["L"]
    assert [m for m in c.seen if m.get("id") == "L"] == [], (
        "the old server's 'stream ended' reached a client whose stream goes on")
    assert _lines_for(fake.log(), old["pid"])[-1] == "exit"
    assert c.hang_up() == 0


def test_a_listen_the_client_cancelled_is_not_revived(fake):
    c = fake.start(modern=True)
    _listen(c, "L")
    c.send({"method": "notifications/cancelled", "params": {"requestId": "L"}})
    c.call(1, "whoami")
    fake.upgrade("2")
    new = c.call(2, "whoami")["result"]
    assert "subscriptions/listen" not in " ".join(_lines_for(fake.log(), new["pid"]))
    assert c.notifications("notifications/tools/list_changed") == []
    assert c.hang_up() == 0


# --- the entry point ------------------------------------------------------------

def test_the_command_claude_runs_is_the_relay_and_opens_no_wiki(monkeypatch):
    """Rule 14: a wiki handle in the relay is one `db.file_move` cannot close,
    in a process that outlives every upgrade. So the decision comes first."""
    from jamgraf import db, mcp_server

    def no(*a, **k):
        raise AssertionError("the relay opened a wiki")

    monkeypatch.delenv(mcprelay.CHILD_ENV, raising=False)
    monkeypatch.setattr(db, "init_db", no)
    monkeypatch.setattr(db, "get_conn", no)
    monkeypatch.setattr(mcp_server.mcp, "run", no)
    monkeypatch.setattr(mcprelay, "main", lambda: 0)
    with pytest.raises(SystemExit) as stopped:
        mcp_server.main()
    assert stopped.value.code == 0


def test_the_child_serves_instead_of_relaying_again(monkeypatch):
    from jamgraf import accesslog, db, mcp_server

    ran = []
    monkeypatch.setenv(mcprelay.CHILD_ENV, "1")
    monkeypatch.setattr(db, "init_db", lambda: None)
    monkeypatch.setattr(accesslog, "setup", lambda: None)
    monkeypatch.setattr(mcp_server, "_install_access_log", lambda: None)
    monkeypatch.setattr(mcp_server.mcp, "run", lambda: ran.append("served"))
    monkeypatch.setattr(mcprelay, "main",
                        lambda: pytest.fail("a child started another relay"))
    mcp_server.main()
    assert ran == ["served"]


def test_a_bundle_restarts_its_own_executable_in_mcp_mode(monkeypatch):
    """The path, not the process: after the swap the same path is the new app.
    `JAMGRAF_MCP` is set because the bundle's binary is also the window."""
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", "/Applications/Jamgraf.app/Contents/MacOS/Jamgraf")
    assert mcprelay.child_argv() == ["/Applications/Jamgraf.app/Contents/MacOS/Jamgraf"]
    env = mcprelay.child_env()
    assert env["JAMGRAF_MCP_CHILD"] == "1" and env["JAMGRAF_MCP"] == "1"


def test_a_package_restarts_the_module(monkeypatch):
    monkeypatch.delattr(sys, "frozen", raising=False)
    assert mcprelay.child_argv() == [sys.executable, "-m", "jamgraf.mcp_server"]
    assert mcprelay.child_env()["JAMGRAF_MCP_CHILD"] == "1"


def test_the_child_variable_is_a_permanent_name():
    """Relays from this release will start children from every later one, and
    this is how they say "serve directly". Renamed, each would start a second
    relay instead of a server."""
    assert mcprelay.CHILD_ENV == "JAMGRAF_MCP_CHILD"


# --- what counts as "the code changed" -----------------------------------------

def test_a_package_fingerprint_follows_its_source_files(monkeypatch, tmp_path):
    pkg = tmp_path / "jamgraf"
    (pkg / "sub").mkdir(parents=True)
    (pkg / "__pycache__").mkdir()
    (pkg / "mcprelay.py").write_text("x")
    (pkg / "sub" / "mod.py").write_text("y")
    monkeypatch.delattr(sys, "frozen", raising=False)
    monkeypatch.setattr(mcprelay, "__file__", str(pkg / "mcprelay.py"))

    first = mcprelay.code_fingerprint()
    (pkg / "__pycache__" / "mod.cpython-312.pyc").write_bytes(b"compiled")
    (pkg / "notes.txt").write_text("not code")
    assert mcprelay.code_fingerprint() == first, (
        "bytecode or a non-code file counted as an upgrade")
    (pkg / "sub" / "mod.py").write_text("y2")
    assert mcprelay.code_fingerprint() != first


def test_a_bundle_fingerprint_follows_its_executable(monkeypatch, tmp_path):
    exe = tmp_path / "Jamgraf"
    exe.write_bytes(b"old")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(exe))
    first = mcprelay.code_fingerprint()

    exe.unlink()                      # mid-swap: can't tell, so not "changed"
    assert mcprelay.code_fingerprint() is None
    replacement = tmp_path / "new"
    replacement.write_bytes(b"new!")
    replacement.rename(exe)
    assert mcprelay.code_fingerprint() not in (None, first)


# --- the real server ------------------------------------------------------------

def _real_env(tmp_path) -> dict:
    data = tmp_path / "data"
    data.mkdir(exist_ok=True)
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("JAMGRAF_", "WAIKIKI_"))}
    env.update(PYTHONPATH=str(ROOT), JAMGRAF_DATA=str(data),
               JAMGRAF_WEB_URL="http://127.0.0.1:9", HF_HUB_OFFLINE="1")
    return env


def _real_handshake(c: Client) -> dict:
    r = c.call(0, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                 "clientInfo": {"name": "t", "version": "0"}},
               timeout=120)
    c.send({"method": "notifications/initialized"})
    return r


def _tool_names(c: Client, rid) -> set[str]:
    return {t["name"] for t in c.call(rid, "tools/list", timeout=120)["result"]["tools"]}


def test_the_real_command_runs_through_the_relay(tmp_path):
    """`python -m jamgraf.mcp_server`, as a checkout's Claude config says."""
    proc = subprocess.Popen([sys.executable, "-m", "jamgraf.mcp_server"],
                            env=_real_env(tmp_path), cwd=ROOT,
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    try:
        c = Client(proc)
        assert _real_handshake(c)["result"]["serverInfo"]["name"]
        assert "switch_wiki" in _tool_names(c, 1)
        assert c.hang_up(timeout=60) == 0
    finally:
        if proc.poll() is None:
            proc.kill()


def test_the_real_server_accepts_the_replayed_handshake(fake, tmp_path):
    """The fake's idea of a handshake is not the MCP library's. After an upgrade
    the real server must take the replay and answer as if nothing happened."""
    c = fake.start(child=[sys.executable, "-m", "jamgraf.mcp_server"],
                   extra_env=_real_env(tmp_path))
    _real_handshake(c)
    before = _tool_names(c, 1)

    fake.upgrade("2")
    after = _tool_names(c, 2)

    assert after == before and "switch_wiki" in after
    wikis = c.call(3, "tools/call", {"name": "list_wikis", "arguments": {}},
                   timeout=120)
    assert "result" in wikis, wikis
    assert len(c.notifications("notifications/tools/list_changed")) == 1
    assert c.hang_up(timeout=60) == 0


# --- the build's check on the bundle --------------------------------------------

def _smoke(*cmd: str) -> subprocess.CompletedProcess:
    from jamgraf import __version__
    return subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "mcp_smoke.py"), "--label", "test",
         "--expect-version", __version__, "--", *cmd],
        cwd=ROOT, capture_output=True, text=True, timeout=300,
        env={**os.environ, "PYTHONPATH": str(ROOT), "HF_HUB_OFFLINE": "1"})


def test_the_build_smoke_check_passes_a_server_behind_the_relay():
    """`build_macos.sh` runs this script on the bundle; here it runs on the
    checkout, so the script itself is known to work before a release needs it."""
    r = _smoke(sys.executable, "-m", "jamgraf.mcp_server")
    assert r.returncode == 0, r.stderr
    assert "behind the relay" in r.stdout


def test_the_build_smoke_check_fails_a_server_serving_directly():
    """A bundle whose MCP mode skipped the relay would ship the very gap the
    relay closes, and pass every other check. The smoke test must refuse it."""
    r = _smoke("/usr/bin/env", "JAMGRAF_MCP_CHILD=1",
               sys.executable, "-m", "jamgraf.mcp_server")
    assert r.returncode == 1
    assert "not behind the relay" in r.stderr
