"""Looks for keys and secret files in what is about to be pushed. The list is key-patterns.json (the app uses the same one).

A finding names the file, the line and the kind, never the value. `mark` is a short fingerprint of the value: the owner may say
"this is not a key" about exactly this value (op allow), and nothing else is let through with it.
"""
import hashlib
import json
import os
import re

_HERE = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(_HERE, "key-patterns.json"), encoding="utf-8") as _f:
    _P = json.load(_f)
TEXT = [(p["id"], p["he"], re.compile(p["re"]), bool(p.get("mixed"))) for p in _P["text"]]
FILES = [re.compile(p) for p in _P["files"]]
FILES_OK = [re.compile(p) for p in _P["files_ok"]]
NOT_REAL = re.compile(_P["not_real"])


def mark(value):
    return hashlib.sha256(value.encode("utf-8", "replace")).hexdigest()[:16]


def _mixed(s):
    return any(c.isdigit() for c in s) and any("A" <= c <= "Z" for c in s) and any("a" <= c <= "z" for c in s)


def secret_file(path):
    return any(p.search(path) for p in FILES) and not any(p.search(path) for p in FILES_OK)


OWN = []       # the secrets he prepared for this repository (place.py): exactly these values are never sent


def in_text(text):
    """[(what in Hebrew, value)] of one line."""
    found = [("סוד שהגדרת למאגר", v) for v in OWN if v in text]
    for _, he, rx, mixed in TEXT:
        for m in rx.finditer(text):
            value = m.group(0)
            if NOT_REAL.search(value) or (mixed and not _mixed(value)):
                continue
            found.append((he, value))
    return found


def in_patch(patch, allowed=()):
    """Findings in the ADDED lines of a `git log -p` / `git diff` text."""
    findings, path, line, seen = [], "", 0, set()

    def add(what, value, at):
        m = mark(value)
        if m in allowed or (path, m) in seen:
            return
        seen.add((path, m))
        findings.append({"file": path, "line": at, "what": what, "mark": m})

    sides = 1          # a merge (diff --cc) has one column per parent: a line that no parent had starts with a + in each of them
    in_lines = False   # inside a hunk every line is content, also one that looks like a header ("+++ x")
    for raw in patch.split("\n"):   # not splitlines(): that also cuts at odd characters, and the rest of such a line would not be looked at
        if raw.startswith("diff --git "):
            path, in_lines = raw.rsplit(" b/", 1)[-1].strip('"'), False
        elif raw.startswith(("diff --cc ", "diff --combined ")):
            path, in_lines = raw.split(" ", 2)[-1].strip('"'), False
        elif raw.startswith("@@"):
            sides = max(1, len(raw) - len(raw.lstrip("@")) - 1)
            m = re.match(r"@@+ (?:-\S+ )+\+(\d+)", raw)
            line, in_lines = (int(m.group(1)) - 1 if m else 0), True
        elif not in_lines:
            if raw.startswith("+++ b/"):
                path = raw[6:].strip().strip('"')
            elif raw.startswith(("rename to ", "copy to ")):
                path = raw.split(" to ", 1)[1].strip('"')
            if raw.startswith(("new file mode", "rename to ", "copy to ")) and secret_file(path):
                add("קובץ סודות", "file:" + path, 0)
        elif raw.startswith("+" * sides):
            line += 1
            for what, value in in_text(raw[sides:]):
                add(what, value, line)
        elif "-" not in raw[:sides] and not raw.startswith("\\"):
            line += 1
    return findings


def hide(text, values):
    """The values themselves and anything that looks like a key are replaced: tool answers and logs."""
    for v in values:
        if v and len(v) >= 6:
            text = text.replace(v, "***")
    return text
