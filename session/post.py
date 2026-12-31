"""The way between the app and the session: two branches of the repository.

  mk-session/<id>  written ONLY by the app: this runner, the workflow, and one sealed file per command (in/<number>, f/<number>/<n>)
  mk-out/<id>      written ONLY by the job: one commit that is replaced each time (view, state, m/<task>/<n>, saved)

GitHub asks for at most 6 pushes a minute in one repository and 15 reads a second
(docs.github.com/en/repositories/creating-and-managing-repositories/repository-limits, read 2026-12-23): changes are sent at once after
a quiet time and otherwise every 10 seconds, times the number of sessions that work in this repository now.
"""
import os
import subprocess
import threading
import time

import box
import guard
from work import AWAY, key_env

GAP = 10.0


class Gone(Exception):
    """The session's branch is not there any more: the owner removed the session."""


class Post:
    pause = 2.0          # seconds before the second try, when the network fell at the start

    def __init__(self, folder, address, token, session, key, gap=GAP):
        self.repo, self.address, self.token, self.gap = os.path.join(folder, "post.git"), address, token, gap
        self.box, self.lock, self.sending = box.Box(key), threading.RLock(), threading.Lock()
        self.inbox, self.out = "refs/heads/mk-session/" + session, "refs/heads/mk-out/" + session
        self.others, self.seen, self.there = {}, "", ""     # there: the commit of our branch as this job knows it
        self.dirty, self.sent_at, self.trouble = False, 0.0, ""       # trouble: why the last push did not arrive
        if not os.path.isdir(self.repo):
            os.makedirs(self.repo)
            self.git("init", "-q", "--bare", "--template=")
            self.git("remote", "add", "origin", address)

    def git(self, *args, key=False, data=None, check=True, timeout=300):
        env = key_env(self.address, self.token if key else "")
        env.update(GIT_INDEX_FILE=os.path.join(self.repo, "mk-index"), GIT_AUTHOR_NAME="MK Master", GIT_AUTHOR_EMAIL="mk-master@users.noreply.github.com",
                   GIT_COMMITTER_NAME="MK Master", GIT_COMMITTER_EMAIL="mk-master@users.noreply.github.com")
        p = subprocess.run(["git", "-C", self.repo] + list(args), input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, timeout=timeout)
        if check and p.returncode != 0:
            raise OSError("git %s: %s" % (args[0], guard.hide(p.stderr.decode("utf-8", "replace")[-900:], [self.token])))
        return p.stdout

    def sure(self, *args):
        """For what must be known before anything is written: tried again while the network is away."""
        for tries in range(6):
            try:
                return self.git(*args, key=True)
            except (OSError, subprocess.TimeoutExpired) as e:
                if tries == 5 or not (isinstance(e, subprocess.TimeoutExpired) or AWAY.search(str(e))):
                    raise
                time.sleep(min(60, 2 ** tries * self.pause))

    # ---- reading

    def look(self):
        """Is there something new from the app? Raises Gone when the session was removed, OSError when the network fell."""
        rows = [l.split("\t") for l in self.git("ls-remote", "origin", self.inbox, "refs/heads/mk-out/*", key=True, timeout=60).decode().splitlines() if "\t" in l]
        now, tips = time.time(), {ref: sha for sha, ref in rows}
        if self.inbox not in tips:
            raise Gone()
        for ref, sha in tips.items():
            if ref != self.out and ref.startswith("refs/heads/mk-out/") and self.others.get(ref, ("", 0))[0] != sha:
                self.others[ref] = (sha, now if ref in self.others else 0)
        return tips[self.inbox] != self.seen

    def busy(self):
        """How many sessions of this repository write now (this one is one of them)."""
        return 1 + sum(1 for _, at in self.others.values() if time.time() - at < 120)

    def commands(self, after):
        """The app's commands with a number above `after`, in order."""
        self.git("fetch", "-q", "--depth", "1", "origin", "+%s:refs/mk/in" % self.inbox, key=True)
        names = self.git("ls-tree", "--name-only", "refs/mk/in", "in/").decode().split()
        found = []
        for name in sorted(names):
            number = name.rsplit("/", 1)[-1]
            if number.isdigit() and int(number) > after:
                try:
                    found.append(dict(self.box.unpack(name, self.git("cat-file", "blob", "refs/mk/in:" + name)), seq=int(number)))
                except (ValueError, OSError):
                    found.append({"op": "broken", "seq": int(number)})   # not from the app: nothing is done with it
        self.seen = self.git("rev-parse", "refs/mk/in").decode().strip()
        return found

    def file(self, name):
        """A file he attached: f/<command>/<n>."""
        return self.box.open(name, self.git("cat-file", "blob", "refs/mk/in:" + name))

    # ---- writing

    def back(self):
        """What an earlier job of this session left. False: this is the first one."""
        got = self.sure("ls-remote", "origin", self.out).decode().strip()
        if not got:
            return False
        self.sure("fetch", "-q", "--depth", "1", "origin", "+%s:refs/mk/out" % self.out)
        self.git("read-tree", "refs/mk/out")
        self.there = self.git("rev-parse", "refs/mk/out").decode().strip()
        return True

    def names(self, folder):
        return self.git("ls-files", folder).decode().split()

    def read(self, name):
        return self.box.unpack(name, self.git("cat-file", "blob", ":" + name))

    def raw(self, name):
        return self.box.open(name, self.git("cat-file", "blob", ":" + name))

    def put(self, name, thing=None, raw=None):
        body = self.box.close(name, raw) if raw is not None else self.box.pack(name, thing)
        with self.lock:
            sha = self.git("hash-object", "-w", "--stdin", data=body).decode().strip()
            self.git("update-index", "--add", "--cacheinfo", "100644,%s,%s" % (sha, name))
            self.dirty = True

    def drop(self, name):
        with self.lock:
            self.git("update-index", "--index-info", data=b"0 %s\t%s\n" % (b"0" * 40, name.encode()))
            self.dirty = True

    def due(self):
        return self.dirty and time.time() - self.sent_at >= self.gap * self.busy()

    def send(self):
        """One commit with everything, in place of the one before. False: it did not arrive (it stays to be sent)."""
        with self.sending:
            return self._send()

    def _send(self):
        with self.lock:
            tree = self.git("write-tree").decode().strip()
            self.dirty = False
        try:
            commit = self.git("commit-tree", tree, "-m", "MK Master session [skip ci]").decode().strip()
            # Only in place of what this job knows: a session that was removed a moment ago does not come back to life.
            self.git("push", "-q", "--force-with-lease=%s:%s" % (self.out, self.there), "origin", commit + ":" + self.out, key=True, timeout=600)
            self.there, self.sent_at, self.trouble = commit, time.time(), ""
            return True
        except (OSError, subprocess.TimeoutExpired) as e:
            self.dirty, self.sent_at, self.trouble = True, time.time(), str(e) if isinstance(e, OSError) else type(e).__name__
            self._look_again()
            return False

    def _look_again(self):
        """A push that failed: did it arrive after all, or is the session gone?"""
        try:
            tips = dict(reversed(l.split("\t")) for l in self.git("ls-remote", "origin", self.inbox, self.out, key=True, timeout=60).decode().splitlines() if "\t" in l)
            if self.inbox in tips:
                self.there = tips.get(self.out, "")
        except (OSError, subprocess.TimeoutExpired):
            pass
