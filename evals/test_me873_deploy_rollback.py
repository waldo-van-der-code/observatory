# Regression ME-873: deploy.sh rolls back after any failed step and ships only the tested commit.
"""Runs the real scripts/deploy.sh against throwaway git repos. Offline: ssh, curl, systemctl, sudo,
flock and sleep are fakes on PATH, "oracle" is a temp folder, origin is a local bare repo.

OBS_DEPLOY_SH=<file> tests another copy of the script (used to show the old one red).
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEPLOY_SH = Path(os.environ.get("OBS_DEPLOY_SH") or ROOT / "scripts" / "deploy.sh")
REMOTE_DIR = "/home/ubuntu/observatory"
DEPLOY_TIMEOUT = 60
HANG = str(DEPLOY_TIMEOUT + 15)  # a fake that hangs outlives the deploy, then ends by itself
# personal, so not in the public repo; the sim's db_user.py below needs these two keys
PRIVATE = {"data/processed/private.json": '{"comics_note": "", "hidden_artists": []}', "data/processed/chapters.html": "text"}
failures = 0
checks = 0

FAKES = {
    # Runs the "remote" command in a local bash, with the server's paths pointed at the temp folder.
    "ssh": r'''#!{python}
import os, subprocess, sys, time
from pathlib import Path
sim = Path(os.environ["SIM"])
args = sys.argv[1:]
keepalive = any(a.startswith("ServerAliveInterval=") for a in args)
while args and args[0].startswith("-"):
    args = args[2:] if args[0] == "-o" else args[1:]
assert args[0] == "oracle", args
def local(text):
    return text.replace("{remote_dir}", str(sim / "oracle")).replace("/tmp/obs_rollback_ref", str(sim / "obs_rollback_ref"))
if (sim / "unreachable").exists():
    sys.exit(255)
refuse = sim / "refuse_next"  # number of connections that still fail after the drop
if (sim / "dropped").exists() and refuse.exists() and int(refuse.read_text()) > 0:
    refuse.write_text(str(int(refuse.read_text()) - 1))
    sys.exit(255)
script = local(sys.stdin.read()) if "bash -s" in args[1] else ""
proc = subprocess.Popen(["bash", "-c", local(args[1])], stdin=subprocess.PIPE, text=True, start_new_session=True)
proc.stdin.write(script)
proc.stdin.close()
while proc.poll() is None:
    if (sim / "drop_now").exists():  # connection lost, the remote script keeps running
        (sim / "drop_now").unlink()
        (sim / "dropped").touch()
        if not keepalive:  # real ssh would never notice the dead connection
            time.sleep(HANG)
        if (sim / "stay_down").exists():
            (sim / "unreachable").touch()
        sys.exit(255)
    time.sleep(0.02)
sys.exit(proc.returncode)
''',
    "systemctl": r'''#!/bin/bash
echo "$*" >> "$SIM/systemctl.log"
case "$1" in
  restart)
    if grep -q RESTART_ERROR "$SIM/oracle/server.py"; then echo failed > "$SIM/state"; exit 1; fi
    if grep -q CRASH_ON_START "$SIM/oracle/server.py"; then echo failed > "$SIM/state"; exit 0; fi
    cp "$SIM/oracle/server.py" "$SIM/running"; echo active > "$SIM/state" ;;
  is-active) grep -q '^active' "$SIM/state" ;;
esac
''',
    "sudo": '#!/bin/bash\nexec "$@"\n',
    "sleep": "#!/bin/bash\nexit 0\n",
    "curl": r'''#!/bin/bash
url="${@: -1}"
case "$url" in
  https://observatory.vanderlore.de/) printf 401 ;;
  http://127.0.0.1:8088/api/oracle/health*) printf '{"ok":true}' ;;
  http://127.0.0.1:8088*)
    if ! grep -q '^active' "$SIM/state"; then printf 000; exit 7; fi
    if grep -q NEVER_ANSWERS "$SIM/running"; then  # accepts the connection, then silence
      case " $* " in *" -m "*) printf 000; exit 28 ;; *) /bin/sleep HANG; exit 1 ;; esac
    fi
    if [ -f "$SIM/pages_broken" ] || grep -q PAGE_500 "$SIM/running"; then printf 500; else printf 200; fi ;;
  *) echo "unexpected url $url" >&2; exit 99 ;;
esac
''',
    # Same system call as the util-linux flock on oracle; macOS has no flock command.
    "flock": r'''#!{python}
import fcntl, sys, time
args = sys.argv[1:]
wait = float(args[args.index("-w") + 1]) if "-w" in args else 0
end = time.time() + min(wait, 20)
while True:
    try:
        fcntl.flock(int(args[-1]), fcntl.LOCK_EX | fcntl.LOCK_NB)
        sys.exit(0)
    except BlockingIOError:
        if time.time() >= end:
            sys.exit(1)
        time.sleep(0.05)
''',
    # OBS_PYTHON on the Mac: the offline evals pass. May commit or drop a file while they "run".
    "evalpython": r'''#!/bin/bash
echo "$1" >> "$SIM/evals.log"
if [ -f "$SIM/during_evals.sh" ]; then mv "$SIM/during_evals.sh" "$SIM/ran.sh"; bash "$SIM/ran.sh" >/dev/null; fi
case "$1" in *test_red.py) exit 1 ;; esac
exit 0
''',
}

# .venv/bin/python on oracle: stands in for build_dashboard.py, which writes dashboard.html in place.
BUILD = r'''#!{python}
import os, sys, time
from pathlib import Path
sim = Path(os.environ["SIM"])
template = Path("scripts/build_dashboard.py").read_text()
if (sim / "drop_in_build").exists():
    (sim / "drop_in_build").unlink()
    (sim / "drop_now").touch()
    time.sleep(1.0)
if "BUILD_FAIL" in template:
    Path("dashboard.html").write_text("half a page")
    sys.exit("build failed")
Path("dashboard.html").write_text("page built from " + template)
'''


def check(label, condition, info=""):
    global failures, checks
    checks += 1
    print(f"{'PASS' if condition else 'FAIL'} ME-873: {label}" + (f" ({info})" if not condition and info else ""))
    failures += not condition


class Sim:
    """A Mac checkout, a bare origin and an 'oracle' checkout with one good commit deployed."""

    def __init__(self, tmp: Path):
        self.tmp = tmp
        self.bin, self.mac, self.oracle = tmp / "bin", tmp / "mac", tmp / "oracle"
        self.bin.mkdir()
        (tmp / "home").mkdir()
        for name, text in FAKES.items():
            self._tool(self.bin / name, text)
        git_dir = str(Path(shutil.which("git")).parent)
        self.env = {"PATH": f"{self.bin}:{git_dir}:/usr/bin:/bin", "HOME": str(tmp / "home"), "SIM": str(tmp),
                    "OBS_PYTHON": str(self.bin / "evalpython"), "GIT_CONFIG_GLOBAL": "/dev/null",
                    "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
                    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com", "LANG": "en_US.UTF-8"}
        for tool in ("ssh", "curl", "sudo", "systemctl"):
            found = self.sh(f"command -v {tool}", tmp).stdout.strip()
            if found != str(self.bin / tool):
                sys.exit(f"FAIL ME-873: fake {tool} is not first on PATH, refusing to run ({found})")
        self.sh("git init -q --bare -b main origin.git && git clone -q origin.git mac 2>/dev/null", tmp)
        self.sh("git checkout -q -b main 2>/dev/null; true", self.mac)
        self.write({".gitignore": "dashboard.html\ndata/*.db\ndata/processed/\n", "server.py": "v1\n",
                    "scripts/build_dashboard.py": "v1\n", "config/layout.json": "{}\n",
                    "scripts/db_user.py": 'a = private("comics_note", "x")\n'})
        self.good = self.commit("good")
        self.sh("git push -q origin main", self.mac)
        self.sh(f"git clone -q '{tmp}/origin.git' '{self.oracle}'", tmp)
        (self.oracle / ".venv/bin").mkdir(parents=True)
        self._tool(self.oracle / ".venv/bin/python", BUILD)
        (self.oracle / "data").mkdir()
        (self.oracle / "data/entertainment.db").write_text("ratings")
        self.write(PRIVATE, self.oracle)
        (self.oracle / "notes.txt").write_text("untracked note")
        (self.oracle / "dashboard.html").write_text("page before this deploy")
        shutil.copy(self.oracle / "server.py", tmp / "running")
        (tmp / "state").write_text("active\n")

    def _tool(self, path: Path, text: str) -> None:
        path.write_text(text.replace("{python}", sys.executable).replace("{remote_dir}", REMOTE_DIR)
                        .replace("HANG", HANG))
        path.chmod(0o755)

    def sh(self, command: str, cwd: Path):
        return subprocess.run(["bash", "-c", command], cwd=cwd, env=self.env, capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, timeout=60)

    def git(self, args: str, where: Path | None = None) -> str:
        return self.sh(f"git {args}", where or self.oracle).stdout.strip()

    def write(self, files: dict[str, str], where: Path | None = None) -> None:
        for name, text in files.items():
            path = (where or self.mac) / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)

    def commit(self, message: str) -> str:
        self.sh(f"git add -A -f && git commit -q -m '{message}'", self.mac)
        return self.git("rev-parse HEAD", self.mac)

    def deploy(self):
        proc = subprocess.Popen(["bash", str(DEPLOY_SH)], cwd=self.mac, env=self.env, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True)
        try:
            out, _ = proc.communicate(timeout=DEPLOY_TIMEOUT)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)  # only the group started above
            proc.wait()
            raise
        return subprocess.CompletedProcess(proc.args, proc.returncode, out)

    def head(self) -> str:
        return self.git("rev-parse HEAD")

    def tracked_clean(self) -> bool:
        return self.git("status --porcelain --untracked-files=no") == ""

    def running(self) -> str:
        if (self.tmp / "state").read_text().strip() != "active":
            return "down"
        return (self.tmp / "running").read_text().strip()

    def page(self) -> str:
        return (self.oracle / "dashboard.html").read_text()

    def user_data_intact(self) -> bool:
        return ((self.oracle / "data/entertainment.db").read_text() == "ratings"
                and all((self.oracle / name).read_text() == text for name, text in PRIVATE.items())
                and (self.oracle / "notes.txt").read_text() == "untracked note")


def last(run) -> str:
    return f"exit {run.returncode}, last lines: " + " | ".join(run.stdout.strip().splitlines()[-3:])


def check_rolled_back(name, sim, run, commit, page="page before this deploy", version="v1"):
    check(f"{name}: deploy reports failure", run.returncode != 0, last(run))
    check(f"{name}: oracle is back on the commit from before the pull, nothing staged",
          sim.head() == commit and sim.tracked_clean(),
          f"HEAD {sim.git('log -1 --format=%s')}, status {sim.git('status --porcelain -uno')!r}")
    check(f"{name}: the old version is running again", sim.running() == version, sim.running())
    check(f"{name}: the old dashboard page is back", sim.page() == page, sim.page())
    check(f"{name}: database and untracked files are untouched", sim.user_data_intact())


def scenario(function):
    with tempfile.TemporaryDirectory(prefix="me873-deploy-") as folder:
        try:
            function(Sim(Path(folder).resolve()))
        except subprocess.TimeoutExpired as exc:
            check(f"{function.__name__} finishes", False, f"timeout after {exc.timeout} s")


def clean_deploy(sim):
    sim.write({"server.py": "v2\n", "scripts/build_dashboard.py": "v2\n"})
    new = sim.commit("v2")
    run = sim.deploy()
    check("clean deploy: succeeds", run.returncode == 0 and "Deploy complete" in run.stdout, last(run))
    check("clean deploy: the tested commit is on oracle and running",
          sim.head() == new and sim.running() == "v2" and "v2" in sim.page(), f"running {sim.running()}")
    check("clean deploy: database and untracked files are untouched", sim.user_data_intact())
    again = sim.deploy()
    check("clean deploy: deploying the same commit again succeeds", again.returncode == 0, last(again))


def build_fails(sim):
    sim.write({"server.py": "v2\n", "scripts/build_dashboard.py": "BUILD_FAIL\n", "scripts/added.py": "x\n"})
    sim.commit("bad build")
    check_rolled_back("build fails", sim, sim.deploy(), sim.good)
    check("build fails: files the bad commit added are gone", not (sim.oracle / "scripts/added.py").exists())


def service_does_not_start(sim):
    sim.write({"server.py": "CRASH_ON_START\n"})
    sim.commit("bad start")
    check_rolled_back("service does not start", sim, sim.deploy(), sim.good)


def restart_command_fails(sim):
    sim.write({"server.py": "RESTART_ERROR\n"})
    sim.commit("bad restart")
    check_rolled_back("restart command fails", sim, sim.deploy(), sim.good)


def health_check_then_fix(sim):
    sim.write({"server.py": "PAGE_500\n", "scripts/added.py": "x\n"})
    sim.commit("bad page")
    check_rolled_back("health check fails", sim, sim.deploy(), sim.good)
    sim.write({"server.py": "PAGE_500 again\n"})
    sim.commit("still bad")
    check_rolled_back("second bad deploy right after a rollback", sim, sim.deploy(), sim.good)
    sim.write({"server.py": "v3\n"})
    fix = sim.commit("fix")
    run = sim.deploy()
    check("fix deployed right after a rollback: succeeds",
          run.returncode == 0 and sim.head() == fix and sim.running() == "v3", last(run))


def new_version_never_answers(sim):
    sim.write({"server.py": "NEVER_ANSWERS\n"})
    sim.commit("hangs")
    check_rolled_back("new version accepts connections but never answers", sim, sim.deploy(), sim.good)


def still_down_after_rollback(sim):
    sim.write({"server.py": "v2\n"})
    sim.commit("v2")
    (sim.tmp / "pages_broken").touch()  # the service is active, but no version can serve a page
    run = sim.deploy()
    check("pages still broken after the rollback: the script says so",
          run.returncode == 2 and "STILL DOWN" in run.stdout and "Rollback complete" not in run.stdout, last(run))
    check("pages still broken after the rollback: the checkout is back anyway", sim.head() == sim.good)


def connection_drops(sim):
    sim.write({"server.py": "v2\n"})
    sim.commit("v2")
    (sim.tmp / "drop_in_build").touch()
    (sim.tmp / "refuse_next").write_text("2")
    run = sim.deploy()
    time.sleep(1.2)  # let a remote script that outlived the connection finish
    check_rolled_back("connection drops midway and two reconnects fail", sim, run, sim.good)


def connection_stays_down(sim):
    sim.write({"server.py": "v2\n"})
    sim.commit("v2")
    (sim.tmp / "drop_in_build").touch()
    (sim.tmp / "stay_down").touch()
    run = sim.deploy()
    time.sleep(1.2)
    check("oracle unreachable after the drop: the script says the rollback did not run",
          run.returncode == 2 and "ROLLBACK DID NOT RUN" in run.stdout, last(run))


def empty_marker(sim):
    marker = sim.oracle / ".git/obs-deploy"
    marker.touch()
    sim.write({"server.py": "v2\n"})
    sim.commit("v2")
    url = sim.git("remote get-url origin")
    sim.sh("git remote set-url origin /nonexistent", sim.oracle)
    run = sim.deploy()
    check("empty marker on oracle and nothing deployed: reported as nothing to roll back",
          run.returncode == 1 and "nothing to roll back" in run.stdout, last(run))
    sim.sh(f"git remote set-url origin '{url}'", sim.oracle)
    marker.write_text("")
    run = sim.deploy()
    check("empty marker on oracle: the next deploy succeeds", run.returncode == 0 and sim.running() == "v2", last(run))


def stale_marker_from_old_run(sim):
    """A failed fetch changes nothing, so older rollback files must not be used."""
    sim.write({"server.py": "v2\n"})
    second = sim.commit("v2")
    first_run = sim.deploy()
    check("stale rollback files: setup deploy succeeds", first_run.returncode == 0, last(first_run))
    (sim.oracle / "dashboard.html").write_text("page with today's additions")
    (sim.oracle / "dashboard.html.bak").write_text("page of an older deploy")
    (sim.tmp / "obs_rollback_ref").write_text(sim.good + "\n")
    sim.sh("git remote set-url origin /nonexistent", sim.oracle)
    sim.write({"server.py": "v3\n"})
    sim.commit("v3")
    restarts = (sim.tmp / "systemctl.log").read_text().count("restart")
    run = sim.deploy()
    check("fetch fails on oracle: nothing is rolled back or restarted",
          run.returncode != 0 and sim.head() == second and sim.page() == "page with today's additions"
          and (sim.tmp / "systemctl.log").read_text().count("restart") == restarts, last(run))
    check("fetch fails on oracle: the script says there is nothing to roll back", "nothing to roll back" in run.stdout, last(run))


def stale_backup_when_build_breaks(sim):
    (sim.oracle / "dashboard.html").unlink()
    (sim.oracle / "dashboard.html.bak").write_text("page of an older deploy")
    sim.write({"server.py": "CRASH_ON_START\n"})
    sim.commit("bad start")
    sim.deploy()
    check("stale backup: a page from an older deploy is never restored", sim.page() != "page of an older deploy", sim.page())


def refused_locally(name, sim, run, said=""):
    log = sim.tmp / "systemctl.log"
    check(f"{name}: refused before anything ships",
          run.returncode != 0 and said in run.stdout and not log.exists()
          and sim.git("rev-parse main", sim.tmp / "origin.git") == sim.good and sim.head() == sim.good, last(run))


def dirty_tree(sim):
    sim.write({"server.py": "edited, not committed\n"})
    refused_locally("edited file", sim, sim.deploy())


def untracked_module(sim):
    sim.write({"server.py": "import scripts.new\n"})
    sim.sh("git commit -qam 'uses new module'", sim.mac)
    sim.write({"scripts/new.py": "x\n"})
    refused_locally("module never added to git", sim, sim.deploy(), "scripts/new.py")


def feature_branch(sim):
    sim.sh("git checkout -q -b feature", sim.mac)
    sim.write({"server.py": "v2\n"})
    sim.commit("feature work")
    refused_locally("feature branch", sim, sim.deploy(), "main")


def commit_during_evals(sim):
    (sim.tmp / "during_evals.sh").write_text("echo untested > server.py && git commit -qam 'made during the evals'")
    refused_locally("commit made while the evals ran", sim, sim.deploy())


def edit_during_evals(sim):
    sim.write({"server.py": "v2\n"})
    sim.commit("v2")
    (sim.tmp / "during_evals.sh").write_text("echo edited > server.py")
    refused_locally("file edited while the evals ran", sim, sim.deploy(), "server.py")


def red_eval(sim):
    sim.write({"evals/test_green.py": "", "evals/test_red.py": ""})
    sim.commit("adds evals")
    refused_locally("an eval in evals/ is red", sim, sim.deploy(), "evals/test_red.py failed")


def origin_is_ahead(sim):
    sim.sh("git clone -q origin.git other && cd other && echo v9 > server.py && git commit -qam other && git push -q origin main", sim.tmp)
    ahead = sim.git("rev-parse main", sim.tmp / "origin.git")
    run = sim.deploy()
    check("origin has a commit that was not tested: it is not shipped",
          run.returncode != 0 and sim.head() == sim.good and sim.running() == "v1" and ahead != sim.good, last(run))


def map_pieces_allowed(sim):
    sim.write({"static/map-pieces/.gitkeep": ""})
    run = sim.deploy()
    check("the untracked map-pieces folder does not block a deploy", run.returncode == 0, last(run))


def edit_on_oracle(sim):
    sim.write({"config/layout.json": "edited on oracle\n"}, sim.oracle)
    sim.write({"server.py": "PAGE_500\n"})
    sim.commit("bad page")
    run = sim.deploy()
    check("edited file on oracle: refused, and the edit survives",
          run.returncode != 0 and (sim.oracle / "config/layout.json").read_text() == "edited on oracle\n"
          and sim.head() == sim.good and "config/layout.json" in run.stdout, last(run))


def commit_would_overwrite_data(sim):
    """git merge silently overwrites ignored files, and a reset would then delete them."""
    sim.write({"data/entertainment.db": "committed by mistake"})
    sim.commit("tracks the database")
    run = sim.deploy()
    check("commit adds a file that already exists untracked on oracle: refused, the data survives",
          run.returncode != 0 and sim.user_data_intact() and sim.head() == sim.good
          and "data/entertainment.db" in run.stdout, last(run))


def private_file_unusable(sim):
    # The new commit is the first to read hidden_artists.
    sim.write({"server.py": "v2\n", "scripts/db_user.py": 'a = private("comics_note", "x")\nb = private("hidden_artists", [])\n'})
    sim.commit("v2")
    settings, chapters = PRIVATE
    for name, text, problem in ((settings, None, "missing"), (chapters, "", "empty"), (settings, "", "empty"),
                                (settings, '{"comics_note": ', "cut off"), (settings, "[]", "not an object"),
                                (settings, '{"comics_note": ""}', "without a key the new commit reads")):
        path = sim.oracle / name
        path.unlink() if text is None else path.write_text(text)
        run = sim.deploy()
        check(f"{path.name} {problem} on oracle: refused before anything there changes",
              run.returncode == 1 and name in run.stdout and "nothing to roll back" in run.stdout and sim.head() == sim.good
              and not (sim.tmp / "systemctl.log").exists() and sim.page() == "page before this deploy", last(run))
        path.write_text(PRIVATE[name])
    run = sim.deploy()
    check("private files back: the deploy succeeds and leaves them alone", run.returncode == 0 and sim.user_data_intact(), last(run))


for run_scenario in (clean_deploy, build_fails, service_does_not_start, restart_command_fails, health_check_then_fix,
                     new_version_never_answers, still_down_after_rollback, connection_drops, connection_stays_down,
                     empty_marker, stale_marker_from_old_run, stale_backup_when_build_breaks, dirty_tree,
                     untracked_module, feature_branch, commit_during_evals, edit_during_evals, red_eval,
                     origin_is_ahead, map_pieces_allowed, edit_on_oracle, commit_would_overwrite_data,
                     private_file_unusable):
    scenario(run_scenario)

print(f"\n{checks - failures}/{checks} passed")
sys.exit(1 if failures else 0)
