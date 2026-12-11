#!/usr/bin/env python3
"""Start a Jamgraf MCP command the way Claude does and prove it serves.

    mcp_smoke.py --label NAME --env-prefix JAMGRAF_ --expect-version 1.3.0 -- CMD...

Used by `build_macos.sh` on the built bundle, because the bundled path is the
one the test suite cannot reach: there the relay restarts *its own executable*
as the server (`jamgraf/mcprelay.py`), and only a real bundle can show that
works. Checks four things — the handshake answers with the expected version,
`tools/list` names `switch_wiki`, the relay reports starting a server in a
process of its own (it is in front, not serving directly), and hanging up
leaves nothing running.

Standard library only: it runs before anything is installed, on the build
machine's own python3.
"""
from __future__ import annotations

import argparse
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time


RELAY_LINE = re.compile(r"jamgraf mcp relay: started the server \(pid (\d+)\)")


def alive(pid: int) -> bool:
    """Whether process `pid` is still running.

    `os.kill(pid, 0)` is the POSIX probe and means something else on Windows,
    where signal 0 is CTRL_C_EVENT and the call fails with WinError 87 — so
    there it asks the process's exit code instead.
    """
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        k32.GetExitCodeProcess.argtypes = (wintypes.HANDLE,
                                           ctypes.POINTER(wintypes.DWORD))
        k32.CloseHandle.argtypes = (wintypes.HANDLE,)
        handle = k32.OpenProcess(0x1000, False, pid)   # QUERY_LIMITED_INFORMATION
        if not handle:
            return ctypes.get_last_error() == 5        # access denied: it exists
        try:
            code = wintypes.DWORD()
            if not k32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return True
            return code.value == 259                   # STILL_ACTIVE
        finally:
            k32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--label", required=True)
    ap.add_argument("--env-prefix", default="JAMGRAF_")
    ap.add_argument("--expect-version")
    ap.add_argument("--timeout", type=float, default=180)
    ap.add_argument("cmd", nargs=argparse.REMAINDER)
    args = ap.parse_args()
    cmd = args.cmd[1:] if args.cmd[:1] == ["--"] else args.cmd
    pfx = args.env_prefix

    def fail(why: str) -> int:
        print(f"ERROR: MCP smoke test ({args.label}): {why}", file=sys.stderr)
        print("--- its stderr ---", file=sys.stderr)
        print("".join(log[-30:]), file=sys.stderr)
        return 1

    data = tempfile.mkdtemp(prefix="jamgraf-mcp-smoke-")
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("JAMGRAF_", "WAIKIKI_"))}
    env.update({f"{pfx}MCP": "1", f"{pfx}DATA": data,
                f"{pfx}WEB_URL": "http://127.0.0.1:9"})
    proc = subprocess.Popen(cmd, env=env, stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    lines: queue.Queue = queue.Queue()
    log: list[str] = []

    def drain():
        for raw in iter(proc.stderr.readline, b""):
            log.append(raw.decode(errors="replace"))

    threading.Thread(target=drain, daemon=True).start()

    def read():
        for line in iter(proc.stdout.readline, b""):
            try:
                lines.put(json.loads(line))
            except ValueError:
                lines.put({"_garbage": line.decode(errors="replace")})
        lines.put(None)

    threading.Thread(target=read, daemon=True).start()

    def send(msg):
        proc.stdin.write((json.dumps({"jsonrpc": "2.0", **msg}) + "\n").encode())
        proc.stdin.flush()

    def reply(rid):
        deadline = time.monotonic() + args.timeout
        while time.monotonic() < deadline:
            try:
                msg = lines.get(timeout=1)
            except queue.Empty:
                continue
            if msg is None:
                return None
            if "_garbage" in msg:
                raise RuntimeError(f"non-JSON on stdout: {msg['_garbage']!r}")
            if msg.get("id") == rid and "method" not in msg:
                return msg
        return None

    try:
        print(f"==> MCP smoke test ({args.label})")
        send({"id": 1, "method": "initialize",
              "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                         "clientInfo": {"name": "mcp-smoke", "version": "0"}}})
        init = reply(1)
        if not init or "result" not in init:
            return fail(f"no answer to initialize ({init})")
        version = init["result"].get("serverInfo", {}).get("version")
        if args.expect_version and version != args.expect_version:
            return fail(f"serves version {version}, not {args.expect_version}")
        send({"method": "notifications/initialized"})
        send({"id": 2, "method": "tools/list", "params": {}})
        tools = reply(2)
        names = {t["name"] for t in (tools or {}).get("result", {}).get("tools", [])}
        if "switch_wiki" not in names:
            return fail(f"tools/list did not name switch_wiki ({tools})")
        kids = [int(m.group(1)) for m in map(RELAY_LINE.search, log) if m]
        if not kids or proc.pid in kids:
            return fail("the server is not behind the relay (no child process), "
                        "so an upgrade would leave Claude on the old code")
        proc.stdin.close()
        try:
            proc.wait(60)
        except subprocess.TimeoutExpired:
            return fail("did not exit when its client hung up")
        for _ in range(40):
            if not any(alive(k) for k in kids):
                break
            time.sleep(0.25)
        else:
            return fail(f"left the server running after hanging up ({kids})")
        print(f"==> MCP smoke test passed ({args.label}, version {version}, "
              f"{len(names)} tools, behind the relay)")
        return 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        shutil.rmtree(data, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
