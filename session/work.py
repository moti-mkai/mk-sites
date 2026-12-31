"""The copy of the repository: how it comes in, how the work goes out.

Two folders. `store` is a bare copy owned by the user that holds the job's token: only it talks to GitHub. The working copy belongs to
the closed user (worker.py) and knows only the store. So a hook, a filter or a setting that a repository brings never runs next to the
token. The work goes out one way: publish() = commit, look for keys in everything new (guard.py), push without force to the work branch.

Files in .github/workflows are never sent from here: the job's token may not (there is no such permission for it, see
docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax, permissions), and a workflow can read every secret of the
repository. They are handed to the owner (own()), and only his press in the app adds them.
"""
import base64
import os
import re
import subprocess
import time

import guard

FLOWS = ".github/workflows"
# GitHub refuses files over 100 MiB (docs.github.com/en/repositories/working-with-files/managing-large-files, read 2026-12-23).
MAX_FILE = 100 * 1024 * 1024
MAX_SAVED = 90 * 1024 * 1024
# A very large history takes minutes to copy: above this the newest commits come first (fetch=... brings more). Our own number, no source.
BIG_KB = 500_000


def key_env(address, token):
    """The environment of a git command. The token travels here and never in an argument or a file of a repository."""
    env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "LANG", "HTTPS_PROXY", "https_proxy", "NO_PROXY", "no_proxy", "SSL_CERT_FILE", "GIT_SSL_CAINFO")}
    env.update(GIT_TERMINAL_PROMPT="0", GIT_CONFIG_NOSYSTEM="1", GIT_LFS_SKIP_SMUDGE="1", LC_ALL="C.UTF-8")
    if token and address.startswith("http"):
        host = "/".join(address.split("/")[:3]) + "/"
        words = base64.b64encode(("x-access-token:" + token).encode()).decode()
        env.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="http.%s.extraheader" % host, GIT_CONFIG_VALUE_0="AUTHORIZATION: basic " + words)
    return env


AWAY = re.compile(r"could not resolve|timed out|timeout|connection (?:was )?(?:reset|refused|closed)|unable to access|early eof|unexpected disconnect|RPC failed|"
                  r"remote end hung up|internal server error|HTTP 5\d\d|does not appear to be a git repository", re.I)


class NoBranch(Exception):
    pass


class Work:
    pause = 2.0          # seconds before the second try of something the network refused

    def __init__(self, folder, worker, spec, address, token):
        self.w, self.spec, self.address, self.token = worker, spec, address, token
        self.store = os.path.join(folder, "store.git")
        self.base, self.branch, self.default = spec["base"], spec["work"], spec.get("default", "")
        if self.branch == self.default and not spec.get("directDefault"):
            raise NoBranch("the default branch is not worked on without the owner's yes")

    # ---- the side that holds the token

    def s(self, *args, key=False, check=True, data=None, timeout=3000):
        for tries in range(6 if key else 1):
            p = subprocess.run(["git", "-C", self.store] + list(args), input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               env=key_env(self.address, self.token if key else ""), timeout=timeout)
            if p.returncode == 0 or not AWAY.search(p.stderr.decode("utf-8", "replace")):
                break
            time.sleep(min(60, 2 ** tries * self.pause))    # the network fell, or GitHub has a bad minute
        if check and p.returncode != 0:
            words = p.stderr.decode("utf-8", "replace")[-500:]
            raise RuntimeError("git %s: %s" % (args[0], guard.hide(words, [self.token])))
        return p

    def st(self, *args):
        return self.s(*args).stdout.decode("utf-8", "replace").strip()

    def tip(self, branch):
        """What GitHub has on a branch, as last read ("" = the branch is not there)."""
        p = self.s("rev-parse", "-q", "--verify", "refs/heads/" + branch, check=False)
        return p.stdout.decode().strip() if p.returncode == 0 else ""

    def look(self):
        """Reads the two branches from GitHub into the store."""
        there = {l.split("\t")[1] for l in self.s("ls-remote", "--heads", "origin", key=True).stdout.decode("utf-8", "replace").splitlines() if "\t" in l}
        wanted = [b for b in dict.fromkeys([self.base, self.branch]) if "refs/heads/" + b in there]
        if not wanted:
            raise NoBranch("branch %s is not in the repository" % self.base)
        first = not os.path.exists(os.path.join(self.store, "mk-read"))
        depth = ["--depth", "50"] if first and self.spec.get("sizeKb", 0) > BIG_KB else []
        self.s("fetch", "-q", "--no-tags", *depth, "origin", *["+refs/heads/%s:refs/heads/%s" % (b, b) for b in wanted], key=True)
        if self.branch not in wanted and self.tip(self.branch):
            self.s("update-ref", "-d", "refs/heads/" + self.branch)   # it was deleted on GitHub (merged, for example)
        with open(os.path.join(self.store, "mk-read"), "w"):
            pass

    def fetch(self, names):
        """More branches or tags, or "all" (the whole history), at the model's request. Answers in words."""
        if names.strip() == "all":
            shallow = ["--unshallow"] if os.path.exists(os.path.join(self.store, "shallow")) else []
            p = self.s("fetch", "-q", *shallow, "--tags", "origin", "+refs/heads/*:refs/heads/*", key=True, check=False)
        else:
            refs = []
            for name in names.replace(",", " ").split():
                if name.startswith("-") or self.s("check-ref-format", "refs/heads/" + name, check=False).returncode != 0:
                    return "not a name of a branch or a tag: " + name
                branch = self.s("ls-remote", "--heads", "origin", "refs/heads/" + name, key=True, check=False).stdout
                refs.append(("+refs/heads/%s:refs/heads/%s" if branch.strip() else "+refs/tags/%s:refs/tags/%s") % (name, name))
            p = self.s("fetch", "-q", "--no-tags", "origin", *refs, key=True, check=False)
        self.w.git("fetch", "-q", "--tags", "origin", check=False)
        return "fetched" if p.returncode == 0 else "could not fetch: " + guard.hide(p.stderr.decode("utf-8", "replace")[-300:], [self.token])

    def open(self, saved=None):
        """The working copy, ready. `saved` = the unfinished work of an earlier job (saved()). Answers what the model should know about it, or ""."""
        if not os.path.isdir(self.store):
            os.makedirs(self.store)
            self.s("init", "-q", "--bare", "--template=", "--initial-branch=mk-none")
            self.s("remote", "add", "origin", self.address)
        self.look()
        if not self.w.exists(".git"):
            self.w.run(["git", "clone", "-q", "--no-checkout", "file://" + self.store, self.w.repo], check=True, timeout=3000)
            start = "origin/" + (self.branch if self.tip(self.branch) else self.base)
            self.w.git("checkout", "-q", "-B", self.branch, "--no-track", start)
            self.w.git("config", "user.name", self.spec.get("name") or "MK Master")
            self.w.git("config", "user.email", self.spec.get("email") or "mk-master@users.noreply.github.com")
        return self._restore(saved) if saved else ""

    def _restore(self, saved):
        path = os.path.join(self.store, "mk-saved")
        with open(path, "wb") as f:
            f.write(saved)
        # It stands on commits that were on GitHub then. Since then the branch may have been merged and deleted: GitHub still gives a commit by its name for a while.
        for n, sha in enumerate(re.findall(rb"(?m)^-([0-9a-f]{40,64})", saved.split(b"\n\n", 1)[0])):
            sha = sha.decode()
            if self.s("cat-file", "-e", sha, check=False).returncode != 0 and self.s("fetch", "-q", "--no-tags", "origin", sha, key=True, check=False).returncode == 0:
                self.s("update-ref", "refs/mk/had-%d" % n, sha)
                self.w.git("fetch", "-q", "origin", "refs/mk/had-%d" % n)
        got = self.w.git("fetch", "-q", path, "+refs/mk/saved:refs/mk/saved", check=False).returncode == 0
        os.remove(path)
        if not got:
            return ("Work of an earlier request that was not on GitHub could not be brought back: the commits under it are not on GitHub any more (the branch was merged or deleted there). "
                    "The files here are those of the branch now. If something of that work is still missing, do it again and tell the owner so.")
        self.w.git("reset", "-q", "--hard", "refs/mk/saved")
        self.w.git("reset", "-q", "--mixed", "refs/mk/saved^")
        return self._follow(self.w.text("log", "-1", "--format=%s", "refs/mk/saved").partition(" ")[2])

    def renew(self):
        """Before a new request: what came to the branch from elsewhere (an undo in the app, the owner's own push) comes in."""
        old = self.tip(self.branch)
        self.look()
        self.w.git("fetch", "-q", "--prune", "origin")
        return self._follow(old)

    def _holds(self, commit, part):
        return self.w.git("merge-base", "--is-ancestor", part, commit, check=False).returncode == 0

    def _replay(self, old):
        """The commits that are only here, on top of what GitHub has now. What was on the branch (`old`) and was taken off there does not come back with them."""
        there = self.tip(self.branch)
        onto = "origin/" + (self.branch if there else self.base)
        off = old and not (there and self._holds(there, old))
        done = self.w.git("-c", "core.hooksPath=/dev/null", "rebase", "-q", "--autostash", *(["--onto", onto, old] if off else [onto]), check=False).returncode == 0
        if not done:
            self.w.git("rebase", "--abort", check=False)
        return done

    def _follow(self, old):
        """The branch on GitHub was `old` ("" = not there) when this copy last knew it. Brings the copy to what it is now; answers what the model should know."""
        there = self.tip(self.branch)
        if there == old or not (there or self.tip(self.base)):
            return ""
        if old and not (there and self._holds(there, old)):
            now = "origin/" + (self.branch if there else self.base)
            what = "Commits were taken off the work branch on GitHub" if there else "The work branch is not on GitHub any more (merged or deleted there)"
            if self._replay(old):
                return "%s. The files here are those of %s now, with only what was not sent yet on top." % (what, now)
            return "%s, and what is not sent yet collides with %s. Bring it over (git rebase --onto %s %s) before going on; do not bring back what was taken off." % (what, now, now, old[:10])
        if self._holds("HEAD", there):
            return ""
        for path in self.flows(there):   # what the owner added himself from the card is the same here and there
            if self.w.git("show", "%s:%s" % (there, path), check=False).stdout == self.w.read(path):
                if self.w.git("cat-file", "-e", "HEAD:" + path, check=False).returncode == 0:
                    self.w.git("checkout", "-q", "HEAD", "--", path)
                else:
                    self.w.fs("delete", path=path)
        if self.dirty() or self.unsent(there):
            return "The branch changed on GitHub (%s) and there is unsent work here. Merge origin/%s before going on." % (there[:10], self.branch)
        self.w.git("reset", "-q", "--hard", there)
        return "The branch changed on GitHub since the last request; the files here are the newest ones now."

    # ---- the working copy

    def head(self):
        return self.w.text("rev-parse", "HEAD")

    def dirty(self):
        return bool(self.w.text("status", "--porcelain"))

    def loose(self):
        """What is changed and not committed, as git says it (without the workflow files, which wait for the owner)."""
        return self.w.text("status", "--porcelain", "--", ".", ":(exclude)" + FLOWS)

    def unsent(self, there=None):
        there = there or self.tip(self.branch) or self.tip(self.base)
        return self.w.text("rev-list", "--count", there + "..HEAD") != "0"

    def commit(self, message):
        self.w.git("add", "-A", "--", ".", ":(exclude)" + FLOWS)
        if self.w.git("diff", "--cached", "--quiet", check=False).returncode != 0:
            self.w.git("-c", "core.hooksPath=/dev/null", "-c", "commit.gpgSign=false", "commit", "-q", "-F", "-", data=(message.strip() or "Changes by MK Master").encode())

    def flows(self, against):
        """The workflow files that are different here (also not committed, also new) from commit `against`."""
        rows = self.w.git("diff", "--name-only", "-z", "--no-renames", against, "--", FLOWS).stdout + self.w.git("ls-files", "-o", "-z", "--exclude-standard", "--", FLOWS).stdout
        return sorted({p for p in rows.decode("utf-8", "replace").split("\0") if p})

    def own(self):
        """Workflow files that wait for the owner: [{path, text}] (text None = to be deleted)."""
        there = self.tip(self.branch) or self.tip(self.base)
        found = []
        for path in self.flows(there):
            data = self.w.read(path)
            found.append({"path": path, "text": None if data is None else data.decode("utf-8", "replace")})
        return found

    def saved(self, last=""):
        """(a mark, bytes) of all the work that is not on GitHub yet, committed or not; (mark, None) when nothing changed since `last`."""
        extra = {"GIT_INDEX_FILE": os.path.join(self.w.repo, ".git", "mk-index")}
        self.w.git("read-tree", "HEAD", extra=extra)
        self.w.git("add", "-A", extra=extra)
        tree = self.w.git("write-tree", extra=extra).stdout.decode().strip()
        mark = self.head() + ":" + tree
        if mark == last:
            return mark, None
        there = self.tip(self.branch) or self.tip(self.base)
        if self.head() == there and tree == self.w.text("rev-parse", "HEAD^{tree}"):
            return mark, b""      # everything is on GitHub
        known = ["^" + t for t in dict.fromkeys([self.tip(self.branch), self.tip(self.base)]) if t]
        commit = self.w.git("commit-tree", tree, "-p", "HEAD", "-m", ("unfinished " + self.tip(self.branch)).strip()).stdout.decode().strip()     # _restore reads it
        self.w.git("update-ref", "refs/mk/saved", commit)
        return mark, self.w.git("bundle", "create", "-q", "-", "refs/mk/saved", *known).stdout

    # ---- out

    def publish(self, message, allowed):
        """{pushed, head} or {findings: [...]} or {problem: text}."""
        self.commit(message)
        known = self.tip(self.branch)
        start = known or self.tip(self.base)
        force = False
        for attempt in range(4):
            if self.head() == start:
                return {"pushed": False, "head": start}
            if force or self._own_flows(start):
                self._without_flows(start, message)
                if self.head() == start:
                    return {"pushed": False, "head": start}
            self._take(start)
            big = self._big(start)
            if big:
                return {"problem": "GitHub refuses files over 100 MB: %s. Take them out of the commits (git reset --soft, .gitignore) and save again" % ", ".join(big[:5])}
            findings = self._check(allowed)
            if findings:
                # The key may only be in an earlier commit of the unsent work: one commit of the end result has no trace of it.
                net = self.s("diff", "--no-color", "--no-ext-diff", "--no-textconv", self.st("merge-base", start, "refs/mk/new"), "refs/mk/new").stdout.decode("utf-8", "replace")
                if attempt or guard.in_patch(net, allowed):
                    return {"findings": findings}
                self.w.git("reset", "-q", "--soft", self.w.text("merge-base", start, "HEAD"))
                self.commit(message)
                continue
            # A branch that was put back to an older commit would take the push, and with it everything that was taken off. So it is looked at first.
            try:
                self.look()
            except NoBranch:
                pass
            except RuntimeError as e:
                return {"problem": str(e)[-500:], "refused": True}
            p = None if self.tip(self.branch) != known else self.s("push", "-q", "origin", "refs/mk/new:refs/heads/" + self.branch, key=True, check=False)
            if p is not None and p.returncode == 0:
                self.s("update-ref", "refs/heads/" + self.branch, "refs/mk/new")
                self.w.git("fetch", "-q", "origin")
                return {"pushed": True, "head": self.head()}
            words = "fetch first" if p is None else guard.hide(p.stderr.decode("utf-8", "replace"), [self.token])
            if "without `workflow" in words and not force:
                force = True          # GitHub counts also workflow files that a merge brought from another branch
                continue
            if "fetch first" not in words and "non-fast-forward" not in words:
                return {"problem": words[-500:], "refused": True}
            if p is not None:
                self.look()
            self.w.git("fetch", "-q", "--prune", "origin")
            if not self._replay(known):
                return {"problem": "somebody pushed to the branch meanwhile and the changes collide: merge origin/%s, solve the collisions, commit, and finish again" % self.branch}
            known = self.tip(self.branch)
            start = known or self.tip(self.base)
        return {"problem": "the branch keeps changing on GitHub", "refused": True}

    def _own_flows(self, start):
        """Workflow files changed in the unsent commits, but not those that are the same on the base branch (a merge brought them)."""
        names = self.w.text("diff", "--name-only", "--no-renames", start, "HEAD", "--", FLOWS).splitlines()
        return [n for n in names if self.w.text("ls-tree", "HEAD", "--", n) != (self.w.text("ls-tree", "origin/" + self.base, "--", n) if self.tip(self.base) else "")]

    def _without_flows(self, start, message):
        """The unsent commits become one, without the workflow files; those stay in the folder and wait for the owner (own())."""
        base = self.w.text("merge-base", start, "HEAD")
        words = self.w.text("log", "--reverse", "--format=%B", base + "..HEAD")
        self.w.git("reset", "-q", "--soft", base)
        self.w.git("reset", "-q", base, "--", FLOWS, check=False)
        if self.w.git("diff", "--cached", "--quiet", check=False).returncode != 0:
            self.w.git("-c", "core.hooksPath=/dev/null", "-c", "commit.gpgSign=false", "commit", "-q", "-F", "-", data=(words or message).encode())

    def _take(self, start):
        """The new commits come into the store as data (a bundle), so nothing of the working copy runs on this side."""
        data = self.w.git("bundle", "create", "-q", "-", "HEAD", "^" + start).stdout
        path = os.path.join(self.store, "mk-new")
        with open(path, "wb") as f:
            f.write(data)
        self.s("fetch", "-q", "--no-tags", path, "+HEAD:refs/mk/new")
        os.remove(path)

    def _big(self, start):
        rows = self.s("rev-list", "--objects", "refs/mk/new", "^" + start).stdout
        sizes = self.s("cat-file", "--batch-check=%(objectsize) %(rest)", data=rows).stdout.decode("utf-8", "replace").splitlines()
        return [l.split(" ", 1)[1] for l in sizes if " " in l and l.split(" ", 1)[0].isdigit() and int(l.split(" ", 1)[0]) >= MAX_FILE]

    def _check(self, allowed):
        new = ["refs/mk/new", "--not", "--branches"]
        patch = self.s("log", "-p", "--diff-merges=dense-combined", "--no-color", "--no-ext-diff", "--no-textconv", "--format=", *new).stdout.decode("utf-8", "replace")
        found = guard.in_patch(patch, allowed)
        for line in self.s("log", "--format=%B", *new).stdout.decode("utf-8", "replace").splitlines():
            found += [{"file": "", "line": 0, "what": what, "mark": guard.mark(v)} for what, v in guard.in_text(line) if guard.mark(v) not in allowed]
        return found

    def merged(self, before, after):
        """The newest commits of other branches that came in between two commits ("bring in what is new on main"): not this work's own."""
        if not before or not after or before == after:
            return []
        others = [r for r in self.st("for-each-ref", "--format=%(refname)", "refs/heads").splitlines() if r != "refs/heads/" + self.branch]
        rows = [l.split(" ") for l in self.st("rev-list", "--parents", after, "^" + before).splitlines()]
        own = set(self.st("rev-list", after, "^" + before, "--not", *others).splitlines())
        parents = {p for r in rows if r[0] not in own for p in r[1:]}
        return [r[0] for r in rows if r[0] not in own and r[0] not in parents][:5]

    def changed(self, before, after, merged=()):
        """(files, lines added, lines removed) between two commits, without what came from other branches."""
        if not before or not after or before == after:
            return 0, 0, 0
        if merged:
            differ = [set(self.w.text("diff", "--name-only", "--no-renames", c, after).splitlines()) for c in [before, *merged]]
            rows = [l.split("\t") for l in self.w.text("diff", "--numstat", "--no-renames", merged[0], after).splitlines()]
            rows = [r for r in rows if r[-1] in set.intersection(*differ)]
        else:
            rows = [l.split("\t") for l in self.w.text("diff", "--numstat", before, after).splitlines()]
        return len(rows), sum(int(r[0]) for r in rows if r[0].isdigit()), sum(int(r[1]) for r in rows if len(r) > 1 and r[1].isdigit())
