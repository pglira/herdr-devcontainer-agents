#!/usr/bin/env python3
"""Show coding agents that run inside dev containers as herdr agents.

herdr finds an agent by the foreground process of a pane. In a pane that runs
`devcontainer exec` (or `docker exec`), that process is the exec client, and the
agent behind it runs in the container, out of sight. Container processes still
show in the host's /proc, so a watcher can find them there.

The link from a container process to its pane is an environment variable that
the exec command forwards into the container: HERDR_HOST_PANE_ID (or
HERDR_PANE_ID) with the herdr pane ID. A process that holds the variable, runs
in a different mount namespace, leads the foreground process group of its
terminal, and has a known agent name, is the agent of that pane.

The watcher reports such an agent to herdr with `pane.report_agent`. After that
report, `agent.explain` evaluates the pane screen with the herdr manifest of the
agent, and the watcher reports the resulting idle/working/blocked state. When
the agent process stops, the watcher releases the pane.

On macOS the containers run in a Linux VM (OrbStack, Docker Desktop), and the
host has no /proc. There the same scan runs in a helper container that shares
the PID namespace of the VM (`docker run --pid=host --cap-add SYS_PTRACE`). The
watcher on the host sends it one request per poll on stdin and reads the panes
it finds from stdout. Everything else stays on the host.

Commands:
    ensure   start the watcher in the background, unless it runs already
    run      run the watcher in the foreground
    stop     stop the running watcher
    status   print the panes that the watcher holds
    serve    answer scan requests on stdin (runs in the helper container)
"""

import fcntl
import hashlib
import json
import os
import select
import shutil
import signal
import socket
import subprocess
import sys
import time

SOURCE = "custom:devcontainer-agents"
PANE_VARS = (b"HERDR_HOST_PANE_ID=", b"HERDR_PANE_ID=")
EXEC_CLIENTS = ("devcontainer", "docker", "podman")

# Process name -> herdr agent label. The label selects the screen manifest.
DEFAULT_AGENTS = {
    "claude": "claude",
    "codex": "codex",
    "opencode": "opencode",
    "copilot": "copilot",
    "cursor-agent": "cursor",
    "gemini": "gemini",
    "pi": "pi",
    "droid": "droid",
    "qwen": "qwen",
    "kimi": "kimi",
    "amp": "amp",
}
# Image of the helper container that scans the processes of the Docker VM.
DEFAULT_SCAN_IMAGE = "python:3.13-slim"
# Places of the docker CLI that a plugin process may not have in PATH.
DOCKER_PATHS = (
    "/usr/local/bin/docker",
    "/opt/homebrew/bin/docker",
    os.path.expanduser("~/.orbstack/bin/docker"),
    "/Applications/Docker.app/Contents/Resources/bin/docker",
)
# Interpreters whose script name identifies the program.
INTERPRETERS = ("node", "bun", "deno", "python", "python3")


def env_path(name, default):
    return os.environ.get(name) or default


def state_dir():
    d = env_path(
        "HERDR_PLUGIN_STATE_DIR",
        os.path.join(os.path.expanduser("~/.local/state"), "herdr-devcontainer-agents"),
    )
    os.makedirs(d, exist_ok=True)
    return d


def socket_path():
    p = os.environ.get("HERDR_SOCKET_PATH")
    if p:
        return p
    return os.path.join(
        env_path("XDG_CONFIG_HOME", os.path.expanduser("~/.config")), "herdr", "herdr.sock"
    )


def instance_key():
    """One watcher per herdr server socket."""
    return hashlib.sha1(os.path.realpath(socket_path()).encode()).hexdigest()[:12]


def load_config():
    """Read KEY=VALUE lines from config.env in the plugin config directory."""
    cfg = {"POLL_SECS": "1", "AGENTS": "", "SCANNER": "auto", "SCAN_IMAGE": "", "DOCKER": ""}
    d = os.environ.get("HERDR_PLUGIN_CONFIG_DIR")
    if d:
        try:
            with open(os.path.join(d, "config.env")) as f:
                for line in f:
                    line = line.strip()
                    if line and not line.startswith("#") and "=" in line:
                        k, v = line.split("=", 1)
                        cfg[k.strip()] = v.strip().strip("'\"")
        except OSError:
            pass
    agents = dict(DEFAULT_AGENTS)
    # AGENTS="name[:label] ..." replaces the default map.
    if cfg["AGENTS"]:
        agents = {}
        for item in cfg["AGENTS"].replace(",", " ").split():
            name, _, label = item.partition(":")
            agents[name] = label or name
    return float(cfg["POLL_SECS"]), agents, cfg


def log(msg):
    sys.stderr.write(time.strftime("%H:%M:%S ") + msg + "\n")
    sys.stderr.flush()


# --- herdr socket ----------------------------------------------------------


class HerdrError(Exception):
    def __init__(self, code, message):
        super().__init__(f"{code}: {message}")
        self.code = code


def call(method, params, timeout=5.0):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(socket_path())
        req = {"id": "dca", "method": method, "params": params}
        s.sendall((json.dumps(req) + "\n").encode())
        buf = b""
        while not buf.endswith(b"\n"):
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
    finally:
        s.close()
    resp = json.loads(buf)
    if "error" in resp:
        err = resp["error"]
        raise HerdrError(err.get("code", "error"), err.get("message", ""))
    return resp["result"]


_last_seq = 0


def next_seq():
    """Strictly increasing over the lifetime of all watchers: herdr drops a
    report whose seq is not above the last one of the same source."""
    global _last_seq
    _last_seq = max(_last_seq + 1, time.time_ns() // 1000)
    return _last_seq


def report(pane, agent, state):
    call("pane.report_agent", {
        "pane_id": pane, "source": SOURCE, "agent": agent, "state": state, "seq": next_seq(),
    })


def release(pane, agent):
    call("pane.release_agent", {
        "pane_id": pane, "source": SOURCE, "agent": agent, "seq": next_seq(),
    })


# --- /proc scan ------------------------------------------------------------


def read(path):
    with open(path, "rb") as f:
        return f.read()


def stat_fields(pid):
    """Return (starttime, pgrp, tpgid) of a process."""
    s = read(f"/proc/{pid}/stat")
    rest = s[s.rindex(b")") + 2:].split()
    # rest[0] is the state; pgrp, tpgid, starttime are fields 5, 8, 22 of stat.
    return int(rest[19]), int(rest[2]), int(rest[5])


def program_name(cmdline):
    argv = [a for a in cmdline.split(b"\0") if a]
    if not argv:
        return ""
    name = os.path.basename(argv[0]).decode(errors="replace")
    if name in INTERPRETERS:
        for a in argv[1:]:
            if not a.startswith(b"-"):
                return os.path.basename(a).decode(errors="replace").removesuffix(".js")
    return name


class Scanner:
    def __init__(self):
        self.own_ns = os.readlink("/proc/self/ns/mnt")
        # (pid, starttime) -> pane id or None. The environment of a process
        # does not change after exec, so one read per process is enough.
        self.cache = {}

    def pane_of(self, pid, start):
        key = (pid, start)
        if key in self.cache:
            return self.cache[key]
        pane = None
        try:
            for var in read(f"/proc/{pid}/environ").split(b"\0"):
                for prefix in PANE_VARS:
                    if var.startswith(prefix):
                        pane = var[len(prefix):].decode(errors="replace")
                        break
                if pane:
                    break
        except OSError:
            pass
        self.cache[key] = pane
        return pane

    def scan(self, agents):
        """Return {pane_id: (agent_label, pid)} for foreground container agents."""
        found = {}
        alive = set()
        for entry in os.listdir("/proc"):
            if not entry.isdigit():
                continue
            pid = int(entry)
            try:
                if os.readlink(f"/proc/{pid}/ns/mnt") == self.own_ns:
                    continue
                start, pgrp, tpgid = stat_fields(pid)
            except (OSError, ValueError, IndexError):
                continue
            alive.add((pid, start))
            if pgrp != tpgid or pid != pgrp:
                continue
            pane = self.pane_of(pid, start)
            if not pane:
                continue
            try:
                name = program_name(read(f"/proc/{pid}/cmdline"))
            except OSError:
                continue
            label = agents.get(name)
            if label:
                found[pane] = (label, pid)
        self.cache = {k: v for k, v in self.cache.items() if k in alive}
        return found


class DockerScanner:
    """Runs Scanner in a helper container that sees the processes of the
    Docker VM. Used where the host has no /proc of the containers (macOS)."""

    FIRST_TIMEOUT = 600.0  # the first request may wait for the image pull
    TIMEOUT = 10.0
    RETRY_SECS = 30.0

    def __init__(self, cfg):
        self.docker = cfg.get("DOCKER") or shutil.which("docker") or next(
            (p for p in DOCKER_PATHS if os.access(p, os.X_OK)), "docker")
        self.image = cfg.get("SCAN_IMAGE") or DEFAULT_SCAN_IMAGE
        self.name = f"herdr-dca-{instance_key()}"
        self.proc = None
        self.buf = b""
        self.answered = False
        self.next_try = 0.0

    def start(self):
        with open(os.path.abspath(__file__)) as f:
            src = f.read()
        subprocess.run([self.docker, "rm", "-f", self.name],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.proc = subprocess.Popen(
            [self.docker, "run", "-i", "--rm", "--name", self.name,
             "--label", "herdr.plugin=devcontainer-agents",
             "--pid=host", "--cap-add", "SYS_PTRACE", "--network=none",
             self.image, "python3", "-u", "-c", src, "serve"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=sys.stderr,
        )
        self.buf = b""
        self.answered = False
        log(f"scanner container {self.name} started ({self.image})")

    def close(self):
        if self.proc is None:
            return
        try:
            self.proc.stdin.close()
            self.proc.wait(timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            self.proc.kill()
            subprocess.run([self.docker, "rm", "-f", self.name],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.proc = None

    def read_line(self, timeout):
        fd = self.proc.stdout.fileno()
        deadline = time.monotonic() + timeout
        while b"\n" not in self.buf:
            left = deadline - time.monotonic()
            if left <= 0 or not select.select([fd], [], [], left)[0]:
                raise TimeoutError("no answer from the scanner container")
            chunk = os.read(fd, 65536)
            if not chunk:
                raise EOFError("the scanner container exited")
            self.buf += chunk
        line, self.buf = self.buf.split(b"\n", 1)
        return line

    def scan(self, agents):
        """Same result as Scanner.scan. An empty result while Docker does not
        run: the watcher then releases the panes it holds."""
        if self.proc is None:
            if time.monotonic() < self.next_try:
                return {}
            try:
                self.start()
            except OSError as e:
                log(f"cannot start the scanner container: {e}")
                self.next_try = time.monotonic() + self.RETRY_SECS
                return {}
        try:
            self.proc.stdin.write((json.dumps(agents) + "\n").encode())
            self.proc.stdin.flush()
            line = self.read_line(self.TIMEOUT if self.answered else self.FIRST_TIMEOUT)
            self.answered = True
            return {pane: tuple(v) for pane, v in json.loads(line).items()}
        except (OSError, ValueError, TimeoutError, EOFError) as e:
            log(f"scanner container: {e}; restart in {int(self.RETRY_SECS)} s")
            self.close()
            self.next_try = time.monotonic() + self.RETRY_SECS
            return {}


def make_scanner(cfg):
    kind = (cfg.get("SCANNER") or "auto").lower()
    if kind == "auto":
        kind = "proc" if sys.platform.startswith("linux") else "docker"
    return DockerScanner(cfg) if kind == "docker" else Scanner()


def serve():
    """Helper container side: one JSON agent map per stdin line in, one JSON
    {pane: [label, pid]} per line out. Exits when stdin closes."""
    scanner = Scanner()
    for line in sys.stdin:
        try:
            agents = json.loads(line)
        except ValueError:
            continue
        sys.stdout.write(json.dumps(scanner.scan(agents)) + "\n")
        sys.stdout.flush()


def host_runs_exec(pane):
    """True if the foreground of the herdr pane is a container exec client
    that does not name a different pane in its arguments."""
    try:
        info = call("pane.process_info", {"pane_id": pane})["process_info"]
    except (HerdrError, OSError, ValueError):
        return False
    ok = False
    for proc in info.get("foreground_processes", []):
        argv = proc.get("argv") or []
        names = [os.path.basename(a) for a in argv[:2]]
        if "exec" in argv and any(n in EXEC_CLIENTS for n in names):
            ok = True
        for a in argv:
            for prefix in PANE_VARS:
                p = prefix.decode()
                if a.startswith(p) and a[len(p):] != pane:
                    return False
    return ok


# --- watcher ---------------------------------------------------------------


class Watcher:
    def __init__(self, scanner):
        self.held = {}  # pane -> {"agent", "pid", "state"}
        self.scanner = scanner

    def explain(self, pane):
        r = call("agent.explain", {"target": pane})
        ex = r.get("explain", r)
        return ex.get("state") or "unknown"

    def tick(self, agents):
        found = self.scanner.scan(agents)
        try:
            panes = {p["pane_id"] for p in call("pane.list", {})["panes"]}
        except KeyError:
            panes = set(found)

        for pane in list(self.held):
            cur = self.held[pane]
            f = found.get(pane)
            if f and f[0] == cur["agent"] and f[1] == cur["pid"] and pane in panes:
                continue
            self.held.pop(pane)
            if pane in panes:
                try:
                    release(pane, cur["agent"])
                    log(f"{pane}: released {cur['agent']}")
                except HerdrError as e:
                    log(f"{pane}: release failed: {e}")

        for pane, (agent, pid) in found.items():
            if pane not in panes:
                continue
            cur = self.held.get(pane)
            try:
                if cur is None:
                    if not host_runs_exec(pane):
                        continue
                    # Hold the pane first: agent.explain needs a pane agent.
                    report(pane, agent, "unknown")
                    cur = self.held[pane] = {"agent": agent, "pid": pid, "state": "unknown"}
                    log(f"{pane}: holding {agent} (container pid {pid})")
                try:
                    state = self.explain(pane)
                except HerdrError as e:
                    if e.code != "agent_not_found":
                        raise
                    # Another source released the pane: hold it again.
                    report(pane, agent, cur["state"])
                    state = self.explain(pane)
                if state != cur["state"]:
                    report(pane, agent, state)
                    cur["state"] = state
            except HerdrError as e:
                log(f"{pane}: {e}")

    def save(self):
        tmp = held_path() + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.held, f)
        os.replace(tmp, held_path())

    def release_all(self):
        for pane, cur in self.held.items():
            try:
                release(pane, cur["agent"])
            except (HerdrError, OSError, ValueError):
                pass
        self.held.clear()


def plugin_enabled():
    """False when herdr lists this plugin as disabled or no longer lists it."""
    pid = os.environ.get("HERDR_PLUGIN_ID")
    if not pid:
        return True
    for p in call("plugin.list", {}).get("plugins", []):
        if p.get("id") == pid or p.get("plugin_id") == pid:
            return p.get("enabled", True)
    return False


def run(lock_fd):
    poll, agents, cfg = load_config()
    w = Watcher(make_scanner(cfg))

    def stop(*_):
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGHUP, stop)
    log(f"watcher started (pid {os.getpid()}, socket {socket_path()})")
    failures = 0
    n = 0
    try:
        while True:
            try:
                if n % 30 == 0 and not plugin_enabled():
                    log("plugin is disabled or removed; exiting")
                    return
                before = json.dumps(w.held, sort_keys=True)
                w.tick(agents)
                if json.dumps(w.held, sort_keys=True) != before:
                    w.save()
                failures = 0
            except (OSError, ValueError) as e:
                failures += 1
                if failures >= 10:
                    log(f"herdr server unreachable ({e}); exiting")
                    return
            n += 1
            time.sleep(poll)
    finally:
        w.release_all()
        w.save()
        if isinstance(w.scanner, DockerScanner):
            w.scanner.close()
        log("watcher stopped")


def lock_path():
    return os.path.join(state_dir(), f"watcher-{instance_key()}.lock")


def try_lock():
    fd = os.open(lock_path(), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    os.ftruncate(fd, 0)
    os.write(fd, str(os.getpid()).encode())
    return fd


def held_path():
    return os.path.join(state_dir(), f"watcher-{instance_key()}.json")


def running_pid():
    try:
        with open(lock_path()) as f:
            pid = int(f.read().strip() or 0)
    except (OSError, ValueError):
        return 0
    fd = try_lock()
    if fd is not None:
        os.close(fd)
        return 0
    return pid


def daemonize():
    if os.fork():
        return False
    os.setsid()
    if os.fork():
        os._exit(0)
    logf = os.path.join(state_dir(), f"watcher-{instance_key()}.log")
    if os.path.exists(logf) and os.path.getsize(logf) > 1 << 20:
        os.replace(logf, logf + ".1")
    devnull = os.open(os.devnull, os.O_RDONLY)
    out = os.open(logf, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    os.dup2(devnull, 0)
    os.dup2(out, 1)
    os.dup2(out, 2)
    os.chdir("/")
    return True


def main(argv):
    cmd = argv[1] if len(argv) > 1 else "ensure"
    if cmd == "ensure":
        if running_pid():
            return 0
        if daemonize():
            fd = try_lock()
            if fd is not None:
                run(fd)
            os._exit(0)
        return 0
    if cmd == "run":
        fd = try_lock()
        if fd is None:
            print(f"watcher already runs (pid {running_pid()})", file=sys.stderr)
            return 1
        run(fd)
        return 0
    if cmd == "stop":
        pid = running_pid()
        if pid:
            os.kill(pid, signal.SIGTERM)
            print(f"stopped watcher (pid {pid})")
        else:
            print("no watcher runs")
        return 0
    if cmd == "serve":
        serve()
        return 0
    if cmd == "status":
        pid = running_pid()
        print(f"watcher: {'pid ' + str(pid) if pid else 'not running'}")
        try:
            with open(held_path()) as f:
                held = json.load(f) if pid else {}
        except (OSError, ValueError):
            held = {}
        for pane, cur in sorted(held.items()):
            print(f"  {pane}: {cur['agent']} {cur['state']} (container pid {cur['pid']})")
        return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
