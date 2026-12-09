#!/usr/bin/env python3
"""Process entry point (server_entry.executable). Hand-maintained; main.py stays the generated one.

Why this exists (found 2026-11-17 on the real eisy):
  * /etc/rc.conf has NSplugin_3_enable="YES", so the OS itself starts this plugin about 10 seconds after boot --
    before IoX, the MQTT broker and PG3 are ready. Restarting eisy-ui/PG3 later has the same effect.
  * main.py (generated) then fails at startup: "MQTT Connection error: Connection refused", then
    "TimeoutError: No update profile response received within 10 seconds" from polyglot.updateJsonProfile().
  * main.py does not handle that error. Its main thread dies, but the process stays ALIVE: it never builds the
    controller, never polls and never exits. eisy-ui then finds the service "already running" and ignores its own
    start of the plugin ("Plugin 3 is already running: Start of plugin ignored"). Nothing is refreshed until someone
    restarts the plugin by hand. (Reproduced: the process was still alive 15 seconds after the TimeoutError.)

What this does instead:
  1. Waits (up to BROKER_WAIT_S) until the MQTT broker named in PG3INIT accepts connections.
  2. Moves onto the plugin's .venv itself when needed (see needs_venv), then runs main.py exactly as before.
  3. If main.py fails with a connection/timeout error shortly after starting (PG3 not ready yet), waits a little and
     starts over in the SAME process (os.execv: same PID, clean interpreter), up to MAX_ATTEMPTS times.
  4. Any other failure, or running out of attempts, exits the process with status 1 -- never leaves a dead process
     that looks alive.

Only the standard library is used at module level, so nothing here can fail before it can log. What it logs goes into
logs/debug.log (the file the plugin page shows). It never writes PG3INIT or any credential.
"""
import base64
import json
import os
import runpy
import socket
import sys
import time
import traceback

_DIR = os.path.dirname(os.path.abspath(__file__))
if _DIR not in sys.path:
    sys.path.insert(0, _DIR)

LOG_FILE = os.path.join(_DIR, "logs", "debug.log")
ATTEMPT_ENV = "BLUELINK_LAUNCH_ATTEMPT"

BROKER_WAIT_S = 600       # how long to wait for the MQTT broker before trying anyway
BROKER_POLL_S = 3
PROBE_TIMEOUT_S = 2
RETRY_DELAY_S = 15        # pause before starting over after a start-up error (PG3 not ready yet)
MAX_ATTEMPTS = 40         # about 10 minutes of retries at boot
STARTUP_WINDOW_S = 180    # an error later than this after main.py started is a real crash, not a start-up race


def log(message, level="INFO"):
    """Append one line to logs/debug.log in the plugin's own format. Never raises."""
    try:
        now = time.time()
        stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)) + ".%03d" % (int(now * 1000) % 1000)
        os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)
        with open(LOG_FILE, "a", encoding="utf-8") as fh:
            fh.write("%s MainThread launcher %-8s launcher: %s\n" % (stamp, level, message))
    except Exception:
        pass


def broker_address(pg3init):
    """(host, port) of PG3's MQTT broker from the PG3INIT environment value, or None when it cannot be read."""
    try:
        info = json.loads(base64.b64decode(pg3init, validate=True).decode("utf-8"))
        host = str(info["mqttHost"])
        port = int(info["mqttPort"])
        return (host, port) if host and 0 < port < 65536 else None
    except Exception:
        return None


def port_open(host, port, timeout=PROBE_TIMEOUT_S):
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def wait_for_broker(host, port, limit_s=None, poll_s=None, probe=None, clock=None, sleep=None):
    """Block until host:port accepts a connection. Returns True when it does, False after limit_s seconds."""
    limit_s = BROKER_WAIT_S if limit_s is None else limit_s
    poll_s = BROKER_POLL_S if poll_s is None else poll_s
    probe = probe or port_open
    clock = clock or time.time
    sleep = sleep or time.sleep
    begun = clock()
    if probe(host, port):
        return True
    log("The MQTT broker at %s:%s is not accepting connections yet (the system is probably still starting); waiting"
        % (host, port))
    while clock() - begun < limit_s:
        sleep(poll_s)
        if probe(host, port):
            log("The MQTT broker is reachable after %d s; starting the plugin" % int(clock() - begun))
            return True
    log("The MQTT broker did not come up within %d s; trying to start anyway" % limit_s, "WARNING")
    return False


def is_transient(exc):
    """A start-up error that means 'PG3 is not ready yet' (worth another try), as opposed to a bug."""
    return isinstance(exc, (TimeoutError, ConnectionError))


def _attempt():
    try:
        return max(0, int(os.environ.get(ATTEMPT_ENV, "0") or 0))
    except ValueError:
        return 0


def handle_failure(exc, attempt, started, clock=None, sleep=None, execv=None, exit_=None):
    """main.py raised. Start over when that looks like PG3 not being ready yet, otherwise exit. Does not return."""
    clock = clock or time.time
    sleep = sleep or time.sleep
    execv = execv or os.execv
    exit_ = exit_ or os._exit
    for line in traceback.format_exception(type(exc), exc, exc.__traceback__):
        for part in line.rstrip().splitlines():
            log(part, "ERROR")
    early = clock() - started < STARTUP_WINDOW_S
    if is_transient(exc) and early and attempt + 1 < MAX_ATTEMPTS:
        log("Start-up failed (%s: %s); PG3 is probably not ready yet. Trying again in %d s (attempt %d of %d)"
            % (type(exc).__name__, exc, RETRY_DELAY_S, attempt + 2, MAX_ATTEMPTS), "WARNING")
        sleep(RETRY_DELAY_S)
        os.environ[ATTEMPT_ENV] = str(attempt + 1)
        # argv[0] must stay the bare word "python3" (rc.subr matches the service's process by it, see main.py), but
        # Python finds its virtualenv from where argv[0] resolves on PATH. Put this interpreter's own directory first,
        # or a plugin running in its .venv would restart on the system python and lose udi_interface.
        exe_dir = os.path.dirname(sys.executable)
        path = os.environ.get("PATH", "")
        if exe_dir and path.split(os.pathsep)[0] != exe_dir:
            os.environ["PATH"] = exe_dir + os.pathsep + path
        execv(sys.executable, ["python3", os.path.abspath(__file__)])
    if not is_transient(exc):
        why = "the error is not a start-up timing problem"
    elif not early:
        why = "it happened %d s after start, so it is a crash and not a start-up race" % int(clock() - started)
    else:
        why = "gave up after %d attempts" % MAX_ATTEMPTS
    log("Exiting with status 1 (%s) so the plugin does not stay half-started" % why, "ERROR")
    try:
        sys.stderr.flush()
    except Exception:
        pass
    exit_(1)


def _venv_python():
    return os.path.join(_DIR, ".venv", "bin", "python3")


def needs_venv(find_spec=None, prefix=None, base_prefix=None, access=None):
    """True when this process runs on the system python, the plugin has a .venv, and udi_interface is only in the .venv.

    Same test main.py makes. It has to be made HERE as well: runpy.run_path() rewrites sys.argv[0] to main.py's path, so
    if main.py did the re-exec itself the process would come back as plain 'main.py' and this launcher (its retry and
    exit handling) would be gone for the rest of the process's life.
    """
    import importlib.util
    find_spec = find_spec or importlib.util.find_spec
    prefix = sys.prefix if prefix is None else prefix
    base_prefix = sys.base_prefix if base_prefix is None else base_prefix
    access = access or os.access
    if prefix != base_prefix or not access(_venv_python(), os.X_OK):
        return False
    try:
        return find_spec("udi_interface") is None
    except Exception:
        return True


def enter_venv(execv=None):
    """Re-exec this launcher (not main.py) on the .venv's python. Keeps argv[0] as the bare word 'python3', which
    rc.subr matches the service by (see main.py), and puts the venv first on PATH like main.py does."""
    execv = execv or os.execv
    venv_py = _venv_python()
    os.environ["PATH"] = os.path.dirname(venv_py) + os.pathsep + os.environ.get("PATH", "")
    execv(venv_py, ["python3", os.path.abspath(__file__)])


def main():
    if needs_venv():
        enter_venv()
    attempt = _attempt()
    if attempt:
        log("Start-up attempt %d of %d" % (attempt + 1, MAX_ATTEMPTS))
    address = broker_address(os.environ.get("PG3INIT"))
    if address:
        wait_for_broker(*address)
    started = time.time()
    try:
        runpy.run_path(os.path.join(_DIR, "main.py"), run_name="__main__")
    except (KeyboardInterrupt, SystemExit):
        raise
    except BaseException as exc:  # noqa: BLE001 - everything else must end the process one way or the other
        handle_failure(exc, attempt, started)


if __name__ == "__main__":
    main()
