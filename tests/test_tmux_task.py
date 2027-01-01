"""tmux_task tests — port of tools/test/tmux-task.smoke.js.

Dropped from the .js original: the esbuild/zod-serializer guard (the MCP SDK
builds its own schema) and the task.say() chat-message tests (no UI in MCP).
New: peek (absorbed from shell_peek), the no-workspace cwd rule (absolute or ~
only), and session names without the old _zoo_ prefix.
"""
from __future__ import annotations

import os
import subprocess
import time

from .conftest import unique

T = "tmux_task"


def call(home, **kw) -> str:
    from zoo_toolbox import tmux_task
    return tmux_task.run(**kw)


def read(home, name: str) -> str | None:
    p = home / "tmux" / name
    try:
        v = p.read_text().strip()
        return v or None
    except OSError:
        return None


def exists(home, name: str) -> bool:
    return (home / "tmux" / name).exists()


def sh(args: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(args, capture_output=True, text=True)


# 1. launch echo hi: quick task -> DONE directly, .done=0, log, registry
def test_launch_quick_done(home, poll_until):
    s = f"{unique()}"
    out = call(home, action="launch", session=s, command="echo hi", cwd=str(home))
    assert out.startswith(f"{s}: DONE")
    assert read(home, f"{s}.done") == "0"
    assert read(home, f"{s}.log") == "hi"
    reg = read(home, "tasks_registry.log") or ""
    assert f"| {s} |" in reg
    st = call(home, action="status", session=s)
    assert st.startswith(f"{s}: DONE") and "hi" in st


# 2. trailing # comment: the command runs in .cmd, the comment can't swallow the wrapper
def test_trailing_comment(home, poll_until):
    s = f"{unique()}"
    call(home, action="launch", session=s, command="echo hi  # trailing comment", cwd=str(home))
    poll_until(lambda: read(home, f"{s}.done") is not None)
    assert read(home, f"{s}.done") == "0"
    assert read(home, f"{s}.log") == "hi"


# 3. exit 3 -> FAILED, .failed contains 3
def test_exit_code_failed(home):
    s = f"{unique()}"
    out = call(home, action="launch", session=s, command="exit 3", cwd=str(home))
    assert out.startswith(f"{s}: FAILED (exit 3)")
    assert read(home, f"{s}.failed") == "3"


# 4. running task shows RUNNING with output
def test_running_status(home):
    s = f"{unique()}"
    call(home, action="launch", session=s, command="for i in 1 2 3; do echo $i; sleep 1; done", cwd=str(home))
    time.sleep(0.5)
    st = call(home, action="status", session=s)
    # mid-run: RUNNING with the output so far; after the loop: DONE with all of it
    assert ("RUNNING" in st and "1" in st) or st.startswith(f"{s}: DONE")
    if "RUNNING" in st:
        call(home, action="kill", session=s)


# 5. kill: sentinel + process tree really gone + relaunch ok
def test_kill_process_tree(home, poll_until):
    s = f"{unique()}"
    call(home, action="launch", session=s, command="trap '' TERM HUP; exec -a zookilltest sleep 120", cwd=str(home))
    poll_until(lambda: "RUNNING" in call(home, action="status", session=s))
    k = call(home, action="kill", session=s)
    assert k.startswith(f"{s}: KILLED")
    assert "session killed only" not in k
    assert read(home, f"{s}.killed") is not None
    assert call(home, action="status", session=s).startswith(f"{s}: KILLED")
    for _ in range(30):
        if "zookilltest" not in sh(["ps", "-eo", "args"]).stdout:
            break
        time.sleep(0.2)
    assert "zookilltest" not in sh(["ps", "-eo", "args"]).stdout
    # relaunch same name
    call(home, action="launch", session=s, command="echo relaunched", cwd=str(home))
    assert read(home, f"{s}.log") == "relaunched"


# 6. foreign RUNNING refused (names the host); a FINISHED remote task relaunches (B2)
def test_cross_host_guard(home, poll_until):
    s = f"{unique()}"
    (home / "tmux" / f"{s}.log").write_text("remote work\n")
    (home / "tmux" / f"{s}.host").write_text("otherbox\n")
    out = call(home, action="launch", session=s, command="echo again", cwd=str(home))
    assert out.startswith("Error:") and "otherbox" in out
    # B2: finished remote task (sentinel) must relaunch
    (home / "tmux" / f"{s}.done").write_text("0\n")
    out2 = call(home, action="launch", session=s, command="echo finished-remote-relaunch", cwd=str(home))
    assert out2.startswith(f"{s}: DONE") or out2.startswith("Launched")
    assert read(home, f"{s}.log") == "finished-remote-relaunch"


# 7. stale remote done (log >24h): not "running remote", relaunchable
def test_stale_remote_relaunches(home, poll_until):
    s = f"{unique()}"
    t = home / "tmux"
    (t / f"{s}.log").write_text("old\n")
    (t / f"{s}.done").write_text("0\n")
    (t / f"{s}.host").write_text("otherbox\n")
    old = time.time() - 3 * 86400
    for n in (f"{s}.log", f"{s}.done"):
        os.utime(t / n, (old, old))
    out = call(home, action="launch", session=s, command="echo re-run", cwd=str(home))
    assert out.startswith(f"{s}: DONE") or out.startswith("Launched")


# 8. bad cwd -> error, status unknown; 8b. ELOOP cwd -> clean Error, never a throw
def test_bad_cwd(home):
    s = f"{unique()}"
    out = call(home, action="launch", session=s, command="echo hi", cwd=str(home / "does-not-exist"))
    assert out.startswith("Error:") and "cwd" in out
    assert call(home, action="status", session=s).startswith(f"{s}: unknown")


def test_eloop_cwd(home):
    s = f"{unique()}"
    loop = home / "loop"
    os.symlink(str(loop), str(loop))
    out = call(home, action="launch", session=s, command="echo hi", cwd=str(loop))
    assert out.startswith("Error:") and "cwd" in out


# 9. huge log with \r progress: fast, small output, last state only
def test_big_log_tail(home, poll_until):
    s = f"{unique()}"
    home.joinpath("tmux", f"{s}.log").write_text(
        "A" * (50 * 1024 * 1024) + "\n"
        + "\r 42%|██  | 420/1000 [00:10<00:14]\r 43%|██▎ | 430/1000 [00:11<00:13]\n"
    )
    t0 = time.time()
    st = call(home, action="status", session=s)
    assert time.time() - t0 < 3
    assert len(st) < 9000
    assert "430/1000" in st and "420/1000" not in st


# 10. invalid session names rejected (charset [a-z0-9_-]: no traversal, no
# pattern matching, no uppercase); peek touches no file and takes any name.
def test_session_validation(home):
    assert call(home, action="status", session="a/../x").startswith("Error")
    assert call(home, action="kill", session="../../evil").startswith("Error")
    assert call(home, action="status", session="has.dot").startswith("Error")
    assert call(home, action="peek", session="a:1").startswith("Error")
    s = f"{unique()}_UPPER"
    sh(["tmux", "new-session", "-d", "-s", s, "echo hello-upper; sleep 60"])
    try:
        time.sleep(0.5)
        assert "hello-upper" in call(home, action="peek", session=s)
    finally:
        sh(["tmux", "kill-session", "-t", f"={s}"])


# 11. tmux names are host-wide: a session this project did not launch is never
# killed, reported as ours, or allowed to clobber a previous run's files
def test_foreign_session_untouched(home, monkeypatch, tmp_path):
    s = unique()
    sh(["tmux", "new-session", "-d", "-s", s, "sleep 120"])
    try:
        k = call(home, action="kill", session=s)
        assert k.startswith("Error") and "did not launch" in k
        assert sh(["tmux", "has-session", "-t", f"={s}"]).returncode == 0
        assert not exists(home, f"{s}.killed")
        assert "did not launch" in call(home, action="status", session=s)
        (home / "tmux" / f"{s}.log").write_text("previous run\n")
        (home / "tmux" / f"{s}.done").write_text("0\n")
        assert "did not launch" in call(home, action="launch", session=s, command="echo no", cwd=str(home))
        assert read(home, f"{s}.log") == "previous run" and read(home, f"{s}.done") == "0"
    finally:
        sh(["tmux", "kill-session", "-t", f"={s}"])


def test_other_projects_task_not_killed(home, monkeypatch, tmp_path):
    s = unique()
    other = tmp_path / "other dir" / "toolbox"  # a space: the path is quoted in the start command
    monkeypatch.setenv("ZOO_TOOLBOX_HOME", str(other))
    assert call(home, action="launch", session=s, command="sleep 120", cwd="/tmp").startswith("Launched")
    monkeypatch.setenv("ZOO_TOOLBOX_HOME", str(home))
    assert call(home, action="kill", session=s).startswith("Error")
    monkeypatch.setenv("ZOO_TOOLBOX_HOME", str(other))
    assert ": RUNNING" in call(home, action="status", session=s)
    assert call(home, action="kill", session=s).startswith(f"{s}: KILLED")


# 12. kill _a does not touch _ab (= exact match)
def test_exact_match_kill(home, poll_until):
    a, b = f"{unique()}", f"{unique()}b"
    call(home, action="launch", session=a, command="sleep 120", cwd=str(home))
    call(home, action="launch", session=b, command="sleep 120", cwd=str(home))
    poll_until(lambda: "RUNNING" in call(home, action="status", session=a))
    t0 = time.time()
    k = call(home, action="kill", session=a)
    assert k.startswith(f"{a}: KILLED")
    assert time.time() - t0 < 5
    assert "RUNNING" in call(home, action="status", session=b)
    call(home, action="kill", session=b)


# 13. duplicate launch while running refused
def test_duplicate_refused(home, poll_until):
    s = f"{unique()}"
    call(home, action="launch", session=s, command="tail -f /dev/null", cwd=str(home))
    poll_until(lambda: "RUNNING" in call(home, action="status", session=s))
    dup = call(home, action="launch", session=s, command="echo no", cwd=str(home))
    assert dup.startswith("Error:") and "already running" in dup
    call(home, action="kill", session=s)


# 14. syntax error: bash -n rejects before anything is written
def test_syntax_rejected(home):
    s = f"{unique()}"
    out = call(home, action="launch", session=s, command="if then fi", cwd=str(home))
    assert out.startswith("Error:") and "bash -n" in out
    assert not exists(home, f"{s}.sh")
    assert call(home, action="status", session=s).startswith(f"{s}: unknown")
    # a rejected relaunch leaves the previous run untouched
    s2 = f"{unique()}"
    call(home, action="launch", session=s2, command="echo first-run-ok", cwd=str(home))
    r = call(home, action="launch", session=s2, command="if true; then echo broken", cwd=str(home))
    assert r.startswith("Error") and "bash -n" in r
    assert call(home, action="status", session=s2).startswith(f"{s2}: DONE")
    assert read(home, f"{s2}.log") == "first-run-ok"


# 15. NEW rule: relative cwd is refused (the MCP server knows no workspace); ~ works
def test_cwd_rules(home):
    s = f"{unique()}"
    out = call(home, action="launch", session=s, command="echo hi", cwd="subdir")
    assert out.startswith("Error:") and "absolute" in out
    s2 = f"{unique()}"
    out2 = call(home, action="launch", session=s2, command="echo ok", cwd=os.path.expanduser("~"))
    assert out2.startswith(f"{s2}: DONE") or out2.startswith("Launched")
    if "RUNNING" in out2:
        call(home, action="kill", session=s2)


# 16. auto-cleanup: completed local >7d removed on launch; running/fresh survive
def test_auto_cleanup(home, poll_until):
    old_s, new_s = f"{unique()}", f"{unique()}"
    t = home / "tmux"
    (t / f"{old_s}.log").write_text("old\n")
    (t / f"{old_s}.done").write_text("0\n")
    (t / f"{old_s}.host").write_text(os.uname().nodename + "\n")
    old = time.time() - 8 * 86400
    for n in (f"{old_s}.log", f"{old_s}.done"):
        os.utime(t / n, (old, old))
    call(home, action="launch", session=new_s, command="echo trigger", cwd=str(home))
    assert not exists(home, f"{old_s}.log")
    assert exists(home, f"{new_s}.log")


# 17. B1: $(...) runs exactly once; the registry keeps the command verbatim
def test_b1_verbatim(home, poll_until):
    s = f"{unique()}"
    counter = home / "counter.txt"
    counter.write_text("")
    cmd = f"echo out $(echo ran >> {counter}) \"dq\" \\\\ bs"
    call(home, action="launch", session=s, command=cmd, cwd=str(home))
    assert len([l for l in counter.read_text().splitlines() if l.strip()]) == 1
    line = [l for l in (read(home, "tasks_registry.log") or "").splitlines() if f"| {s} |" in l][-1]
    assert f"$(echo ran >> {counter})" in line
    assert '"dq"' in line
    assert "\\\\ bs" in line


# 18. B3: runtime of a finished task is stable across status calls
def test_b3_runtime_stable(home):
    s = f"{unique()}"
    call(home, action="launch", session=s, command="echo b3", cwd=str(home))
    import re
    r1 = re.search(r"runtime=([^\]]+)\]", call(home, action="status", session=s)).group(1)
    r2 = re.search(r"runtime=([^\]]+)\]", call(home, action="status", session=s)).group(1)
    assert r1 == r2


# 19. B4: LOST reported, repeated status appends no registry line
def test_b4_lost(home):
    s = f"{unique()}"
    (home / "tmux" / f"{s}.log").write_text("died\n")
    st = call(home, action="status", session=s)
    call(home, action="status", session=s)
    call(home, action="status", session=s)
    assert st.startswith(f"{s}: LOST")
    reg_lines = [l for l in (read(home, "tasks_registry.log") or "").splitlines() if s in l]
    assert reg_lines == []


# 20. m2: a stray .failed next to .killed -> KILLED wins
def test_killed_precedence(home):
    s = f"{unique()}"
    t = home / "tmux"
    (t / f"{s}.log").write_text("x\n")
    (t / f"{s}.failed").write_text("143\n")
    (t / f"{s}.killed").write_text("2027-01-01 00:00:00 +1300 host\n")
    assert call(home, action="status", session=s).startswith(f"{s}: KILLED")


# 21. '!' survives (no history expansion); concurrent launches
def test_bang_and_concurrent(home, poll_until):
    s = f"{unique()}"
    call(home, action="launch", session=s, command="echo 'a!b'", cwd=str(home))
    assert read(home, f"{s}.log") == "a!b"
    for i in range(5):
        si = f"{unique()}"
        call(home, action="launch", session=si, command=f"echo cc{i}", cwd=str(home))
        assert read(home, f"{si}.log") == f"cc{i}"


# 22. m6: remote finished task survives local cleanup; rejected launch leaves no files
def test_m6_cleanup_scoped(home):
    sr, st2 = f"{unique()}", f"{unique()}"
    t = home / "tmux"
    (t / f"{sr}.log").write_text("old remote\n")
    (t / f"{sr}.done").write_text("0\n")
    (t / f"{sr}.host").write_text("otherbox\n")
    old = time.time() - 8 * 86400
    for n in (f"{sr}.log", f"{sr}.done", f"{sr}.host"):
        os.utime(t / n, (old, old))
    call(home, action="launch", session=st2, command="echo t", cwd=str(home))
    assert exists(home, f"{sr}.log")
    sf = f"{unique()}"
    call(home, action="launch", session=sf, command="if then fi", cwd=str(home))
    leftovers = [f.name for f in t.iterdir() if f.name.startswith(sf)]
    assert leftovers == []


# 23. list: the 15 most recent tasks
def test_list(home):
    s = f"{unique()}"
    call(home, action="launch", session=s, command="echo listed", cwd=str(home))
    out = call(home, action="list")
    assert s in out
    assert any(x in out for x in ("DONE", "FAILED", "KILLED", "RUNNING", "LOST"))


# 24. peek: last N lines of any session, including a foreign hand-opened shell
def test_peek(home, poll_until):
    call(home, action="launch", session=f"{unique()}", command="echo line1\necho line2\necho line3", cwd=str(home))
    sh(["tmux", "new-session", "-d", "-s", "user_shell_xyz", "bash -c 'echo manual-1; echo manual-2; sleep 120'"])
    try:
        # pane target needs the colon: '=name' is rejected by capture-pane
        poll_until(lambda: sh(["tmux", "capture-pane", "-p", "-t", "=user_shell_xyz:"]).stdout.find("manual-2") >= 0, timeout=10)
        out = call(home, action="peek", session="user_shell_xyz", lines=50)
        assert out.startswith("--- user_shell_xyz (last 50 lines) ---")
        assert "manual-2" in out
        # a non-running session -> Error
        assert call(home, action="peek", session="never_started_xyz").startswith("Error")
    finally:
        sh(["tmux", "kill-session", "-t", "=user_shell_xyz"])


# 25. registry timestamp is local time with a UTC offset
def test_registry_local_time(home):
    s = f"{unique()}"
    call(home, action="launch", session=s, command="echo t", cwd=str(home))
    last = (read(home, "tasks_registry.log") or "").splitlines()[-1]
    ts = last.split(" | ")[0]
    local = sh(["date", "+%F %H"]).stdout.strip()  # hour precision: immune to a minute rollover
    offset = sh(["date", "+%z"]).stdout.strip()
    assert ts.startswith(local)
    assert ts.endswith(" " + offset)


# 26. a later conversation can see what ran, where, why and when
def test_list_and_status_tell_the_story(home):
    s = unique()
    call(home, action="launch", session=s, command="echo one\necho two", cwd=str(home),
         note="baseline 基线; next: compare with r41")
    offset = sh(["date", "+%z"]).stdout.strip()
    line = next(l for l in call(home, action="list").splitlines() if s in l)
    for part in (f"cwd={home}", "cmd=echo one echo two", "note=baseline 基线; next: compare with r41", offset, "ended=2"):
        assert part in line
    st = call(home, action="status", session=s)
    assert "note: baseline 基线" in st and f"cwd: {home}" in st
    # relaunch without a note: the old one must not stick
    call(home, action="launch", session=s, command="echo three", cwd=str(home))
    assert "baseline" not in call(home, action="list")


def test_list_task_from_before_meta(home):
    s = unique()
    (home / "tmux" / f"{s}.log").write_text("old\n")
    (home / "tmux" / f"{s}.done").write_text("0\n")
    assert f"DONE | {s} |" in call(home, action="list")


def test_registry_file_is_not_a_task(home):
    call(home, action="launch", session=unique(), command="echo x", cwd=str(home))
    assert "LOST" not in call(home, action="list")
    assert "reserved" in call(home, action="launch", session="tasks_registry", command="echo x", cwd=str(home))
    assert read(home, "tasks_registry.log").count("echo x") == 1
