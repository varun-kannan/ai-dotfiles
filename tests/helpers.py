"""Shared test scaffolding: an isolated HOME and shared folder per test, and real git repos."""
import hashlib
import json
import os
import pty
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for var in list(os.environ):
    if var.startswith("GIT_") or var in ("AI_HARNESS_OFF", "AI_ROUTER_OFF", "FIELDBOOK_CMD"):
        os.environ.pop(var)
_BOOT = tempfile.mkdtemp(prefix="engine-boot-")
os.environ["HOME"] = _BOOT
os.environ["AI_RULES_HOME"] = os.path.join(_BOOT, ".ai-rules")
sys.path.insert(0, str(ROOT))

import engine  # noqa: E402
from engine import generate  # noqa: E402

ME = "me@example.com"
FAKE_FIELDBOOK = """#!/bin/sh
mkdir -p .fieldbook/bank .fieldbook/logs/hot
echo "version: 1" > .fieldbook/config.yml
printf '# Decisions\\n' > .fieldbook/bank/04-decisions.md
"""


def git_env():
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["LC_ALL"] = "C"
    return env


def git(path, *args, check=True):
    return subprocess.run(["git", "-C", str(path)] + list(args), capture_output=True, text=True,
                          env=git_env(), check=check)


def git_init(path, authors=(ME,), files=None):
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True, env=git_env())
    for i, email in enumerate(authors):
        (path / ("commit-%d.txt" % i)).write_text(str(i), encoding="utf-8")
        git(path, "add", "-A")
        git(path, "-c", "user.name=x", "-c", "user.email=" + email, "commit", "-q", "-m", "c%d" % i)
    for name, text in (files or {}).items():
        (path / name).parent.mkdir(parents=True, exist_ok=True)
        (path / name).write_text(text, encoding="utf-8")
    return path


def trusted_repo(path, authors=(ME,), files=None):
    """A git repo on the trust list, as after `harness trust`."""
    git_init(path, authors=authors, files=files)
    generate.trust(path)
    return path


def born_here(path, files=None):
    """A folder made on this machine: the engine sees it empty first, then with its first files."""
    path.mkdir(parents=True)
    generate.auto(path, "cd")
    make(path, files or {"package.json": "{}"})
    return generate.auto(path, "session")


def commit_all(path, email=ME, message="c"):
    git(path, "add", "-A")
    git(path, "-c", "user.name=x", "-c", "user.email=" + email, "commit", "-q", "-m", message)


def commit_paths(path, paths, email=ME, message="c"):
    git(path, "add", "--", *paths)
    git(path, "-c", "user.name=x", "-c", "user.email=" + email, "commit", "-q", "-m", message)


def make(path, files=None):
    path.mkdir(parents=True, exist_ok=True)
    for name, text in (files or {}).items():
        (path / name).parent.mkdir(parents=True, exist_ok=True)
        (path / name).write_text(text, encoding="utf-8")
    return path


class Sandbox(unittest.TestCase):
    """A fresh HOME, shared folder and git identity for every test."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="engine-test-")).resolve()
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.shared = self.home / ".ai-rules"
        self.shared.mkdir()
        self.docs = self.home / "Documents"
        self.docs.mkdir()
        self._env = dict(os.environ)
        os.environ["HOME"] = str(self.home)
        os.environ["AI_RULES_HOME"] = str(self.shared)
        (self.home / ".gitconfig").write_text("[user]\n\temail = %s\n\tname = me\n" % ME, encoding="utf-8")
        engine.configure(self.shared)
        generate.FIELDBOOK_OVERRIDE = None

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._env)
        generate.FIELDBOOK_OVERRIDE = None
        shutil.rmtree(self.tmp, ignore_errors=True)

    def fake_binary(self, name, body):
        p = self.tmp / name
        p.write_text(body, encoding="utf-8")
        p.chmod(0o755)
        return str(p)

    def link_shared(self):
        """Make the sandbox shared folder look like an install: engine, tools and config from the repo."""
        for name in ("engine", "skills", "bin", "config", "rules"):
            target = self.shared / name
            if not target.exists():
                os.symlink(ROOT / name, target)

    def status(self, path):
        return git(path, "status", "--porcelain").stdout

    def write_json(self, path, data):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data), encoding="utf-8")


def confirm(shared, exclude=(), config=None):
    """What `harness confirm` records: the owner confirmed these lines and configs in a terminal."""
    path = shared / "data" / "confirmed.json"
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        data = {"exclude": [], "config": {}, "since": 0}
    data["exclude"] = sorted(set(data["exclude"]) | {hashlib.sha256(l.strip().encode()).hexdigest() for l in exclude})
    data["config"].update(config or {})
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))


def installed_hook(name, shared):
    """A git hook as install.sh writes it into a hooks folder: the shared folder and python3 filled
    in where the source says @AI_RULES_DIR@ and @AI_RULES_PYTHON@, quoted for the single quotes
    around them. doctor and the Claude hook count only this copy as the release's."""
    from engine import gitsafe
    quote = lambda v: v.replace("'", "'\\''").encode()
    data = (ROOT / "hooks" / "git" / name).read_bytes()
    return data.replace(b"@AI_RULES_DIR@", quote(os.path.abspath(str(shared)))).replace(
        b"@AI_RULES_PYTHON@", quote(gitsafe.program("python3") or ""))


def owner_run(command, cwd, env, timeout=180):
    """Run a shell command the way the owner does from a terminal outside Claude Code: in the
    foreground of a terminal of its own (a pty) and with no CLAUDE* variable. AI_GATE_BYPASS=1
    counts only there (review.gate_bypass_allowed), so this is how a test asks for the owner's
    bypass; a plain subprocess asking for it is refused. stdout and stderr are the one terminal
    stream, returned as both."""
    env = {k: v for k, v in env.items() if not k.startswith("CLAUDE")}
    pid, fd = pty.fork()
    if pid == 0:
        try:
            os.chdir(str(cwd))
            os.execve("/bin/bash", ["bash", "-c", command], env)
        finally:
            os._exit(127)
    out, deadline = bytearray(), time.monotonic() + timeout
    try:
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                os.kill(pid, signal.SIGKILL)
                os.waitpid(pid, 0)
                raise subprocess.TimeoutExpired(command, timeout, bytes(out))
            if not select.select([fd], [], [], min(left, 1.0))[0]:
                continue
            try:
                chunk = os.read(fd, 65536)
            except OSError:
                break
            if not chunk:
                break
            out += chunk
    finally:
        os.close(fd)
    _, status = os.waitpid(pid, 0)
    text = out.decode("utf-8", "replace").replace("\r\n", "\n")
    return subprocess.CompletedProcess(["bash", "-c", command], os.waitstatus_to_exitcode(status), text, text)
