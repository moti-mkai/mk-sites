"""What the model can do here. Names and fields are the app's own (tools/device/*, FetchUrlTool, TodoWriteTool), so the chat shows them
with the words, chips and pictures it already has. Everything but reading this repository's own pages on GitHub runs as the closed user."""
import json
import re
import time
import urllib.error
import urllib.request

SHOWN = 30_000
DEFAULT_SECONDS = 600
# The app's own words (agent/ask/AskOwnerTool.SHOWN): it draws the buttons, and the turn ends here.
ASKED = "The question is shown to the owner with these buttons:"


def _spec(name, description, need, /, **fields):
    kinds = {k: v if isinstance(v, dict) else {"type": "string", "description": v} for k, v in fields.items()}
    return {"name": name, "description": description, "parameters": {"type": "object", "properties": kinds, "required": need}}


def _num(text):
    return {"type": "integer", "description": text}


def _yes(text):
    return {"type": "boolean", "description": text}


SPECS = [
    _spec("run_command", "Runs a bash script on this computer and returns its output and exit code. The folder and background programs stay between calls; variables do not. "
          "Long output is shortened in the middle, and the whole of it is in the file named in the answer.", ["command"],
          command="the script", timeoutSeconds=_num("longest time, default %d; give more for a long build" % DEFAULT_SECONDS),
          packages="system packages to install first (names as in apt install)", fetch="branches or tags of the repository to bring first, or \"all\" for the whole history"),
    _spec("files_read", "Reads a text file with line numbers.", ["path"], path="path in the repository, or a full path", line=_num("first line, from 1"), lines=_num("how many lines, default 1500")),
    _spec("files_list", "Lists a folder.", [], path="folder, default the repository", recursive=_yes("everything below it")),
    _spec("files_search", "Finds files by name, or text inside files. Files that git ignores are left out.", [], path="folder, default the repository", name="part of the file name, or a pattern with * and ?",
          contains="text inside the file", regex=_yes("contains is a regular expression"), lines=_num("most lines to show per file, default 20")),
    _spec("files_write", "Writes a whole text file (creates folders).", ["path", "text"], path="the file", text="the whole content", append=_yes("add at the end instead")),
    _spec("files_edit", "Replaces exact text in a file. old_string must appear exactly once, spaces included.", ["path"], path="the file", old_string="the exact text now", new_string="the new text",
          replace_all=_yes("every place"), edits={"type": "array", "description": "several replacements in this file at once", "items": {"type": "object", "properties": {
              "old_string": {"type": "string"}, "new_string": {"type": "string"}, "replace_all": {"type": "boolean"}}, "required": ["old_string", "new_string"]}}),
    _spec("files_delete", "Deletes a file or a folder.", ["path"], path="what to delete", recursive=_yes("needed for a folder that is not empty")),
    _spec("fetch_url", "Reads a web page as text, or an address of this repository in GitHub's API (issues, pull requests, checks, logs).", ["url"], url="the whole address"),
    _spec("todo_write", "The list of steps the owner sees. Send the whole list each time; only one in_progress.", ["todos"], todos={"type": "array", "items": {"type": "object", "properties": {
        "content": {"type": "string"}, "status": {"type": "string", "enum": ["pending", "in_progress", "completed"]}}, "required": ["content", "status"]}}),
    _spec("ask_owner", "Asks the owner ONE short question when only he can decide (which way, or yes / no), with 2-4 short answer buttons. It ends your turn; his answer is his next message.",
          ["question", "options"], question="one short sentence, in his language", options={"type": "array", "description": "2 to 4 short answers, the first is what you recommend", "items": {"type": "string"}}),
]

PAGE = r'''
import sys, re, html, urllib.request
r = urllib.request.urlopen(urllib.request.Request(sys.argv[1], headers={"User-Agent": "Mozilla/5.0", "Accept": "*/*"}), timeout=60)
kind, raw = r.headers.get("Content-Type") or "", r.read(8_000_000)
if b"\0" in raw[:2000]: sys.exit("this is not text (%s): download it with run_command and curl" % kind)
t = raw.decode(r.headers.get_content_charset() or "utf-8", "replace")
if "html" in kind or t.lstrip()[:1] == "<" and "xml" not in kind:
    t = re.sub(r"(?is)<(script|style|noscript|svg|head)\b.*?</\1>", " ", t)
    t = re.sub(r'(?is)<a\b[^>]*href="(https?://[^"]+)"[^>]*>(.*?)</a>', r"\2 (\1)", t)
    t = html.unescape(re.sub(r"(?s)<[^>]+>", " ", re.sub(r"(?i)<(br|/p|/div|/li|/tr|/h\d)\b[^>]*>", "\n", t)))
    t = re.sub(r"\n\s*\n+", "\n\n", re.sub(r"[ \t]+", " ", t))
sys.stdout.reconfigure(encoding="utf-8", errors="replace"); print(t.strip())
'''


class _NoKeyAbroad(urllib.request.HTTPRedirectHandler):
    """Logs answer with another address, of another host: the job's token does not go there."""
    def redirect_request(self, *a):
        new = super().redirect_request(*a)
        if new:
            new.headers.pop("Authorization", None)
            new.unredirected_hdrs.pop("Authorization", None)
        return new


class Tools:
    def __init__(self, worker, work, repo, api, token, hide, on_line, stopped, until):
        """`until()` = seconds this job still has; `hide(text)` takes keys out; `on_line` shows the last line of a running command."""
        self.w, self.work, self.repo, self.api, self.token = worker, work, repo, api.rstrip("/"), token
        self.hide, self.on_line, self.stopped, self.until = hide, on_line, stopped, until
        self.cwd = worker.repo
        self.open = lambda: True         # False: he closed the network (place.py)

    def run(self, name, args):
        """The answer in words. Never raises for something the model can put right."""
        try:
            a = json.loads(args or "{}")
            if not isinstance(a, dict):
                raise ValueError
        except ValueError:
            return "error: the arguments are not a JSON object. Send the call again."
        spec = next((s for s in SPECS if s["name"] == name), None)
        if spec is None:
            return "error: there is no tool %s here. The tools: %s" % (name, ", ".join(s["name"] for s in SPECS))
        missing = [k for k in spec["parameters"]["required"] if a.get(k) is None]
        if missing:
            return "error: missing " + ", ".join(missing)
        try:
            return self.hide(getattr(self, "_" + name)(a))
        except Exception as e:   # one broken action never ends the task
            return "error: " + self.hide("%s: %s" % (type(e).__name__, e))[:600]

    @staticmethod
    def _cut(text, most=SHOWN):
        return text if len(text) <= most else text[:most // 3] + "\n[... %d characters left out ...]\n" % (len(text) - most) + text[-(most - most // 3):]

    def _run_command(self, a):
        notes = []
        if a.get("packages"):
            code, words = self.w.install(str(a["packages"])) if self.open() else (1, "the owner closed the network of this session")
            notes.append("packages installed" if code == 0 else "the packages were not installed (code %d):\n%s" % (code, words[-1500:]))
        if a.get("fetch"):
            notes.append(self.work.fetch(str(a["fetch"])))
        wanted = float(a.get("timeoutSeconds") or DEFAULT_SECONDS)
        seconds = max(1, min(wanted, self.until()))
        began = time.time()
        code, text, folder, killed = self.w.command(str(a["command"]), self.cwd, seconds, self.on_line, self.stopped)
        if folder and self.w.run(["test", "-d", folder]).returncode == 0:
            self.cwd = folder
        shown = self._cut(text.strip("\n"))
        if len(text) > SHOWN:
            self.w.run(["tee", self.w.log], data=text.encode("utf-8", "replace"))
            notes.append("the whole output: " + self.w.log)
        if killed == "time":
            notes.append("stopped after %d seconds" % seconds + ("" if seconds >= wanted else " (this computer is replaced now; run it again)"))
        elif killed:
            notes.append("stopped by the owner")
        where = "" if self.cwd == self.w.repo else ", folder %s" % self.cwd
        return "%s\n[exit code %d, %.0f seconds%s]%s" % (shown or "(no output)", code, time.time() - began, where, "".join("\n[%s]" % n for n in notes))

    def _files_read(self, a):
        r = self.w.fs("read", **{k: a.get(k) for k in ("path", "line", "lines", "offset", "length")})
        if "error" in r:
            return "error: " + r["error"]
        more = "" if r["last"] >= r["total"] else "\n[%d of %d %s; go on from %d]" % (r["last"], r["total"], "characters" if r.get("chars") else "lines", r["last"] + (0 if r.get("chars") else 1))
        return (r["text"] or "(empty)") + more

    def _files_list(self, a):
        r = self.w.fs("list", path=a.get("path"), recursive=a.get("recursive"))
        return "error: " + r["error"] if "error" in r else self._cut(r["text"] or "(empty)") + ("" if r["total"] <= 2000 else "\n[%d in all]" % r["total"])

    def _files_search(self, a):
        r = self.w.fs("search", path=a.get("path"), name=a.get("name"), contains=a.get("contains"), regex=a.get("regex"), each=a.get("lines"))
        return "error: " + r["error"] if "error" in r else self._cut(r["text"] or "nothing found") + ("\n[%d found]" % r["total"] if r["total"] else "")

    def _files_write(self, a):
        r = self.w.fs("write", path=a["path"], text=a["text"], append=a.get("append"))
        return "error: " + r["error"] if "error" in r else "written, %d bytes" % r["bytes"]

    def _files_edit(self, a):
        edits = a.get("edits") or [a]
        if isinstance(edits, str):
            edits = json.loads(edits)
        r = self.w.fs("edit", path=a["path"], edits=[{k: e.get(k) for k in ("old_string", "new_string", "replace_all")} for e in edits])
        return "error: " + r["error"] if "error" in r else "replaced in %d place%s" % (r["replaced"], "" if r["replaced"] == 1 else "s")

    def _files_delete(self, a):
        r = self.w.fs("delete", path=a["path"], recursive=a.get("recursive"))
        return "error: " + r["error"] if "error" in r else "deleted"

    def _fetch_url(self, a):
        url = str(a["url"]).strip()
        ours = "%s/repos/%s/" % (self.api, self.repo)
        if url.startswith(ours):
            if ".." in url or re.search(r"[\s\\]", url):
                return "error: not an address"
            head = {"Authorization": "Bearer " + self.token, "Accept": "application/vnd.github+json", "User-Agent": "mk-master-session"}
            try:
                with urllib.request.build_opener(_NoKeyAbroad).open(urllib.request.Request(url, headers=head), timeout=60) as r:
                    return self._cut(r.read(20_000_000).decode("utf-8", "replace"))
            except urllib.error.HTTPError as e:
                return "error: GitHub answered %d: %s" % (e.code, e.read(500).decode("utf-8", "replace"))
        if not re.match(r"https?://", url):
            return "error: a whole address is needed (https://...)"
        p = self.w.run(["python3", "-I", "-c", PAGE, url], timeout=120)
        return self._cut(p.stdout.decode("utf-8", "replace")) if p.returncode == 0 else "error: " + p.stderr.decode("utf-8", "replace").strip().splitlines()[-1][:300]

    def _ask_owner(self, a):
        options = a["options"] if isinstance(a["options"], list) else str(a["options"]).split("|")
        options = [str(o).strip() for o in options if str(o).strip()][:4]
        if len(options) < 2:
            return "error: give 2 to 4 short answers in options"
        return "%s %s. End your turn now; his answer comes as his next message." % (ASKED, " | ".join(options))

    def _todo_write(self, a):
        todos = a["todos"] if isinstance(a["todos"], list) else json.loads(a["todos"])
        done = sum(1 for t in todos if t.get("status") == "completed")
        return "the list is shown: %d of %d done" % (done, len(todos))


def brief(name, args):
    """A short word about a call, for the live line."""
    try:
        a = json.loads(args or "{}")
        return str(a.get("command") or a.get("path") or a.get("url") or a.get("contains") or a.get("name") or "")[:200]
    except (ValueError, AttributeError):
        return ""


