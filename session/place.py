"""What he prepared for this repository (the app's screen "הכנות למאגר"): a set-up script, variables and secrets, and where the work may reach.

The network rule holds on the machine, not in the model's good will: the closed user's packets are refused by the system (iptables, by user),
except to this machine itself, and one door is left: a small proxy on the side that holds the keys, which lets through only the names he allowed.
Can the rule not be set, nothing is run at all.
"""
import glob
import http.server
import ipaddress
import os
import pwd
import re
import select
import socket
import socketserver
import subprocess
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
# Names that would change how this program's own commands behave.
NOT_THESE = re.compile(r"^(PATH|HOME|USER|SHELL|IFS|ENV|BASH\w*|LD_\w+|GIT_\w+|SUDO_\w+|MK_\w+|HTTPS?_PROXY|https?_proxy|NO_PROXY|no_proxy)$")
SETUP_SECONDS = 1800
ASK = ["/run/dbus/system_bus_socket", "/run/systemd/resolve/io.systemd.*", "/run/snapd*.socket"]


def variables(place):
    return {v["name"]: str(v.get("value") or "") for v in place.get("vars") or [] if re.match(r"^[A-Za-z_]\w*$", v.get("name") or "") and not NOT_THESE.match(v["name"])}


def secrets(place):
    """The values that nobody may see again: not in the talk, not in a commit."""
    found = []
    for v in place.get("vars") or []:
        if v.get("secret"):
            found += [part for part in str(v.get("value") or "").split("\n") if len(part) >= 6]
    return found


def hosts(place):
    """None = everywhere; else the names that may be reached."""
    net = place.get("net") or "all"
    if net == "all":
        return None
    names = []
    if net == "known":
        with open(os.path.join(HERE, "known-hosts.txt"), encoding="utf-8") as f:
            names += [line.strip() for line in f if line.strip() and not line.startswith("#")]
        for name in place.get("hosts") or []:
            name = re.sub(r"^\w+://", "", name.strip().lower()).split("/")[0].split(":")[0]
            if name:
                names.append(name)
    return names


def allowed(host, names):
    host = host.lower().rstrip(".")
    return any(host == n or n.startswith("*.") and host.endswith(n[1:]) for n in names)


def split(script):
    """(system packages, the rest). The set-up script has no sudo: its lines that only install with apt are done by name, on the other side."""
    packages, rest = [], []
    for line in script.replace("\r\n", "\n").replace("\\\n", " ").split("\n"):
        parts = [p.strip() for p in re.split(r"&&|;", line.split(" #")[0]) if p.strip()]
        got = [re.match(r"^(?:sudo\s+)?(?:DEBIAN_FRONTEND=\S+\s+)?apt(?:-get)?\s+(?:-\S+\s+)*(update|install)\b(.*)$", p) for p in parts]
        if parts and all(got) and not any(re.search(r"[|<>$`(]", p) for p in parts):
            for m in got:
                if m.group(1) == "install":
                    packages += [w for w in m.group(2).split() if not w.startswith("-")]
        else:
            rest.append(line)
    return packages, "\n".join(rest).strip()


class Gate:
    """The one door out of a closed network: a proxy that asks for every name."""

    def __init__(self, user, inside=False):
        """`inside`: also names that lead to this machine or a closed network (only the tests)."""
        self.user, self.names, self.inside, self.refused = user, [], inside, []
        gate = self

        class Door(http.server.BaseHTTPRequestHandler):
            timeout = 600

            def log_message(self, *_):
                pass

            def _no(self, host):
                if host not in gate.refused:
                    gate.refused.append(host)
                self.send_error(403, "Not allowed", "The owner did not allow this session to reach %s." % host)

            def _out(self, host, port):
                if not allowed(host, gate.names):
                    self._no(host)
                    return None
                for _, _, _, _, at in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM):
                    # A name that leads into this machine or its network is not a way around the rule.
                    if not gate.inside and not ipaddress.ip_address(at[0].split("%")[0]).is_global:
                        continue
                    try:
                        return socket.create_connection(at[:2], timeout=30)
                    except OSError:
                        continue
                self.send_error(502, "Not reached", "%s was not reached." % host)
                return None

            def _pass(self, there):
                here = self.connection
                here.settimeout(None)
                there.settimeout(None)
                while True:
                    ready = select.select([here, there], [], [], 600)[0]
                    if not ready:
                        return
                    for s in ready:
                        data = s.recv(65536)
                        if not data:
                            return
                        (there if s is here else here).sendall(data)

            def do_CONNECT(self):
                host, _, port = self.path.rpartition(":")
                there = self._out(host.strip("[]"), int(port) if port.isdigit() else 443)
                if there is None:
                    return
                with there:
                    self.send_response(200, "Connection established")
                    self.end_headers()
                    self._pass(there)
                self.close_connection = True

            def _plain(self):
                m = re.match(r"^http://(\[[^\]]+\]|[^/:]+)(?::(\d+))?(/.*)?$", self.path)
                if not m:
                    return self.send_error(400)
                there = self._out(m.group(1).strip("[]"), int(m.group(2) or 80))
                if there is None:
                    return
                with there:
                    # One request a connection: the next one is asked again.
                    head = "".join("%s: %s\r\n" % kv for kv in self.headers.items() if kv[0].lower() not in ("proxy-connection", "connection", "proxy-authorization"))
                    there.sendall(("%s %s HTTP/1.1\r\n%sConnection: close\r\n\r\n" % (self.command, m.group(3) or "/", head)).encode("latin-1"))
                    left = int(self.headers.get("Content-Length") or 0)
                    while left > 0:
                        piece = self.rfile.read(min(65536, left))
                        if not piece:
                            break
                        there.sendall(piece)
                        left -= len(piece)
                    while True:
                        piece = there.recv(65536)
                        if not piece:
                            break
                        self.connection.sendall(piece)
                self.close_connection = True
            do_GET = do_HEAD = do_POST = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = _plain

        class Many(socketserver.ThreadingMixIn, http.server.HTTPServer):
            daemon_threads = True

            def handle_error(self, *_):
                pass
        self.server = Many(("127.0.0.1", 0), Door)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def env(self):
        at = "http://127.0.0.1:%d" % self.port
        java = "-Dhttp.proxyHost=127.0.0.1 -Dhttp.proxyPort=%d -Dhttps.proxyHost=127.0.0.1 -Dhttps.proxyPort=%d -Dhttp.nonProxyHosts=localhost|127.0.0.1" % (self.port, self.port)
        return {"HTTP_PROXY": at, "HTTPS_PROXY": at, "http_proxy": at, "https_proxy": at, "NO_PROXY": "localhost,127.0.0.1,::1", "no_proxy": "localhost,127.0.0.1,::1",
                "JAVA_TOOL_OPTIONS": java, "NODE_USE_ENV_PROXY": "1"}

    def rules(self, close):
        """The system's own rule for everything the closed user sends. Raises when it cannot be set."""
        if not self.user:
            return
        # Programs of the machine that go out for whoever asks them: the name service answered also in a closed network (seen on GitHub's machine, 24.12.2026).
        for door in [d for pattern in ASK for d in glob.glob(pattern)]:
            p = subprocess.run(["sudo", "-n", "setfacl", *(["-m", "u:%s:---" % self.user] if close else ["-x", "u:" + self.user]), door], stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            if close and p.returncode != 0:
                raise RuntimeError("the name service could not be closed: %s" % p.stdout.decode("utf-8", "replace")[-300:])
        for tool in ("iptables", "ip6tables"):
            def do(*args, must=True):
                p = subprocess.run(["sudo", "-n", tool, "-w"] + list(args), stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
                if must and p.returncode != 0:
                    raise RuntimeError("the network of the session could not be closed: %s" % p.stdout.decode("utf-8", "replace")[-300:])
                return p.returncode == 0
            jumps = [["OUTPUT", "-m", "owner", "--uid-owner", who, "-j", "MK-SESSION"] for who in self.whose()]
            if not close:
                for jump in jumps:
                    do("-D", *jump, must=False)
                continue
            do("-N", "MK-SESSION", must=False)
            # First everything, then the exceptions before it: there is no moment in which it is open.
            do("-F", "MK-SESSION")
            do("-A", "MK-SESSION", "-j", "REJECT")
            # Names are asked by the proxy; a question to a name server could itself carry words out.
            for n, rule in enumerate((["-p", "udp", "--dport", "53", "-j", "REJECT"], ["-p", "tcp", "--dport", "53", "-j", "REJECT"], ["-o", "lo", "-j", "ACCEPT"]), 1):
                do("-I", "MK-SESSION", str(n), *rule)
            for jump in jumps:
                if not do("-C", *jump, must=False):
                    do("-I", *jump)

    def whose(self):
        """The closed user, and the numbers under it that it may run programs as (/etc/subuid: podman, unshare --map-auto)."""
        found = [self.user]
        if os.path.exists("/etc/subuid"):
            with open("/etc/subuid") as f:
                rows = [line.strip().split(":") for line in f]
            found += ["%d-%d" % (int(r[1]), int(r[1]) + int(r[2]) - 1) for r in rows if len(r) == 3 and r[0] in (self.user, str(pwd.getpwnam(self.user).pw_uid)) and int(r[2]) > 0]
        return found


class Place:
    """Holds what was prepared, on this machine. `prepare` may be called before every request: only what changed is done."""

    def __init__(self, worker):
        self.w, self.gate, self.names, self.done, self.now = worker, None, None, None, {}

    def set(self, place):
        self.now = place or {}
        self.w.vars = variables(self.now)
        names = hosts(self.now)
        if names is None:
            if self.names is not None:
                self.gate.rules(close=False)
            self.w.door = {}
        else:
            self.gate = self.gate or Gate(self.w.user, inside=bool(os.environ.get("MK_GATE_INSIDE")))
            self.gate.names = names
            if self.names is None:
                self.gate.rules(close=True)
            self.w.door = self.gate.env()
        self.names = names

    def reach(self):
        """One line for the model."""
        if self.names is None:
            return ""
        if not self.names:
            return "- The owner closed the network of this session: nothing outside this computer answers. Do not try to go around it.\n"
        more = [h for h in self.now.get("hosts") or [] if h]
        return "- The owner opened only sites of code and packages%s. Another site answers 403 \"Not allowed\": say which one is missing, he can add it. Do not try to go around it.\n" % (" and: " + ", ".join(more[:20]) if more else "")

    def waits(self):
        return bool((self.now.get("setup") or "").strip()) and self.done != self.now["setup"]

    def setup(self, on_line, stopped, seconds):
        """Runs the set-up script once on this machine. "" or what went wrong."""
        script = self.done = self.now["setup"]      # also when it fails: it is not tried again before every request
        packages, rest = split(script)
        if packages:
            if self.names is not None and not self.names:
                return "the network is closed, so the system packages were not installed: " + " ".join(packages)
            code, words = self.w.install(" ".join(packages))
            if code != 0:
                return "installing %s: %s" % (" ".join(packages), words[-1500:])
        if rest:
            began = time.time()
            code, text, _, killed = self.w.command("set -e\n" + rest, self.w.repo, min(SETUP_SECONDS, seconds), on_line, stopped)
            if killed == "stopped":
                self.done = None         # his stop: it runs again with the next request
                return ""
            if code != 0:
                return "it ended with code %d after %d seconds:\n%s" % (code, time.time() - began, text.strip()[-3000:])
        return ""
