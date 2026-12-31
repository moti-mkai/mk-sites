"""One session: takes the owner's requests one after the other, works on each with the model until it is done, and says how it goes.

Everything that must live on is in the mailbox (post.py) after every step, so another computer goes on from the last finished step:
  state            what was handled, the session's own data, where the history begins (after a summary)
  m/<task>/<n>     one message each, never changed once written (the app reads each one once)
  saved            the work that is not on GitHub yet (work.saved()), at most every two minutes and at the end of a request
  view             the small thing the app reads all the time
"""
import base64
import json
import re
import subprocess
import threading
import time

import box
import guard
import model as models
import tools as hands
from place import Place, secrets as own_secrets
from post import Gone
from work import AWAY, MAX_SAVED, NoBranch, Work

SAVE_EVERY = 120
ALIVE_EVERY = 60
# GitHub does not take the push of this job, and will not in a minute either: a rule of the repository, or a key that may not write.
REFUSED = re.compile(r"GH013|GH006|protected branch|rule violations|Permission to .* denied|error: 403|pre-receive hook declined", re.I)
NOTE = "[Automatic note of the app, not the owner's words] "


class Stop(models.Stopped):
    """The owner pressed stop."""


class Move(models.Stopped):
    """This computer is replaced now (GitHub ends a job after 6 hours); the next one goes on."""


class Unread(Exception):
    """What an earlier job saved could not be read. To go on would mean to write an empty session over it. `away`: the network fell, and the next job may succeed."""
    def __init__(self, words, away=True):
        super().__init__(words)
        self.away = away


class Session:
    def __init__(self, post, folder, make_worker, env, ends, idle, address, log=print):
        self.post, self.folder, self.make_worker, self.env, self.ends, self.idle, self.address, self.log = post, folder, make_worker, env, ends, idle, address, log
        self.lock, self.queue, self.gone, self.closing = threading.RLock(), [], False, False
        self.view = {"v": 1, "state": "starting", "live": "", "doing": None, "wait": None}
        self.fresh, self.told, self.looked = True, 0.0, 0.0
        self.state = {"v": 1, "taken": 0, "open": None, "task": None, "counts": {}, "from": [0, 0], "summary": "", "allowed": [], "saved": "", "starts": 0, "place": None}
        self.history, self.worker, self.work, self.model, self.tools, self.system, self.saved_at, self.pictures = [], None, None, None, None, "", 0.0, {}
        self.words_of_owner, self.place, self.moved = "", None, ""

    # ---- the mailbox side: runs beside the work, so a stop or a message is seen while the model writes or a command runs

    def pulse(self):
        while not self.closing:
            try:
                self.look()
                self.flush()
            except Exception as e:   # the network may fall for a while; the work goes on
                self.log("mailbox: %s" % type(e).__name__)
                time.sleep(2)
            time.sleep(0.25)

    def look(self, every=3.0):
        if self.gone or time.time() - self.looked < every:
            return
        self.looked = time.time()
        try:
            if self.post.look():
                self.collect()
        except Gone:
            self.gone = True

    def collect(self):
        with self.lock:
            last = max([self.state["taken"]] + [c["seq"] for c in self.queue])
            self.queue += self.post.commands(last)

    def flush(self, now=False):
        with self.lock:
            due = self.fresh or (self.view["state"] == "working" and time.time() - self.told > ALIVE_EVERY)
            if not now and not (time.time() - self.post.sent_at >= self.post.gap * self.post.busy() and (due or self.post.dirty)):
                return True
            self.fresh, self.told = False, time.time()
            view = dict(self.view, taken=self.state["taken"], task=self.state["task"], counts=self.state["counts"], at=int(time.time()), part=self.env.get("part"))
            self.post.put("view", view)
        return self.post.send()

    def show(self, **k):
        with self.lock:
            self.view.update(k)
            self.fresh = True

    def keep(self):
        """The state goes out together with the messages written since the last time (one commit)."""
        with self.lock:
            self.post.put("state", self.state)
            self.fresh = True

    def arrive(self, seconds=120):
        """What was said must be there before this computer goes, or before the owner is told that it is done."""
        until = time.time() + seconds
        while not self.flush(now=True) and time.time() < until and not self.gone:
            if REFUSED.search(self.post.trouble):
                break
            time.sleep(2)
        if self.post.trouble and not self.gone:
            words = " ".join(self.post.trouble.split())
            said = REFUSED.search(words)
            self.log("MK-FAIL: send: %s" % words[max(0, (said.start() if said else len(words)) - 60):][:280])

    # ---- commands

    def next(self):
        with self.lock:
            return self.queue[0] if self.queue else None

    def took(self, command):
        with self.lock:
            self.queue.remove(command)
            self.state["taken"] = max(self.state["taken"], command["seq"])

    def mine(self):
        """The commands that belong to the request that runs now: everything before the next request."""
        with self.lock:
            at = next((n for n, c in enumerate(self.queue) if c["op"] == "task"), len(self.queue))
            return self.queue[:at]

    def stopped(self):
        return self.gone or any(c["op"] == "stop" for c in self.mine())

    def tick(self):
        if self.stopped():
            raise Stop()
        if time.time() > self.ends + 600:
            raise Move()

    # ---- the run of this computer

    def run(self):
        """"more" = the next job must go on; "" = finished."""
        try:
            if self.post.back():
                self.state.update(self.post.read("state"))
        except box.Broken:
            raise
        except (OSError, ValueError, subprocess.SubprocessError) as e:
            away = isinstance(e, subprocess.TimeoutExpired) or bool(AWAY.search(str(e)))
            raise Unread(("%s: %s" % (type(e).__name__, e))[-300:] if isinstance(e, OSError) else type(e).__name__, away)
        try:
            self.collect()        # only now, with the number of what was handled already
            threading.Thread(target=self.pulse, daemon=True).start()
            self.state["starts"] += 1
            self.keep()
            if not self.flush(now=True) and REFUSED.search(self.post.trouble):
                return ""       # nothing that is done here could reach him: not a minute more (the reason is said in `finally`)
            return self._run()
        except SystemExit:          # cancelled (main.py)
            self._save(always=True)
            raise
        except Exception as e:      # also an error of our own: the same step on the next machine would end the same way, and each costs him minutes
            self.fail("repo" if isinstance(e, NoBranch) else "runner", str(e) or type(e).__name__)
            return ""
        finally:
            self.closing = True
            if not self.gone:
                with self.lock:
                    self.view["state"] = "ended" if self.view["state"] != "moving" else "moving"
                    self.keep()
                self.arrive()

    def fail(self, code, words):
        """Something outside the model's work is broken: whatever request waits is told so, and nothing is tried again and again."""
        words = guard.hide(words, self.env["secrets"])[:1000]
        self._save(always=True)
        self.log("ended: %s" % code)
        with self.lock:
            waiting = next((c for c in self.queue if c["op"] in ("task", "message")), None)
            if waiting is not None:
                self.state["task"] = {"seq": waiting["seq"], "state": "working"}
                self.state["taken"] = max(self.state["taken"], waiting["seq"])
            if self.state["task"] and self.state["task"]["state"] == "working":
                self.state["task"].update(state="failed", code=code, words=words)
            self.show(live="", doing=None, wait=None, trouble=words)

    def _one(self):
        """He pressed "try again" before any machine had begun the request (GitHub gave none): it is one request, not one and then "go on". And with
        another model in between, the machine holds the key of the newest one only: that is the model he wants now."""
        with self.lock:
            tasks = [c for c in self.queue if c["op"] == "task"]
            for first in tasks:
                again = [c for c in tasks if c.get("goOn") and c.get("since") == first["seq"]]
                if again:
                    again[-1].update(text=first.get("text"), files=first.get("files") or [], files_of=first["seq"], goOn=False)
                    for c in [first] + again[:-1]:
                        self.took(c)
                    break
            tasks = [c for c in self.queue if c["op"] == "task"]
            newest = next((c["model"] for c in reversed(tasks) if c.get("model") and not self._other_key(c["model"])), None)
            for c in tasks if newest else []:
                if self._other_key(c["model"]) and c["seq"] < max(t["seq"] for t in tasks if t["model"] is newest):
                    c["model"] = newest
            task = self.state["task"]
            if newest and task and task["state"] == "working" and self._other_key(task["spec"]):
                task["spec"] = newest

    def _run(self):
        self._one()
        if self.state["open"] is None:
            first = next((c for c in self.queue if c["op"] == "open"), None)
            if first is None:
                raise ValueError("the session was not opened by the app (or its key does not fit)")
            self.took(first)
            self.state["open"] = first
        spec, task = self.state["open"], self.state["task"]
        if task and task["state"] == "working" and self.state["starts"] > 4:
            raise RuntimeError("the computer was lost four times in a row on the same step")
        waiting = task["spec"] if task and task["state"] == "working" else next((c["model"] for c in self.queue if c["op"] == "task"), None)
        if waiting and self._other_key(waiting):
            return ""     # the app has already started a job that holds the key of this model
        self.worker = self.make_worker()
        self.work = Work(self.folder, self.worker, spec, self.address, self.env["token"])
        self.place = Place(self.worker)
        self._placed()
        self.show(state="starting", doing={"tool": "", "word": "copy"})
        self.moved = self.work.open(self.post.raw("saved") if self.post.names("saved") else None)
        self.tools = hands.Tools(self.worker, self.work, self.env["repo"], self.env["api"], self.env["token"], self.hide,
                                 lambda line: self.show(doing=dict(self.view["doing"] or {}, line=self.hide(line))), self.stopped, lambda: self.ends + 480 - time.time())
        self.tools.open = lambda: self.place.names != []
        self._read_history()
        try:
            if task and task["state"] == "working":
                self._come_back()
                self._turn()
            return self._serve()
        except Move:
            self._save(always=True)
            self.show(state="moving", doing=None)
            return "more"

    def _serve(self):
        quiet = time.time()
        self.show(state="idle", doing=None, wait=None, live="")
        while not self.gone:
            command = self.next()
            if command is None:
                now = time.time()
                if now > quiet + self.idle or now > self.ends:
                    # Said first and looked once more: a request that came in this very moment is not left lying.
                    self.show(state="ended")
                    self.arrive()
                    self.look(every=0)
                    if self.next() is None:
                        return ""
                    self.show(state="idle")
                time.sleep(0.2)
                continue
            if command["op"] in ("task", "message"):
                if command.get("model") and self._other_key(command["model"]):
                    return ""
                self._begin(command)
                self._turn()
            elif command["op"] == "allow":
                self._allow(command)
                self.took(command)       # after it: the app takes "handled" for "sent, and this is how it ended"
                self.keep()
            else:
                self.took(command)       # a stop with nothing to stop, or something that is not ours
                self.keep()
            quiet = time.time()
            self.show(state="idle", doing=None, wait=None, live="")
            self.arrive()
        return ""

    def _placed(self):
        """What he prepared for the repository holds from here on: the network rule first, before anything runs."""
        place = self.state.get("place") or {}
        guard.OWN[:] = own_secrets(place)
        self.place.set(place)

    def _prepare(self):
        """The set-up script, once on each machine and again when he changed it."""
        if not self.place.waits():
            return
        self.show(doing={"tool": "", "word": "setup"})
        wrong = self.place.setup(lambda line: self.show(doing=dict(self.view["doing"] or {}, line=self.hide(line))), self.stopped, self.ends + 480 - time.time())
        self.show(doing=None)
        self.tick()
        if wrong:
            self.add({"role": "user", "note": True, "text": NOTE + "The owner's set-up script for this repository failed. Go on without it if you can, and tell him in one plain sentence what is wrong in it. " + self.hide(wrong)})

    def _other_key(self, spec):
        return bool(spec.get("key")) and spec["key"] != self.env["key_name"]

    def _system(self, spec):
        with open(self.env["prompt"], encoding="utf-8") as f:
            text = f.read()
        rules = []
        for name in ("AGENTS.md", "CLAUDE.md", ".github/copilot-instructions.md"):
            data = self.worker.read(name)
            if data and data not in [r[1] for r in rules]:
                rules.append((name, data))
        public = "- This repository is public: files, commit messages and the work branch are open to everybody. Nothing private of the owner goes there.\n" if spec.get("public") else ""
        text = text.format(cpu=self.env["cpu"], ram=self.env["ram"], repo=self.env["repo"], kind="public" if spec.get("public") else "private", folder=self.worker.repo,
                           branch=spec["work"], base=spec["base"], default=spec.get("default") or spec["base"], api=self.env["api"].rstrip("/"), public=public, reach=self.place.reach(), words=spec.get("words") or "")
        return text.strip() + "".join("\n\n# Instructions of the repository (%s)\n%s" % (n, d.decode("utf-8", "replace")[:60_000]) for n, d in rules)

    def hide(self, text):
        return guard.hide(text, self.env["secrets"] + guard.OWN)

    # ---- history

    def _read_history(self):
        from_task, from_n = self.state["from"]
        self.history = []
        if self.state["summary"]:
            self.history.append({"role": "user", "text": NOTE + "The earlier work of this session, in short:\n" + self.state["summary"]})
        for name in sorted(self.post.names("m/")):
            _, task, n = name.split("/")
            if (int(task), int(n)) >= (from_task, from_n):
                m = self.post.read(name)
                for f in m.get("files") or []:
                    self._bring(f)
                self.history.append(dict(m, at=[int(task), int(n)]))

    def add(self, message):
        """A new message of the history, and of what the app will show."""
        task = str(self.state["task"]["seq"])
        with self.lock:
            n = self.state["counts"].get(task, 0)
            self.post.put("m/%06d/%05d" % (int(task), n), message)
            self.state["counts"][task] = n + 1
            for old in sorted(self.state["counts"], key=int)[:-30]:
                del self.state["counts"][old]
            self.state["starts"] = 1
            self.history.append(dict(message, at=[int(task), n]))
            self.view["live"] = ""
            self.keep()

    def _bring(self, f):
        """A file he attached stands beside the repository, so it is not saved into it by mistake."""
        try:
            data = self.post.file(f["at"])
        except (OSError, ValueError):
            return
        self.worker.fs("put", path=f["path"], data=base64.b64encode(data).decode())
        if f.get("type", "").startswith("image/") and len(data) < 10_000_000:
            self.pictures[f["at"]] = {"type": f["type"], "data": base64.b64encode(data).decode()}

    def _owner(self, command):
        """The owner's words as a message; his files are put in place and named."""
        files = []
        for n, f in enumerate(command.get("files") or []):
            safe = "".join(c if c.isalnum() or c in "._- " else "_" for c in f["name"])[-120:].strip(". ") or "file"
            files.append({"name": f["name"], "type": f.get("type") or "", "at": "f/%06d/%d" % (command.get("files_of") or command["seq"], n), "path": "%s/attached/%d-%s" % (self.worker.home, command["seq"], safe)})
        for f in files:
            self._bring(f)
        text = command.get("text") or ""
        if files:
            text += "\n\n[Attached files: %s]" % ", ".join(f["path"] for f in files)
        return {"role": "user", "text": text, "files": files, "from": command["seq"]}

    def _sent(self):
        """The history as the model gets it."""
        return [dict(m, pictures=[self.pictures[f["at"]] for f in m["files"] if f["at"] in self.pictures]) if m.get("files") else m for m in self.history]

    # ---- a request

    def _begin(self, command):
        self.show(state="working", doing=None)
        note = " ".join(filter(None, (self.moved, self.work.renew())))
        self.moved = ""
        before = self.work.tip(self.work.branch) or self.work.tip(self.work.base)
        with self.lock:
            # `since`: a request whose end the app never heard. What it changed belongs to the card of this one.
            starts = self.state.setdefault("befores", {})
            before = starts.get(str(command.get("since"))) or before
            starts[str(command["seq"])] = before
            for old in sorted(starts, key=int)[:-30]:
                del starts[old]
            spec = command.get("model") or (self.state["task"] or {}).get("spec")
            if "place" in command:
                self.state["place"] = command["place"]
            self.state["task"] = {"seq": command["seq"], "state": "working", "spec": spec, "before": before, "after": before}
            self.took(command)
        message = self._owner(command)
        if note:
            message["text"] = NOTE + note + "\n\n" + message["text"]
        self.add(message)

    def _come_back(self):
        """Another computer took over in the middle: what was running when the first one went has no answer."""
        last = next((m for m in reversed(self.history) if m["role"] == "assistant"), None)
        answered = {m["id"] for m in self.history if m["role"] == "tool"}
        open_calls = [c for c in (last or {}).get("calls") or [] if c["id"] not in answered]
        for c in open_calls:
            self.add({"role": "tool", "id": c["id"], "name": c["name"], "text": "The computer was replaced while this ran, so how it ended is not known. The files are as they were saved up to two minutes "
                      "before that; programs that ran in the background and installed packages are gone. Look at the state (git status) and do again what is missing."})
        if not open_calls and self.state["starts"] > 1 and self.history and self.history[-1]["role"] != "user":
            self.add({"role": "user", "text": NOTE + "The work moved to a new computer. The files are here as they were saved; background programs and installed packages are gone.", "note": True})

    def _turn(self):
        task = self.state["task"]
        self.show(state="working", doing=None, wait=None)
        self.model = models.Model(self.env["keys"], task["spec"], self.tick, lambda why, s: self.show(wait={"why": why, "seconds": int(s)} if why else None))
        try:
            self._placed()
            self.system = self._system(self.state["open"])
            self._prepare()
            end = self._steps()
        except Stop:
            self._partial()
            end = {"state": "stopped"}
        except models.Refused as e:
            self._partial()
            end = {"state": "failed", "code": e.code, "status": e.status, "words": self.hide(e.words)[:1500]}
        if self.gone:
            return
        if "after" not in end:
            # What was done until the stop is his too: it goes to the work branch, unless there is a key in it.
            end.update(self._out(quiet=True))
        with self.lock:
            for c in self.mine():
                if c["op"] == "stop":
                    self.took(c)
            task.update(end)
        self._save(always=True)
        self.keep()

    def _partial(self):
        said = self.view["live"]
        if said.strip():
            self.add({"role": "assistant", "text": said, "calls": [], "finish": "cut"})
        answered = {m["id"] for m in self.history if m["role"] == "tool"}
        for m in reversed(self.history):
            if m["role"] == "assistant":
                for c in m.get("calls") or []:
                    if c["id"] not in answered:
                        self.add({"role": "tool", "id": c["id"], "name": c["name"], "text": "stopped by the owner before it ran"})
                break

    def _steps(self):
        rounds, longer, same, aside, tidy = 0, 0, {}, False, False
        while True:
            self._join()
            if time.time() > self.ends:
                raise Move()
            self.tick()
            self._fit()
            pieces = []

            def on_text(piece):
                if piece is None:
                    pieces.clear()
                else:
                    pieces.append(piece)
                self.show(live="".join(pieces))
            specs = hands.SPECS
            try:
                reply = self.model.ask(self.system, self._sent(), specs, on_text, first=str(self.state["from"]))
            except models.Refused as e:
                if e.code == "long" and self._shorten(force=True):
                    continue
                raise
            aside = aside and self.history[-1]["role"] != "user" or self.history[-1].get("aside", False)
            self.add(dict({k: v for k, v in reply.items() if v or k in ("role", "text", "calls")}, **({"aside": True} if aside else {})))
            if reply["calls"]:
                asked = False
                for c in reply["calls"]:
                    self.tick()
                    self.show(doing={"tool": c["name"], "word": self.hide(hands.brief(c["name"], c["args"]))})
                    said = self.tools.run(c["name"], c["args"])
                    asked = asked or c["name"] == "ask_owner" and said.startswith(hands.ASKED)
                    self.show(doing=None)
                    key = json.dumps([c["name"], c["args"], said[:2000].split("\n[exit code")[0]])
                    same[key] = same.get(key, 0) + 1
                    if same[key] >= 4 and same[key] % 4 == 0 and (same[key] // 4) & (same[key] // 4 - 1) == 0:   # 4, 8, 16 ...
                        said += "\n" + NOTE + "This exact action gave this exact answer %d times. Do something else." % same[key]
                    self.add(dict({"role": "tool", "id": c["id"], "name": c["name"], "text": said}, **({"aside": True} if aside else {})))
                self._save()
                if asked and not self._waits():
                    return dict(self._out(quiet=True), state="done")     # the question is his now: what was done is saved, and the turn ends
                continue
            if reply["finish"] in ("length", "max_tokens") and longer < 8:
                longer += 1
                self.add({"role": "user", "text": NOTE + "Your answer was cut by its length. Go on exactly from where it stopped.", "note": True})
                continue
            if self._waits():
                continue        # he wrote meanwhile: it joins this request
            loose = "" if tidy else self.work.loose()
            if loose:
                # Only the model knows what belongs to the work and what a test or a build left behind. The owner has his answer already: he does not see this.
                tidy = True
                self.add({"role": "user", "note": True, "aside": True, "text": NOTE + "These files are not committed. Commit what belongs to the work with a clear message; delete what only a test or a build left, "
                          "or name it in .git/info/exclude. What stays is committed as it is. The owner does not see this part: do not repeat your answer, end with the word ok.\n" + "\n".join(loose.splitlines()[:60])})
                continue
            out = self._out(quiet=rounds >= 3)
            if out.get("problem"):
                rounds += 1
                self.add({"role": "user", "text": NOTE + "The work was not saved to GitHub: " + out["problem"], "note": True})
                continue
            return dict(out, state="done")

    def _waits(self):
        return any(c["op"] == "message" for c in self.mine())

    def _join(self):
        """What he wrote while the work goes on joins at the next step."""
        for c in self.mine():
            if c["op"] == "stop":
                continue
            self.took(c)
            if c["op"] == "message":
                self.add(self._owner(c))
            elif c["op"] == "allow":
                self.state["allowed"] = sorted(set(self.state["allowed"]) | set(c.get("marks") or []))

    # ---- the work goes out

    def _out(self, quiet):
        """Sends the work to its branch. {after, files, plus, minus, own, findings?, problem?}. `quiet`: the model is not asked to put it right any more."""
        self.show(doing={"tool": "", "word": "save"})
        task = self.state["task"]
        got = self.work.publish("Changes by MK Master", self.state["allowed"])
        self.show(doing=None)
        if got.get("findings") and not quiet:
            places = "; ".join("%s, line %d (%s)" % (f["file"] or "commit message", f["line"], f["what"]) for f in got["findings"][:10])
            return {"problem": "there is what looks like a key or a secret in it: %s. If it is real, take it out (also from the commits: git reset --soft origin/%s, then commit again) and use an environment "
                    "variable. If it is only an example value, make it look like one (example, placeholder)." % (places, self.work.branch if self.work.tip(self.work.branch) else self.work.base)}
        if got.get("problem") and not quiet and not got.get("refused"):
            return {"problem": got["problem"]}
        after = self.work.tip(self.work.branch) or self.work.tip(self.work.base)
        merged = self.work.merged(task["before"], after)
        files, plus, minus = self.work.changed(task["before"], after, merged)
        end = {"after": after, "merged": merged, "files": files, "plus": plus, "minus": minus, "own": self.work.own(), "findings": got.get("findings") or []}
        if got.get("problem"):
            end["unsent"] = got["problem"][:600]
        return end

    def _allow(self, command):
        """He said about a finding: this is not a key. Exactly these values go through, and the work is sent."""
        self.state["allowed"] = sorted(set(self.state["allowed"]) | set(command.get("marks") or []))
        if self.state["task"]:
            end = self._out(quiet=True)
            with self.lock:
                self.state["task"].pop("unsent", None)
                self.state["task"].update(end)
        self._save(always=True)
        self.keep()

    def _save(self, always=False):
        """The work that is not on GitHub yet, for the case that this computer is lost."""
        if self.work is None or (not always and time.time() - self.saved_at < SAVE_EVERY):
            return
        self.saved_at = time.time()
        try:
            mark, data = self.work.saved(self.state["saved"])
        except Exception as e:
            self.log("not kept: %s" % type(e).__name__)
            return
        if data is None:
            return
        with self.lock:
            if data and len(data) <= MAX_SAVED:
                self.post.put("saved", raw=data)
            elif self.post.names("saved"):
                self.post.drop("saved")
            self.state["saved"] = mark
            self.keep()

    # ---- a long history

    def _size(self, messages):
        """About how many tokens (3 characters each: more than most models count for code, so it errs to the safe side)."""
        return sum(len(m["text"]) + sum(len(c["args"]) + 40 for c in m.get("calls") or []) + 1500 * 3 * len(m.get("files") or []) for m in messages) // 3

    def _fit(self):
        window = (self.state["task"]["spec"] or {}).get("contextTokens") or 128_000
        room = window - min(self.model.most, window // 4) - 8000 - len(self.system) // 3
        if self._size(self.history) > room * 0.85:
            self._shorten()

    def _shorten(self, force=False):
        """The old part of the history becomes a summary by the same model; the newest part stays word for word. False: nothing left to shorten."""
        total, tail, at = self._size(self.history), 0, len(self.history)
        while at > 0 and tail < total * (0.15 if force else 0.25):
            at -= 1
            tail += self._size(self.history[at:at + 1])
        while at < len(self.history) and self.history[at]["role"] == "tool":     # an answer never stands without its call
            at += 1
        old = self.history[:at]
        if at >= len(self.history):
            old, at = self.history[:-1], len(self.history) - 1
            if self.history[-1]["role"] == "tool":
                return False
        if len(old) < 2:
            return False
        self.show(doing={"tool": "", "word": "summary"})
        lines = []
        for m in old:
            words = m["text"] if len(m["text"]) < 3000 else m["text"][:1500] + "\n[...]\n" + m["text"][-1000:]
            calls = "".join("\n-> %s %s" % (c["name"], c["args"][:1500]) for c in m.get("calls") or [])
            lines.append("## %s\n%s%s" % ({"user": "owner", "assistant": "assistant", "tool": "result of " + m.get("name", "")}[m["role"]], words, calls))
        window = (self.state["task"]["spec"] or {}).get("contextTokens") or 128_000
        text = "\n\n".join(lines)
        most = int(window * (1.2 if force else 1.8))
        if len(text) > most:
            text = text[:most // 3] + "\n\n[... left out ...]\n\n" + text[-(most * 2 // 3):]
        ask = ("Summarise this work session so that you can go on without reading it again. Keep: what the owner asked, word for word where it matters; every decision and its reason; what was done, with paths; "
               "what was checked and the result; what is still open; facts about the repository that were hard to find. Leave out what is not needed any more.\n\n" + text)
        reply = self.model.ask("You write exact, complete summaries of work sessions.", [{"role": "user", "text": ask}], [], lambda piece: None)
        summary = reply["text"].strip() or "(no summary; the end of the earlier work, as it was)\n" + text[-12_000:]
        with self.lock:
            self.state["summary"] = summary
            self.state["from"] = self.history[at]["at"]
            self.keep()
        self.history = [{"role": "user", "text": NOTE + "The earlier work of this session, in short:\n" + summary}] + self.history[at:]
        self.show(doing=None)
        return True
