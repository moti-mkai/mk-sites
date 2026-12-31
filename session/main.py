"""One job of a cloud session of MK Master. Started by the workflow on the session's own branch; everything it needs is in its environment.

Prints nothing about the work: in a public repository everybody reads the log. What the owner sees goes to the app sealed (box.py).
"""
import os
import signal
import sys
import subprocess
import tempfile
import time
import traceback

import box
import guard
from loop import Session, Unread
from post import GAP, Post
from worker import Worker, closed_user, own_path


def secret_values(*values):
    return [part for v in values if v for part in v.split("\n") if len(part) >= 6]


def ram():
    try:
        with open("/proc/meminfo") as f:
            return max(1, round(int(f.readline().split()[1]) / 1024 / 1024))
    except (OSError, ValueError, IndexError):
        return 0


def hidden(e):
    """An error in one line, without the keys."""
    return guard.hide(" ".join(str(e).split()), secret_values(*(os.environ.get(n) for n in ("MK_JOB_TOKEN", "MK_MODEL_KEY", "MK_SESSION_KEY"))))[-280:]


def main():
    own_path()
    e, began = os.environ, time.time()
    session, repo, token = e["MK_SESSION"], e["MK_REPO"], e.get("MK_JOB_TOKEN", "")
    address = e.get("MK_ADDRESS") or "%s/%s.git" % (e["MK_SERVER"].rstrip("/"), repo)
    keys = [k.strip() for k in e.get("MK_MODEL_KEY", "").split("\n") if k.strip()]
    # The store and the mailbox stand outside the closed user's home and outside the runner's own folders.
    folder = tempfile.mkdtemp(prefix="mk-", dir=e.get("MK_PLACE") or "/var/tmp")
    os.chmod(folder, 0o755)
    try:
        post = Post(folder, address, token, session, e["MK_SESSION_KEY"].strip(), gap=float(e.get("MK_GAP", GAP)))
    except ValueError:
        print("MK-FAIL: key-missing. The key of the session is not in the secrets of this run.")
        return 0
    os.chmod(post.repo, 0o700)

    def worker():
        user = e.get("MK_CLOSED_USER", "mkwork")
        if not user:                                       # only the tests: no second user on the machine
            home = os.path.join(folder, "home")
            os.makedirs(home, exist_ok=True)
            return Worker(home)
        return Worker(closed_user(user), user)
    env = {"token": token, "repo": repo, "api": e["MK_API"], "keys": keys, "key_name": e.get("MK_KEY_NAME", ""), "part": e.get("GITHUB_JOB", ""),
           "secrets": secret_values(token, e.get("MK_MODEL_KEY"), e.get("MK_SESSION_KEY")), "cpu": os.cpu_count(), "ram": ram(),
           "prompt": os.path.join(os.path.dirname(os.path.abspath(__file__)), "prompt.md")}
    # GitHub ends a job after 6 hours (docs.github.com/en/actions/reference/limits, read 2026-12-23): the move starts 20 minutes before.
    ends = began + 60 * float(e.get("MK_MAX_MIN", "340"))
    run = Session(post, folder, worker, env, ends, 60 * float(e.get("MK_IDLE_MIN", "10")), address)

    def cancelled(*_):
        """The run was cancelled (on GitHub's page, or a stop that nothing else could do): ten seconds to keep the work and to say so. The second signal
        comes in the middle of them and must not cut them short."""
        for s in (signal.SIGINT, signal.SIGTERM):
            signal.signal(s, signal.SIG_IGN)
        raise SystemExit(1)
    for s in (signal.SIGINT, signal.SIGTERM):
        signal.signal(s, cancelled)
    more = run.run()
    if more and e.get("GITHUB_OUTPUT"):
        with open(e["GITHUB_OUTPUT"], "a") as f:
            f.write("more=yes\n")
    print("done" + (", the next job goes on" if more else ""))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except box.Broken:
        print("MK-FAIL: key-wrong. The key of the session does not fit what is stored.")
        sys.exit(0)
    except Unread as e:
        print("MK-FAIL: What the session saved could not be read now, and nothing was changed: " + hidden(e))
        sys.exit(1 if e.away else 0)
    except Exception as e:      # the same on the next machine: said in one line that the app reads, and no further job is started for it
        at = traceback.extract_tb(e.__traceback__)[-1]
        # Everybody reads the log of a public repository: the words of the system only, not of a thing that may hold what he wrote.
        words = hidden(e) if isinstance(e, (OSError, subprocess.SubprocessError)) else ""
        print("MK-FAIL: %s at %s:%d %s" % (type(e).__name__, os.path.basename(at.filename), at.lineno, words))
        sys.exit(0)
