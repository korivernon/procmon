#!/usr/bin/python3
# ----------------------------------------------------------------------------
# Module     : procmon/process_manager.py
# Last updated: 2026-08-21 02:20 EDT
# Description: Actual process lifecycle management -- start, stop,
#              restart, and liveness checking.
#
#              THE CORE CORRECTNESS CONCERN, and why this file exists as
#              its own tested unit rather than being inlined into Flask
#              routes: a long-running monitor process needs to check
#              whether a PID it recorded earlier is STILL the same
#              process, not just whether SOME process with that number
#              currently exists. Operating systems reuse PIDs once a
#              process exits -- if this tool's own web server restarts
#              (a real, expected event, not an edge case) and later
#              checks a stored PID naively via just "does this PID
#              exist", a since-crashed process's PID could have been
#              reassigned by the OS to a completely unrelated process by
#              the time of the next check, producing a FALSE "still
#              running" result -- exactly the kind of silent lie a
#              process monitor must not produce. Fixed by also storing
#              and comparing the process's own start time (psutil's
#              create_time()) alongside the PID -- the combination of
#              (pid, create_time) is what's actually unique, not the PID
#              alone.
# ----------------------------------------------------------------------------

from __future__ import annotations

import logging
import os
import re
import shlex
import signal
import subprocess
import time
from datetime import datetime
from typing import Optional

import psutil

from procmon import ai_env
from procmon import machine

IS_WINDOWS = os.name == "nt"


def _popen_group_kwargs() -> dict:
    """Its own process group, so a stop reaches the whole tree a shell command starts."""
    if IS_WINDOWS:
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW}
    return {"start_new_session": True}


def _signal_tree(pid: int, force: bool = False) -> None:
    """SIGTERM (or SIGKILL) to the process group on Mac/Linux. Windows has no process-group signals, so the process
    and everything under it is terminated (terminate and kill are both TerminateProcess there). Raises
    ProcessLookupError when it's already gone, PermissionError when it can't be touched."""
    if not IS_WINDOWS:
        os.killpg(os.getpgid(pid), signal.SIGKILL if force else signal.SIGTERM)
        return
    try:
        root = psutil.Process(pid)
        family = root.children(recursive=True) + [root]
    except psutil.NoSuchProcess:
        raise ProcessLookupError(pid) from None
    except psutil.AccessDenied:
        raise PermissionError(pid) from None
    for p in family:
        try:
            p.kill() if force else p.terminate()
        except psutil.NoSuchProcess:
            pass
        except psutil.AccessDenied:
            raise PermissionError(p.pid) from None


def _shell_body(cmdline: list) -> Optional[str]:
    """The command text a shell wrapper is running ("sh -c X" / "cmd.exe /c X"), or None if this isn't one."""
    if len(cmdline) < 3:
        return None
    if not IS_WINDOWS:
        return cmdline[2] if cmdline[1] == "-c" else None
    if cmdline[1].lower() != "/c":
        return None
    body = " ".join(cmdline[2:])
    return body[1:-1] if len(body) >= 2 and body[0] == body[-1] == '"' else body

logger = logging.getLogger(__name__)

GRACEFUL_STOP_TIMEOUT_SECONDS = 10


# procmon's own identity with ahïa (its AHIA_ID_KEY, its ahïa AI key...) must never reach the apps it starts
# (12/10). procmon's app.py loads its .env into os.environ and every child got a copy, and an app's own
# load_dotenv() never overrides a variable that's already set -- so PomTrader, Helm and the other apps went to ahïa
# ID with procmon's key: "assert-redeem NO wrong app" for PomTrader's quotes and Claude Code via Helm, and apps
# linking to ahïa AI as procmon. A child keeps such a variable only when its own settings set it.
_IDENTITY = re.compile(r"^AHIA_[A-Z0-9_]*(KEY|SECRET|TOKEN)$")


def _own_env_path() -> str:
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")


def _child_base_env(env_vars: Optional[dict] = None) -> dict:
    """os.environ for a child, minus procmon's own ahïa keys (those whose value is the one in procmon's .env)."""
    env = dict(os.environ)
    try:
        from dotenv import dotenv_values
        mine = dotenv_values(_own_env_path())
    except Exception:   # no python-dotenv or no file: nothing of procmon's was loaded from one
        mine = {}
    for k, v in mine.items():
        if _IDENTITY.match(k) and v and env.get(k) == v and k not in (env_vars or {}):
            env.pop(k, None)
    return env

def _duplicate_marker(process_id: str) -> str:
    """
    A shell no-op prefix embedding process_id, prepended to a process's
    command before it's actually run. Exists purely so kill_duplicate_
    processes() can later find a still-running instance of THIS EXACT
    process definition precisely -- reading another process's environ()
    to tag it there instead was tried first and confirmed NOT to work
    unprivileged on macOS (returns empty even for a same-user child), so
    the marker has to live somewhere psutil CAN reliably read for any
    process -- its own argv, via cmdline().

    The leading ": <marker> ;" also has a second, required effect: it
    forces the shell to actually stay alive as a wrapper around the
    real command rather than exec-replacing itself with it (which shells
    do for a single simple command with nothing else in the script --
    confirmed directly, not assumed). Losing the wrapper would lose the
    marker along with it, since an exec-replaced process's argv becomes
    the target command's own, with no room left for the marker at all.
    """
    if IS_WINDOWS:      # cmd.exe has no ":" no-op; setting a variable first does the same job and keeps cmd as wrapper
        return f"set PROCMON_ID_{process_id}=1&&"
    return f": PROCMON_ID_{process_id} ;"


def start_process(command: str, working_dir: Optional[str], env_vars: dict, log_path: str,
                   process_id: str) -> tuple[int, str]:
    """
    Spawns the given shell command, redirecting stdout+stderr to
    log_path (appended, not truncated -- restarting a process shouldn't
    silently discard its prior history). Returns (pid, create_time_str)
    -- both are needed together for correct liveness checks later, see
    module docstring.

    For PERPETUAL/long-running processes only -- treats an immediate
    exit as suspicious and raises, since a daemon quitting right away
    signals something's actually broken (missing dependency, bad
    config, etc.). For scheduled/one-shot commands, where running
    briefly and exiting cleanly is the entire point, use run_one_shot()
    instead -- it's also the only race-free way to capture a fast
    command's real exit code; see its own docstring for the confirmed
    race this function alone doesn't protect against.

    Uses shell=True deliberately -- commands are expected to be full
    shell command lines (e.g. "POMTRADER_ENV=dev python3 -m
    pomtrader.execution.scheduler"), not a pre-split argv list, matching
    how a person would naturally type this into the UI. This does mean
    a process definition IS an arbitrary shell command with all the
    trust implications that carries -- see app.py's own auth layer,
    this tool assumes whoever can reach it is already trusted to run
    arbitrary commands on this machine, the same trust level as having
    a terminal open on it.

    process_id is procmon's own DB id for this process definition --
    embedded (via _duplicate_marker) as a harmless leading no-op in the
    actual command run, purely so a LATER call to kill_duplicate_
    processes(process_id) can recognize and clean up THIS specific
    still-running instance if this process definition gets started
    again while an old instance is unexpectedly still alive (e.g.
    procmon itself restarted and lost track of it). ":" is a shell
    builtin that does nothing and produces no output, so this doesn't
    change what the command actually does or logs.
    """
    log_path = log_path or os.path.join(machine.log_dir(), f"{process_id or 'process'}.log")   # a row made by hand
    log_dir = os.path.dirname(log_path)
    if log_dir:
        os.makedirs(log_dir, exist_ok=True)

    # Stored commands say {root} / {python}; this machine's paths go in here (machine.py), and the process is told
    # this machine's database address and role.
    command, working_dir = machine.expand(command), machine.expand(working_dir)

    full_env = _child_base_env(env_vars)
    full_env.update(env_vars or {})
    full_env.update(machine.env_for(command, working_dir, env_vars))
    full_env.update(ai_env.env_for(process_id, env_vars))

    wrapped_command = f"{_duplicate_marker(process_id)} {command}"

    log_file = open(log_path, "a")
    try:
        proc = subprocess.Popen(
            wrapped_command,
            shell=True,
            cwd=working_dir or None,
            env=full_env,
            stdout=log_file,
            stderr=log_file,
            stdin=subprocess.DEVNULL,
            **_popen_group_kwargs(),  # own process group -- lets stop_process() signal the whole
                                        # group, not just the immediate shell, so a command like
                                        # "python3 foo.py" spawned via shell=True gets properly
                                        # signalled even though the shell itself is the direct child
        )
    finally:
        log_file.close()  # the child inherited its own fd to this file; the parent's own
                              # handle isn't needed after Popen returns

    # A brief pause + liveness check catches the common "command doesn't
    # exist" / immediate-crash case right away, rather than reporting a
    # fake success and only discovering the failure on the next status
    # poll. Not a guarantee the process will stay up -- just catches the
    # most common, immediate failure mode directly.
    time.sleep(0.3)
    if proc.poll() is not None:
        raise RuntimeError(
            f"process exited immediately (exit code {proc.returncode}) -- check the command is correct. "
            f"See {log_path} for whatever output it produced before exiting."
        )

    try:
        create_time = psutil.Process(proc.pid).create_time()
    except psutil.NoSuchProcess:
        raise RuntimeError("process could not be found immediately after starting -- it likely exited "
                            "in the brief window between the poll() check above and this line")

    return proc.pid, str(create_time)


def _iter_procs_with_cmdline():
    """Yields (psutil.Process, cmdline) for every readable process. Walks
    psutil.pids() instead of psutil.process_iter(["cmdline"]) because the
    latter computes cmdline inside the iterator itself, where a raw
    OSError from sysctl(KERN_PROCARGS2) -- which macOS raises for a
    process caught mid-exec, i.e. constantly during the boot-time launch
    storm -- escapes every try/except the callers can write, aborting the
    whole scan (confirmed in procmon's own log: "reconcile tick failed"
    on exactly this OSError). Here an unreadable process is just skipped."""
    for pid in psutil.pids():
        try:
            proc = psutil.Process(pid)
            cmdline = proc.cmdline()
        except (psutil.Error, OSError):
            continue
        yield proc, cmdline


def kill_duplicate_processes(process_id: str, exclude_pid: Optional[int] = None) -> list[int]:
    """
    Finds and force-kills any OS process previously started (via
    start_process, below) for this exact process_id that's still
    running -- meant to be called right BEFORE start_process() spawns a
    new instance of it, so an old instance left running after procmon
    itself lost track of it (e.g. across a procmon restart, which
    forgets in-memory/DB-row state but doesn't touch already-running
    child processes) doesn't end up duplicated alongside the new one
    about to be spawned.

    Matching is via the marker start_process() embeds in the process's
    own argv (_duplicate_marker/cmdline()), NOT by comparing raw command
    text -- an earlier version of this function matched by command text
    and was confirmed, by direct testing, to have a real false-positive
    risk: a compound command's internal step (e.g. the "sleep 30" part
    of "sleep 30 && echo done") can produce a process whose own argv is
    indistinguishable from an unrelated simple "sleep 30" command. The
    marker's per-process_id uniqueness avoids that entirely -- this can
    only ever match a process procmon itself started for this specific
    process definition, never an unrelated one, and never one started
    outside procmon at all (which is a deliberate, safer scope: catching
    procmon's own orphaned instances, not guessing at arbitrary
    processes on the system that merely look similar).

    Returns the pids actually killed, purely for logging -- callers
    don't need to do anything else with them.
    """
    marker = _duplicate_marker(process_id)
    own_pid = os.getpid()
    killed = []
    for proc, cmdline in _iter_procs_with_cmdline():
        if proc.pid in (exclude_pid, own_pid):
            continue

        body = _shell_body(cmdline)
        if body is None or not body.startswith(marker):
            continue

        try:
            _signal_tree(proc.pid)
            killed.append(proc.pid)
        except (ProcessLookupError, PermissionError):
            continue

    if killed:
        time.sleep(0.3)
        for pid in killed:
            try:
                if psutil.pid_exists(pid) and psutil.Process(pid).status() != psutil.STATUS_ZOMBIE:
                    _signal_tree(pid, force=True)
            except (ProcessLookupError, PermissionError, psutil.NoSuchProcess):
                pass
    return killed


def is_actually_running(pid: Optional[int], expected_create_time: Optional[str]) -> bool:
    """
    True only if a process with this exact PID exists, is NOT a zombie,
    AND its own create_time matches what was recorded when we started
    it.

    Both checks are real, confirmed necessities, not defensive
    over-engineering -- verified directly against an actual subprocess:
    a terminated-but-unreaped process is a ZOMBIE, which still exists as
    a process-table entry (psutil.Process(pid) succeeds, no
    NoSuchProcess raised) even though it is no longer running anything
    at all. Checking existence alone produced a confirmed false
    "still running" positive in testing. create_time is separately
    needed to guard against PID reuse across a genuinely different
    process once the original is actually gone (see module docstring).
    A small float tolerance is used for the create_time comparison
    since psutil's own value can have tiny floating-point
    representation differences across platforms/reads of the same
    underlying kernel timestamp.
    """
    if pid is None or not expected_create_time:
        return False
    try:
        proc = psutil.Process(pid)
        if proc.status() == psutil.STATUS_ZOMBIE:
            return False
    except psutil.NoSuchProcess:
        return False
    try:
        actual_create_time = proc.create_time()
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return False
    return abs(actual_create_time - float(expected_create_time)) < 1.0


def find_running_instance(command: str, exclude_pid: Optional[int] = None) -> Optional[tuple[int, str]]:
    """
    Looks for an OS process that's already actually running this exact
    command, even though procmon's own stored (pid, create_time) for it
    is missing or stale -- used to ADOPT a process that's alive but not
    currently tracked (started manually outside procmon entirely, or
    left running from a previous procmon session whose in-memory
    tracking is gone) rather than either leaving status incorrectly red
    or spawning a genuine duplicate alongside it next time someone hits
    Start.

    Matches directly on the command's own argv (NOT the process_id
    marker kill_duplicate_processes() looks for) -- adoption is
    non-destructive, it only ever records a pid, never signals
    anything, so the small false-positive risk of a plain command-text
    match (confirmed real for kill_duplicate_processes, see its own
    docstring) is an acceptable trade here, unlike for that function.
    Checks both shapes shell=True can produce: the shell-wrapper form
    (argv == [shell, "-c", command]) or the exec-replaced form (argv ==
    the command's own split argv) -- see start_process()'s docstring
    for why shell=True can produce either.

    A process procmon itself started (marker-prefixed, see
    _duplicate_marker) deliberately does NOT match either shape here --
    its argv is "sh -c : PROCMON_ID_... ; command", not a plain match.
    That's intentional, not a gap: an orphaned procmon-started instance
    is already handled correctly by kill_duplicate_processes() at the
    next start (killed, then replaced by a fresh instance) -- adopting
    a possibly-stale old instance instead would be a worse outcome than
    that already-correct path.

    Returns (pid, create_time_str) of the first live match found, or
    None.
    """
    command = machine.expand(command)
    try:
        target_argv = shlex.split(command, posix=not IS_WINDOWS)
    except ValueError:
        target_argv = None  # unbalanced quotes etc -- exec-replaced form just won't match;
                                # the shell-wrapper form (an exact string compare) still can

    own_pid = os.getpid()
    for proc, cmdline in _iter_procs_with_cmdline():
        if proc.pid in (exclude_pid, own_pid):
            continue
        try:
            if proc.status() == psutil.STATUS_ZOMBIE:
                continue
        except (psutil.Error, OSError):
            continue

        is_shell_wrapper = _shell_body(cmdline) == command
        is_exec_replaced = target_argv is not None and cmdline == target_argv
        if not (is_shell_wrapper or is_exec_replaced):
            continue

        try:
            create_time = proc.create_time()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
        return proc.pid, str(create_time)
    return None


def stop_process(pid: Optional[int], expected_create_time: Optional[str], reap: bool = True) -> bool:
    """
    Graceful SIGTERM first, escalating to SIGKILL only if it doesn't
    exit within GRACEFUL_STOP_TIMEOUT_SECONDS -- signals the whole
    process GROUP (negative pid), not just the recorded PID alone,
    since start_process() launches with start_new_session=True
    specifically so this works correctly for a shell=True command
    where the recorded PID is the shell, not necessarily the real
    long-running child.

    reap=True (the default) is correct for a perpetual process, where
    nothing else is waiting on this pid -- stop_process itself must
    reap it, or it lingers as a zombie. reap=False is REQUIRED when
    stopping a scheduled process's in-progress run: confirmed directly,
    not theorized, that a SEPARATE thread's own run_one_shot() call is
    already blocked inside its own process.wait() for this exact pid --
    reaping here too creates a genuine race for who consumes the real
    OS-level exit status first. Losing that race silently corrupts the
    exit code (observed 0 instead of the real, signal-based negative
    value in testing) rather than raising an obvious error, which made
    this a real, confirmed bug -- not a hypothetical one -- caught by
    actually running the scenario and checking the recorded exit code,
    not by reasoning about it in the abstract.

    Returns True if the process is confirmed gone by the end of this
    call, False if it's still alive despite SIGKILL (a real, if rare,
    possible outcome -- e.g. a process stuck in uninterruptible I/O
    wait -- surfaced honestly rather than claimed as a success it
    wasn't).
    """
    if not is_actually_running(pid, expected_create_time):
        return True  # already gone -- nothing to do, and this is success, not failure

    try:
        _signal_tree(pid)
    except ProcessLookupError:
        return True
    except PermissionError:
        logger.warning("stop_process(%s): permission denied sending SIGTERM", pid)
        return False

    deadline = time.time() + GRACEFUL_STOP_TIMEOUT_SECONDS
    while time.time() < deadline:
        if not is_actually_running(pid, expected_create_time):
            if reap:
                _reap_if_ours(pid)
            return True
        time.sleep(0.2)

    logger.warning("stop_process(%s): did not exit within %ss of SIGTERM, escalating to SIGKILL",
                    pid, GRACEFUL_STOP_TIMEOUT_SECONDS)
    try:
        _signal_tree(pid, force=True)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False

    time.sleep(0.5)
    still_running = is_actually_running(pid, expected_create_time)
    if not still_running and reap:
        _reap_if_ours(pid)
    return not still_running


def _reap_if_ours(pid: int) -> None:
    """
    Best-effort: if this process is the actual OS-level parent of pid
    (true within the same monitor session that spawned it), reaping it
    here avoids it lingering as a zombie until something else reaps it.
    Harmless no-op if we're not the parent (e.g. after the monitor
    itself has restarted since this process was started) -- ECHILD is
    expected and swallowed in that case, not an error worth surfacing.
    """
    if IS_WINDOWS:
        return          # no zombies on Windows
    try:
        os.waitpid(pid, os.WNOHANG)
    except ChildProcessError:
        pass


def wait_for_exit(pid: int, timeout: Optional[float] = None) -> Optional[int]:
    """
    Blocks until the process exits, returning its REAL exit code.

    KNOWN, CONFIRMED LIMITATION: for a command that exits fast enough,
    there's a genuine race between this process starting and this
    function's own first psutil lookup -- if the process has already
    exited AND been reaped by the time this runs, the real exit code is
    permanently unrecoverable (the OS discards it once reaped), and
    this returns None rather than a fabricated guess. Confirmed this
    directly, not theorized -- a plain "exit 0" command reliably hit
    this race in testing. run_one_shot() below is the actual fix for
    the scheduled/one-shot use case -- it never lets go of the original
    Popen object, so its own .wait() is race-free by construction. This
    function is kept for checking on a process this code did NOT
    itself just start (e.g. an already-running perpetual process), where
    that race doesn't apply the same way.
    """
    try:
        proc = psutil.Process(pid)
        return proc.wait(timeout=timeout)
    except psutil.NoSuchProcess:
        return None
    except psutil.TimeoutExpired:
        return None


def run_one_shot(command: str, working_dir: Optional[str], env_vars: dict, log_path: str,
                  on_started=None, process_id: Optional[str] = None) -> int:
    """
    THE actual, race-free way to run a scheduled/one-shot command and
    get its real exit code -- built specifically to fix a confirmed
    race in the alternative approach (start_process() + a separate,
    later wait_for_exit(pid) call): for a fast-exiting command, the
    process can exit AND be reaped before a second, separate psutil
    lookup ever gets a chance to see it, permanently losing the real
    exit code. This function never lets go of the original Popen
    object -- its own .wait() is correct by construction regardless of
    how fast the command exits, since Popen tracks this internally
    without needing a second process-table lookup at all.

    on_started(pid, create_time_str), if given, is called immediately
    after the process starts, BEFORE waiting for it to finish -- lets a
    caller (the scheduler in app.py) record the pid so status correctly
    shows "green, mid-run" for a scheduled job that takes a while,
    without needing a second start_process()-style call that would
    reintroduce the exact race this function exists to avoid.
    """
    log_path = log_path or os.path.join(machine.log_dir(), f"{process_id or 'process'}.log")   # a row made by hand
    log_dir = os.path.dirname(log_path)
    if log_dir:
        os.makedirs(log_dir, exist_ok=True)

    # Stored commands say {root} / {python}; this machine's paths go in here (machine.py), and the process is told
    # this machine's database address and role.
    command, working_dir = machine.expand(command), machine.expand(working_dir)

    full_env = _child_base_env(env_vars)
    full_env.update(env_vars or {})
    full_env.update(machine.env_for(command, working_dir, env_vars))
    full_env.update(ai_env.env_for(process_id, env_vars))

    log_file = open(log_path, "a")
    try:
        proc = subprocess.Popen(
            command, shell=True, cwd=working_dir or None, env=full_env,
            stdout=log_file, stderr=log_file, stdin=subprocess.DEVNULL,
            **_popen_group_kwargs(),
        )
    finally:
        log_file.close()

    if on_started is not None:
        try:
            create_time = str(psutil.Process(proc.pid).create_time())
        except psutil.NoSuchProcess:
            create_time = "0"  # already finished by the time we could look -- fine, on_started
                                  # is only used for "currently running" status display, and
                                  # wait() below still correctly gets the real exit code regardless
        on_started(proc.pid, create_time)

    return proc.wait()


def compute_process_status(run_mode: str, desired_state: str, pid: Optional[int],
                            expected_create_time: Optional[str], last_exit_code: Optional[int]) -> str:
    """
    Two genuinely different rules depending on run_mode -- confirmed
    this distinction is necessary, not just a style preference: a
    scheduled process is EXPECTED to be not-currently-running between
    its scheduled times, which is the normal, healthy state, not a
    problem. Reusing the perpetual rule (green only while alive) would
    incorrectly show red for a scheduled job simply waiting for its
    next run.

    perpetual: unchanged from before -- green iff desired to be
    running AND actually, verifiably alive right now, red otherwise.

    scheduled: NEVER red -- confirmed explicit, per direct request. A
    scheduled job's normal, expected state is "not currently running,
    waiting for its next scheduled time" -- that's not a failure state
    the way a crashed perpetual daemon is, so it shouldn't share red's
    "something is actively wrong" meaning. green if currently mid-run
    OR the last completed run exited 0. amber otherwise -- covers both
    "last run failed" and "never run yet at all", since neither is a
    hard, confirmed problem the way a crash is: a failed scheduled run
    might just need to wait for its next attempt, and "never run yet"
    is genuinely unproven, not confirmed broken.
    """
    if run_mode == "scheduled":
        currently_running = desired_state == "running" and is_actually_running(pid, expected_create_time)
        if currently_running:
            return "green"
        return "green" if last_exit_code == 0 else "amber"

    if desired_state == "running" and is_actually_running(pid, expected_create_time):
        return "green"
    return "red"


def compute_project_status(process_statuses: list[str]) -> str:
    """
    green: every process green, OR a mix of green and amber with no red
    at all -- amber alone (a scheduled job that hasn't proven itself yet,
    or is simply idle between runs) isn't a real problem, so it
    shouldn't drag an otherwise-healthy project down to a warning
    color. red: every process red (or no processes at all -- an empty
    project has nothing green to report). amber: red is present
    alongside anything else (not ALL red) -- red is what actually
    signals a real problem here, e.g. a green process running fine
    next to a crashed one.

    An all-amber project (no green, no red at all -- e.g. every
    scheduled job present has simply never run yet) deliberately stays
    amber rather than being promoted to green: nothing here has
    actually proven itself working, so "everything's fine" would be
    overstating it. Only promoted to green when there's at least one
    confirmed-green process alongside the amber ones.
    """
    if not process_statuses:
        return "red"
    if all(s == "green" for s in process_statuses):
        return "green"
    if all(s == "red" for s in process_statuses):
        return "red"

    has_red = any(s == "red" for s in process_statuses)
    has_green = any(s == "green" for s in process_statuses)
    if not has_red and has_green:
        return "green"
    return "amber"


def clear_log(log_path: Optional[str]) -> int:
    """
    Manually reclaims disk space by truncating a process's captured log to
    zero -- the deliberate, on-demand counterpart to rotate_log_if_needed's
    automatic cap. Same truncate-in-place safety reasoning applies (see that
    function's own docstring): the monitored child, if still running, holds
    an O_APPEND fd to this exact file, so truncating it live is safe -- the
    next write atomically seeks to the new (zero) end of file, no rename,
    no restart needed, nothing lost mid-write.

    Also removes the ".1" rotated-tail file alongside it, if one exists --
    a user asking to "clear logs to reclaim space" means all of it, not
    just the live file while an old rotated copy quietly keeps the space
    it was already holding.

    Returns the number of bytes actually freed (0 if there was nothing to
    clear, e.g. no log file yet).
    """
    freed = 0
    if log_path and os.path.exists(log_path):
        try:
            freed += os.path.getsize(log_path)
            with open(log_path, "r+b") as f:
                f.truncate(0)
        except OSError as e:
            logger.warning("clear_log failed for %s: %s", log_path, e)

    rotated_path = f"{log_path}.1" if log_path else None
    if rotated_path and os.path.exists(rotated_path):
        try:
            freed += os.path.getsize(rotated_path)
            os.remove(rotated_path)
        except OSError as e:
            logger.warning("clear_log failed removing %s: %s", rotated_path, e)

    return freed


def rotate_log_if_needed(log_path: str, max_bytes: int = 50 * 1024 * 1024,
                          keep_bytes: int = 5 * 1024 * 1024) -> bool:
    """
    In-place capped rotation for a process's captured stdout/stderr log.
    When the file exceeds max_bytes, the last keep_bytes are preserved
    to "<log_path>.1" (overwriting any previous rotation) and the live
    file is truncated to zero. Returns True if a rotation happened.

    Why truncate-in-place instead of the classic rename-and-reopen:
    the monitored child process holds an already-open fd to this exact
    file, opened in APPEND mode by start_process()/run_one_shot() --
    renaming would leave the child writing to the renamed file forever,
    growing it unbounded exactly as before. Truncating the file the
    child already has open is safe *specifically because* the fd is
    O_APPEND: every subsequent write atomically seeks to the (now
    reset) end of file, so nothing is lost and no sparse gap forms.

    This exists because it was a real incident, not hygiene: one
    process's captured log grew to 1.3 GB unrotated and helped push
    the disk to 98% full -- and a full disk takes down Postgres and
    every monitored app at once, the exact cascade a process monitor
    is supposed to prevent.
    """
    try:
        if not os.path.exists(log_path) or os.path.getsize(log_path) <= max_bytes:
            return False
        with open(log_path, "rb") as f:
            f.seek(-keep_bytes, os.SEEK_END)
            tail = f.read()
        with open(log_path + ".1", "wb") as f:
            f.write(tail)
        with open(log_path, "r+b") as f:
            f.truncate(0)
        logger.info("rotated %s (kept last %d bytes in %s.1)", log_path, keep_bytes, log_path)
        return True
    except OSError as e:
        logger.warning("log rotation failed for %s: %s", log_path, e)
        return False


def tail_log(log_path: str, lines: int = 200) -> str:
    """
    Reads the last N lines of a log file efficiently -- reads from the
    end in chunks rather than loading a potentially large file entirely
    into memory just to keep its tail.
    """
    if not os.path.exists(log_path):
        return "(no log file yet)"

    chunk_size = 8192
    with open(log_path, "rb") as f:
        f.seek(0, os.SEEK_END)
        file_size = f.tell()
        blocks = []
        lines_found = 0
        position = file_size
        while position > 0 and lines_found <= lines:
            read_size = min(chunk_size, position)
            position -= read_size
            f.seek(position)
            chunk = f.read(read_size)
            blocks.append(chunk)
            lines_found += chunk.count(b"\n")
        content = b"".join(reversed(blocks))
    text = content.decode("utf-8", errors="replace")
    return "\n".join(text.splitlines()[-lines:])