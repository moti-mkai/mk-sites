"""The closed user: everything the model asks for runs as this user, never as the user that holds the keys.

Why: the job holds the key that reaches the owner's repositories and the key of the model. A command, a test or a package of the
repository could read the memory and environment of its own user's processes; it cannot read another user's. The closed user has no
sudo, gets a clean environment (a short list of tool variables), and system packages are installed for it by name (install()).
"""
import base64
import json
import os
import re
import signal
import stat
import subprocess
import time

# Variables of the runner image that point at installed tools; anything else (tokens, GITHUB_*, ACTIONS_*, MK_*) stays outside.
KEEP = re.compile(r"^(PATH|LANG|LC_ALL|TZ|JAVA_HOME\w*|ANDROID_\w+|GOROOT\w*|GRADLE_HOME|ANT_HOME|CONDA|CHROME_BIN|CHROMEWEBDRIVER|"
                  r"EDGEWEBDRIVER|GECKOWEBDRIVER|SELENIUM_JAR_PATH|SWIFT_PATH|DOTNET_\w+|VCPKG_INSTALLATION_ROOT|NVM_DIR|ImageOS|"
                  r"HTTPS?_PROXY|NO_PROXY|https?_proxy|no_proxy|SSL_CERT_FILE)$")
NEVER = re.compile(r"TOKEN|SECRET|PASSW|_KEY$", re.I)

FS = r'''
import json, os, sys, subprocess, shutil, re, fnmatch
a = json.load(sys.stdin); op = a["op"]; root = a["root"]
def full(p):
    p = os.path.expanduser(p or "."); return p if os.path.isabs(p) else os.path.join(root, p)
def out(**k): print(json.dumps(k, ensure_ascii=False)); sys.exit(0)
def fail(t): out(error=t)
def files(folder):
    try:
        r = subprocess.run(["git", "-C", folder, "ls-files", "-co", "--exclude-standard", "-z"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        if r.returncode == 0: return [f for f in r.stdout.decode("utf-8", "replace").split("\0") if f]
    except OSError: pass
    found = []
    for d, ds, fs in os.walk(folder):
        ds[:] = [x for x in ds if x not in (".git", "node_modules", "__pycache__")]
        found += [os.path.relpath(os.path.join(d, f), folder) for f in fs]
    return found
try:
    p = full(a.get("path"))
    if op == "read":
        if os.path.isdir(p): fail("this is a folder: use files_list")
        with open(p, "rb") as f: raw = f.read(20_000_000)
        if b"\0" in raw[:8000]: fail("this is not a text file (%d bytes)" % os.path.getsize(p))
        whole = raw.decode("utf-8", "replace")
        if a.get("length") or (a.get("offset") and not a.get("line")):
            at = max(0, int(a.get("offset") or 0)); size = min(60000, int(a.get("length") or 30000))
            out(text=whole[at:at + size], first=at, last=at + len(whole[at:at + size]), total=len(whole), chars=True)
        lines = whole.split("\n")
        start = max(1, int(a.get("line") or 1)); count = int(a.get("lines") or 1500)
        part, size = [], 0
        for i in range(start - 1, min(len(lines), start - 1 + count)):
            size += len(lines[i]) + 8
            if size > 60000: break
            part.append("%d\t%s" % (i + 1, lines[i]))
        out(text="\n".join(part), first=start, last=start - 1 + len(part), total=len(lines))
    if op == "write":
        os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
        with open(p, "a" if a.get("append") else "w", encoding="utf-8", newline="") as f: f.write(a.get("text") or "")
        out(bytes=os.path.getsize(p))
    if op == "bytes":
        import base64
        if not os.path.lexists(p): out(gone=True)
        with open(p, "rb") as f: out(data=base64.b64encode(f.read(100_000_000)).decode())
    if op == "put":
        import base64
        os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
        with open(p, "wb") as f: f.write(base64.b64decode(a["data"]))
        out(bytes=os.path.getsize(p))
    if op == "edit":
        with open(p, "r", encoding="utf-8", newline="") as f: text = f.read()
        crlf = "\r\n" in text
        done = 0
        for e in a["edits"]:
            old, new = e.get("old_string") or "", e.get("new_string") or ""
            if crlf and "\r\n" not in old: old, new = old.replace("\n", "\r\n"), new.replace("\r\n", "\n").replace("\n", "\r\n")
            n = text.count(old) if old else 0
            if not old: fail("old_string is empty: use files_write for a new file")
            if n == 0: fail("old_string was not found in %s. Read the file again and copy the exact text." % a.get("path"))
            if n > 1 and not e.get("replace_all"): fail("old_string appears %d times: add lines around it, or replace_all=true" % n)
            text = text.replace(old, new); done += n
        with open(p, "w", encoding="utf-8", newline="") as f: f.write(text)
        out(replaced=done)
    if op == "delete":
        if os.path.realpath(p) in (os.path.realpath(root), "/"): fail("the whole folder is not deleted")
        if os.path.isdir(p) and not os.path.islink(p) and os.listdir(p) and not a.get("recursive"): fail("the folder is not empty: recursive=true")
        shutil.rmtree(p) if os.path.isdir(p) and not os.path.islink(p) else os.remove(p)
        out(done=True)
    if op == "list":
        if a.get("recursive"):
            fs = sorted(files(p)); out(text="\n".join(fs[:2000]), total=len(fs))
        es = sorted(os.scandir(p), key=lambda e: (not e.is_dir(), e.name))
        out(text="\n".join(e.name + ("/" if e.is_dir() else "") for e in es if e.name != ".git"), total=len(es))
    if op == "search":
        rx = re.compile(a["contains"]) if a.get("contains") and a.get("regex") else None
        want, name = a.get("contains") or "", (a.get("name") or "").lower()
        hits, n = [], 0
        for rel in files(p):
            if name and not (fnmatch.fnmatch(rel.lower(), name) or fnmatch.fnmatch(os.path.basename(rel).lower(), name) if any(c in name for c in "*?[") else name in rel.lower()): continue
            if not want: hits.append(rel); n += 1; continue
            fp = os.path.join(p, rel)
            try:
                if os.path.getsize(fp) > 3_000_000: continue
                with open(fp, "rb") as f: raw = f.read()
            except OSError: continue
            if b"\0" in raw[:4000]: continue
            here = 0
            for i, line in enumerate(raw.decode("utf-8", "replace").split("\n"), 1):
                if (rx.search(line) if rx else want in line):
                    n += 1; here += 1
                    if len(hits) < 300 and here <= int(a.get("each") or 20): hits.append("%s:%d: %s" % (rel, i, line.strip()[:300]))
        out(text="\n".join(hits[:400]), total=n)
    fail("unknown op")
except (OSError, UnicodeDecodeError, re.error, shutil.Error, ValueError) as e:
    fail(str(e))
'''


class Worker:
    def __init__(self, home, user=None):
        self.home, self.user = home, user
        self.repo = os.path.join(home, "repo")
        self.log = os.path.join(home, "last-output.txt")
        self.vars, self.door = {}, {}      # what he prepared for this repository (place.py): variables of the commands, the way out of a closed network
        # The store belongs to the other user, and git asks to be told that this is meant. In the file of the closed user, because git does not
        # hand settings of the environment on to the program that reads the store.
        self.run(["git", "config", "--global", "--replace-all", "safe.directory", "*"], check=True)

    def env(self):
        env = {k: v for k, v in os.environ.items() if KEEP.match(k) and not NEVER.search(k)}
        env.update(HOME=self.home, USER=self.user or os.environ.get("USER", ""), LANG=env.get("LANG") or "C.UTF-8", CI="true", PYTHONDONTWRITEBYTECODE="1", TERM="dumb", PAGER="cat", GIT_PAGER="cat",
                   GIT_TERMINAL_PROMPT="0", DEBIAN_FRONTEND="noninteractive")
        # .cargo: the runner image keeps Rust in the skeleton of every new home (github.com/actions/runner-images, install-rust.sh)
        env.update(self.door)
        env["PATH"] = ":".join(os.path.join(self.home, d) for d in (".local/bin", ".cargo/bin")) + ":" + (os.environ.get(ALL_PATH) or env.get("PATH", "/usr/local/bin:/usr/bin:/bin"))
        return env

    def argv(self, command, cwd=None, extra=None):
        env = self.env()
        env.update(extra or {})
        head = ["sudo", "-n", "-H", "-u", self.user] if self.user else []
        return head + ["env", "-i", "-C", cwd or self.home] + ["%s=%s" % kv for kv in env.items()] + command

    def run(self, command, cwd=None, data=None, timeout=600, extra=None, check=False):
        p = subprocess.run(self.argv(command, cwd, extra), input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
        if check and p.returncode != 0:
            raise RuntimeError("%s failed: %s" % (" ".join(command[:3]), p.stderr.decode("utf-8", "replace")[-600:]))
        return p

    def git(self, *args, check=True, data=None, extra=None):
        return self.run(["git", "-C", self.repo] + list(args), check=check, data=data, extra=extra, timeout=1800)

    def text(self, *args):
        return self.git(*args).stdout.decode("utf-8", "replace").strip()

    def fs(self, op, **args):
        p = self.run(["python3", "-I", "-c", FS], data=json.dumps(dict(args, op=op, root=self.repo)).encode(), timeout=300)
        try:
            return json.loads(p.stdout.decode("utf-8", "replace"))
        except ValueError:
            return {"error": p.stderr.decode("utf-8", "replace")[-400:] or "the file action failed"}

    def exists(self, path):
        """Asked as the closed user: its home is closed also to the user of the job."""
        return self.run(["test", "-e", os.path.join(self.repo, path)]).returncode == 0

    def read(self, path):
        """The bytes of a file, None when it is not there."""
        got = self.fs("bytes", path=path)
        return base64.b64decode(got["data"]) if "data" in got else None

    def command(self, script, cwd, seconds, on_line, stopped):
        """Runs a bash script. (exit code, output, folder it ended in, why it was killed). Output is shown while it runs."""
        mark = "__mk_%d_%d__" % (os.getpid(), int(time.time() * 1000))
        body = 'echo "%s $$"\ntrap \'echo; echo "%s $(pwd)"\' EXIT\n%s\n' % (mark, mark, script)
        # Its own session: the whole tree of a command can be ended, whatever it started.
        p = subprocess.Popen(self.argv(["setsid", "--wait", "bash", "-c", body], cwd, self.vars), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)
        os.set_blocking(p.stdout.fileno(), False)
        began, buf, pid, killed, ended = time.time(), b"", None, None, None
        while True:
            try:
                piece = p.stdout.read()
            except BlockingIOError:
                piece = None
            if piece:
                buf += piece
                if len(buf) > 40_000_000:
                    buf = buf[:200_000] + b"\n[...]\n" + buf[-10_000_000:]
                if pid is None:
                    m = re.match(rb"%s (\d+)\n" % mark.encode(), buf)
                    if m:
                        pid, buf = int(m.group(1)), buf[m.end():]
                lines = buf.rstrip().rsplit(b"\n", 1)
                if lines and lines[-1].strip() and mark.encode() not in lines[-1]:
                    on_line(lines[-1].decode("utf-8", "replace").strip()[:300])
            if p.poll() is not None:
                # What it left running in the background keeps the pipe open: its words are read for a moment, not waited for.
                ended = ended or time.time()
                if piece == b"" or time.time() - ended > 0.5:
                    break
            if killed is None:
                if stopped():
                    killed = "stopped"
                elif time.time() - began > seconds:
                    killed = "time"
                if killed:
                    self.kill(pid, p)
            if not piece:
                time.sleep(0.1)
        text = buf.decode("utf-8", "replace")
        end = re.search(r"\n?%s (.*)\n?$" % mark, text)
        folder = end.group(1).strip() if end else cwd
        if end:
            text = text[:end.start()]
        return (124 if killed == "time" else 130 if killed else p.returncode), text, folder, killed

    def kill(self, pid, p):
        for sig in ("TERM", "KILL"):
            if pid:
                subprocess.run((["sudo", "-n"] if self.user else []) + ["kill", "-" + sig, "--", "-%d" % pid], stderr=subprocess.DEVNULL)
            try:
                p.wait(3)
                return
            except subprocess.TimeoutExpired:
                continue
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass

    def install(self, packages):
        """System packages by name (apt). The closed user has no sudo, so this is the one thing done for it with more rights."""
        names = [n for n in re.split(r"[\s,]+", packages or "") if n]
        bad = [n for n in names if not re.match(r"^[a-z0-9][a-z0-9+.:-]*$", n) or n.endswith("-")]     # "name-" takes a package away
        if not names or bad:
            return 1, "package names only (as in apt install): " + " ".join(bad)
        sudo = ["sudo", "-n"] if self.user else []
        # After sudo: it does not hand variables on. Without the second one apt restarts services of the machine in the middle of the work.
        apt = sudo + ["env", "DEBIAN_FRONTEND=noninteractive", "NEEDRESTART_SUSPEND=1", "apt-get"]

        def install():
            return subprocess.run(apt + ["install", "-y", "-q", "--no-install-recommends"] + names, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=1800)
        p = install()
        if p.returncode != 0:       # the lists of the image are too old for it. Asked only then: it took 58 seconds on GitHub's machine (24.12.2026)
            subprocess.run(apt + ["update", "-q"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=600)
            p = install()
        if self.user:
            _close()                # what a package made in a folder whose default is "open to all"
        return p.returncode, p.stdout.decode("utf-8", "replace")[-3000:]


# GitHub's image leaves /opt and /usr/share open to every user, and /opt/pipx_bin stands on the PATH before /usr/bin (actions/runner-images,
# images/ubuntu/scripts/build/configure-system.sh and install-python.sh, read 2026-12-24). A `git` or a `sudo` that the model's commands put there
# would run as the user that holds the keys, and a changed file of /usr/share as root at the next apt install. So: the user with the keys looks for
# programs only where nobody else can write (own_path), and before the closed user exists those places are closed to it (_close).
ALL_PATH = "MK_ALL_PATH"
# Seen open on the image of 14.12.2026: also /usr/local/bin, the Javas (apt's own scripts run one as root) and the programs the runner itself starts steps with.
SYSTEM = ("/etc", "/usr/bin", "/usr/sbin", "/usr/libexec", "/usr/local/bin", "/usr/local/sbin", "/usr/share", "/usr/lib/jvm", "/opt/runner-cache")
# These install into themselves, and nothing of ours or of the system runs from them.
TOOLS = ("/usr/share/miniconda", "/usr/share/dotnet")


def _above(path):
    path = os.path.abspath(path)
    while True:
        yield path
        if path == "/":
            return
        path = os.path.dirname(path)


def open_to_all(folder):
    """May any user of the machine put a program here, or put another folder in its place?"""
    for way in {os.path.abspath(folder), os.path.realpath(folder)}:
        there = True
        for part in _above(way):
            try:
                mode = os.stat(part).st_mode
            except OSError:
                there = False       # a folder that is not there can be made by whoever may write above it
                continue
            if mode & stat.S_IWOTH and not (there and part != way and mode & stat.S_ISVTX):
                return True
            there = True
    return False


def own_path():
    """From here on this program finds git, sudo and the others only in folders that are closed to other users. The closed user keeps the whole PATH."""
    whole = os.environ.setdefault(ALL_PATH, os.environ.get("PATH", "/usr/bin:/bin"))
    os.environ["PATH"] = ":".join(d for d in whole.split(":") if os.path.isabs(d) and not open_to_all(d)) or "/usr/sbin:/usr/bin:/sbin:/bin"


def _close():
    """Also what runs after this program (the runner's own last steps) and as root (apt) must not find something of the closed user's."""
    path = [d for d in os.environ.get(ALL_PATH, os.environ["PATH"]).split(":") if os.path.isdir(d)]
    parts = sorted({p for d in path for way in (d, os.path.realpath(d)) for p in _above(way) if open_to_all(p) and not os.stat(p).st_mode & stat.S_ISVTX})
    if parts:
        subprocess.run(["sudo", "-n", "chmod", "o-w", "--"] + parts, check=True)
    open_ones = ["-perm", "-0002", "!", "-type", "l", "!", "-perm", "-1000", "-exec", "chmod", "o-w", "{}", "+"]
    subprocess.run(["sudo", "-n", "find"] + path + ["-maxdepth", "1"] + open_ones, check=True)
    skip = [w for t in TOOLS for w in ("-path", t, "-prune", "-o")]
    subprocess.run(["sudo", "-n", "find"] + [d for d in SYSTEM if os.path.isdir(d)] + skip + open_ones, check=True)


SKEL = "/etc/skel"


def _home(name):
    """The home of a new user. GitHub's image puts 820 MB of tools in it (Rust, nvm): a copy takes 37 to 62 seconds, a layer over them no time (measured 24.12.2026)."""
    home, under = os.path.expanduser("~" + name), "/var/lib/mk-home/" + name
    sudo = ["sudo", "-n"]
    subprocess.run(sudo + ["mkdir", "-p", home, under + "/up", under + "/work"], check=True)
    layers = "lowerdir=%s,upperdir=%s/up,workdir=%s/work,metacopy=on" % (SKEL, under, under)       # metacopy: a new owner does not copy the file
    if subprocess.run(sudo + ["mount", "-t", "overlay", "overlay", "-o", layers, home], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode != 0:
        subprocess.run(sudo + ["cp", "-a", SKEL + "/.", home], check=True)
    subprocess.run(sudo + ["chown", "-hR", name + ":", home], check=True)
    subprocess.run(sudo + ["chmod", "750", home], check=True)


def closed_user(name):
    """Makes the user of the session (a hosted runner has passwordless sudo). Fails loudly: without it nothing is run."""
    _close()
    if subprocess.run(["id", name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode != 0:
        subprocess.run(["sudo", "-n", "useradd", "-M", "-s", "/bin/bash", name], check=True)
        _home(name)
    # The runner's own folders hold what belongs to the job; the tools of the image are elsewhere.
    for folder in ("/home/runner/work", "/home/runner/actions-runner", "/home/runner/runners"):
        if os.path.isdir(folder):
            subprocess.run(["sudo", "-n", "chmod", "700", folder])
    home = os.path.expanduser("~" + name)
    got = subprocess.run(["sudo", "-n", "-H", "-u", name, "sudo", "-n", "true"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if got.returncode == 0:
        raise RuntimeError("the closed user has sudo")
    return home
