"""wait_for tests — port of tools/test/wait-for.smoke.js.

Dropped: progress-bar / chat-line tests (no UI in MCP), task.abort and
queuedMessages preemption (the server has no task context — and MCP calls
cannot be interrupted by user messages at all).
New: until_command, and the no-workspace relative-path rule (absolute or ~
only, per the MCP migration spec).
"""
from __future__ import annotations

import socket
import threading
import time

from zoo_toolbox import wait_for


def _free_port() -> int:
    sk = socket.socket()
    sk.bind(("127.0.0.1", 0))
    p = sk.getsockname()[1]
    sk.close()
    return p


# 1. pure timed wait is disabled
def test_no_condition_is_error(home):
    t0 = time.time()
    r = wait_for.run(seconds=2)
    assert r.startswith("Error: wait_for requires at least one condition")
    assert time.time() - t0 < 2


# 2. existing file -> immediate
def test_existing_file(home):
    f = home / "t2.txt"
    f.write_text("x\n")
    t0 = time.time()
    r = wait_for.run(seconds=10, until_file=[str(f)])
    assert r == f"wait_for: file after 0s (limit 10s) — {f}"
    assert time.time() - t0 < 2


# 3. file created by a background thread
def test_file_created(home):
    f = home / "t3.txt"
    threading.Timer(0.5, lambda: f.write_text("x\n")).start()
    r = wait_for.run(seconds=10, until_file=[str(f)])
    import re
    assert re.fullmatch(rf"wait_for: file after [0-3]s \(limit 10s\) — {re.escape(str(f))}", r)


# 4. several paths, the 2nd appears first
def test_second_path(home):
    a, b, c = home / "a", home / "b", home / "c"
    threading.Timer(0.5, lambda: b.write_text("x\n")).start()
    r = wait_for.run(seconds=10, until_file=[str(a), str(b), str(c)])
    import re
    assert re.fullmatch(rf"wait_for: file after [0-3]s \(limit 10s\) — {re.escape(str(b))}", r)


# 5. match appears later; 6. pre-existing match is immediate
def test_match(home):
    f = home / "t5.log"
    def write():
        f.write_text("starting\n")
        threading.Timer(0.5, lambda: f.write_text("starting\nREADY\n")).start()
    threading.Timer(0.3, write).start()
    r = wait_for.run(seconds=10, until_file=[str(f)], until_match="READY")
    import re
    assert re.fullmatch(rf'wait_for: match after [12]s \(limit 10s\) — {re.escape(str(f))}: "READY"', r)

    g = home / "t6.log"
    g.write_text("line1\nUvicorn running on http://0.0.0.0:8000\nline3\n")
    r2 = wait_for.run(seconds=10, until_file=[str(g)], until_match="Uvicorn")
    assert r2 == f'wait_for: match after 0s (limit 10s) — {g}: "Uvicorn running on http://0.0.0.0:8000"'


# 7. truncation then rewrite re-scanned
def test_truncation_rescan(home):
    f = home / "t7.log"
    f.write_text("junkjunkjunk\n")
    threading.Timer(0.4, lambda: f.write_text("truncated\n")).start()
    threading.Timer(0.9, lambda: f.write_text("truncated\nFINAL-OK here\n")).start()
    r = wait_for.run(seconds=15, until_file=[str(f)], until_match="FINAL-OK")
    import re
    assert re.fullmatch(rf'wait_for: match after [12]s \(limit 15s\) — {re.escape(str(f))}: "FINAL-OK here"', r)


# 8. port listening
def test_port(home):
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    port = server.getsockname()[1]
    r = wait_for.run(seconds=15, until_port=str(port))
    assert r == f"wait_for: port after 0s (limit 15s) — 127.0.0.1:{port}"
    server.close()


# 8b. host:port form
def test_port_host_form(home):
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    port = server.getsockname()[1]
    r = wait_for.run(seconds=10, until_port=f"localhost:{port}")
    assert r == f"wait_for: port after 0s (limit 10s) — localhost:{port}"
    server.close()
    assert wait_for.run(seconds=5, until_port="70000").startswith(
        'Error: until_port "70000" — port must be an integer 1..65535')
    assert wait_for.run(seconds=5, until_port="a:b:c").startswith(
        'Error: until_port "a:b:c"')


# 9. limit reached names the never-appeared paths
def test_limit_reached(home):
    missing = home / "never.txt"
    r = wait_for.run(seconds=2, until_file=[str(missing)])
    assert r == (
        f"wait_for: elapsed 2s (limit reached, no condition met) "
        f"— never appeared: {missing}; call wait_for again in small chunks to keep waiting"
    )


# 12. param errors
def test_param_errors(home):
    assert wait_for.run(seconds=5, until_match="x") == (
        "Error: until_match requires until_file (the files to search)")
    assert wait_for.run(seconds=5, until_file=[str(home / "x")],
                        until_match="([unclosed").startswith(
        "Error: until_match is not a valid regex")
    assert wait_for.run(seconds=0).startswith("Error")
    assert wait_for.run(seconds=601).startswith("Error")
    assert wait_for.run(seconds=600, until_file=[str(home)]).startswith("wait_for")


# 13. 4MB tail: matching line at the end of a 20MB file is found immediately
def test_big_file_tail(home):
    f = home / "big.log"
    f.write_text("A" * (20 * 1024 * 1024 - 40) + "\nBBB-READY tail\n")
    t0 = time.time()
    r = wait_for.run(seconds=10, until_file=[str(f)], until_match="BBB-READY")
    assert r.startswith("wait_for: match after 0s")
    assert time.time() - t0 < 2


# 19. relative path without a workspace -> immediate Error
def test_relative_path_rejected(home):
    t0 = time.time()
    r = wait_for.run(seconds=10, until_file=["rel.txt"])
    assert r.startswith("Error:") and "rel.txt" in r and "absolute" in r
    assert time.time() - t0 < 2


# 20. a directory with until_match -> Error; without it -> "exists"
def test_directory(home):
    d = home / "adir"
    d.mkdir()
    r = wait_for.run(seconds=10, until_file=[str(d)], until_match="x")
    assert r.startswith("Error:") and str(d) in r
    r2 = wait_for.run(seconds=5, until_file=[str(d)])
    assert r2 == f"wait_for: file after 0s (limit 5s) — {d}"


# 21b. in-place rewrite (same size) is re-scanned via mtime
def test_inplace_rewrite(home):
    f = home / "rew.log"
    f.write_text("no-match!!\n")
    threading.Timer(0.8, lambda: f.write_text("READY-OK!!\n")).start()
    r = wait_for.run(seconds=15, until_file=[str(f)], until_match="READY")
    assert "READY-OK!!" in r


# 22. rotation: renamed away, a new file with the match appears
def test_rotation(home):
    f = home / "rot.log"
    f.write_text("first run line\n")
    def rotate():
        import os
        os.rename(str(f), str(f) + ".prev")
    def newfile():
        f.write_text("second run: READY\n")
    threading.Timer(0.6, rotate).start()
    threading.Timer(1.3, newfile).start()
    t0 = time.time()
    r = wait_for.run(seconds=10, until_file=[str(f)], until_match="READY")
    assert "second run: READY" in r
    assert time.time() - t0 < 8


# 24. empty / None values are ignored
def test_nulls_ignored(home):
    f = home / "t24.txt"
    f.write_text("x\n")
    r = wait_for.run(seconds=3, until_file=[str(f)], until_match=None, until_port=None)
    assert r == f"wait_for: file after 0s (limit 3s) — {f}"
    r2 = wait_for.run(seconds=3, until_file=[str(f)], until_match="", until_port="")
    assert r2 == f"wait_for: file after 0s (limit 3s) — {f}"
    r3 = wait_for.run(seconds=1, until_file=[])
    assert r3.startswith("Error: wait_for requires at least one condition")


# 25. ~ expansion resolves to the real home (a non-existent file there is the
# clean negative: it must be reported as never-appeared, proving it was resolved
# to $HOME and not rejected as relative)
def test_tilde(home):
    import os
    r = wait_for.run(seconds=2, until_file=["~/definitely-not-a-real-file-ztb"])
    assert r.startswith("wait_for: elapsed 2s")
    assert os.path.expanduser("~") in r


# NEW. until_command: exit 0 = condition met (the GPU-free / pgrep recipe)
def test_until_command(home):
    # command alone is a valid condition set (the GPU-free / pgrep recipe)
    f = home / "cmd_flag"
    threading.Timer(0.6, lambda: f.write_text("1")).start()
    r = wait_for.run(seconds=10, until_command=f"test -f {f}")
    assert r.startswith("wait_for: command after")
    # failing command alone, bounded: returns elapsed
    r3 = wait_for.run(seconds=2, until_command=f"test -f {home / 'never-xyz'}")
    assert r3.startswith("wait_for: elapsed 2s")


def test_slow_command_respects_limit(home):
    import time
    from zoo_toolbox import wait_for
    t0 = time.time()
    out = wait_for.run(2, until_command="sleep 20; true")
    assert out.startswith("wait_for: elapsed")
    assert time.time() - t0 < 4


def test_command_timeout_kills_the_pipeline(home):
    import subprocess
    from zoo_toolbox import conditions
    assert not conditions.command_ok("sleep 77.123 | cat", timeout=0.5)
    assert subprocess.run(["pgrep", "-f", "^sleep 77.123"], capture_output=True).returncode != 0


def test_match_across_many_small_reads(home):
    from zoo_toolbox.conditions import ConditionSet
    f = home / "slow.log"
    f.write_text("")
    cs = ConditionSet.parse([str(f)], "READY", None, None)
    for part in ("RE", "A"):
        with open(f, "a") as fh:
            fh.write(part)
        assert cs.check() is None
    with open(f, "a") as fh:
        fh.write("DY\n")
    assert cs.check().kind == "match"


def test_integer_port(home):
    from zoo_toolbox.conditions import ConditionSet
    assert ConditionSet.parse(None, None, 8000, None).port == ("127.0.0.1", 8000)
