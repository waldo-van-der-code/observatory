#!/usr/bin/env bash
# scripts/deploy.sh — build, deploy, health-check, auto-rollback
# Usage: ./scripts/deploy.sh
# Exit codes: 0 deployed, 1 failed (nothing to roll back, or rolled back and healthy), 2 failed and oracle needs a look.
# Never rsync dashboard.html; always build on oracle.
set -euo pipefail

PAGES=("/" "/brain" "/ask" "/picks" "/api/recs")
BASE_URL="https://observatory.vanderlore.de"
LOCAL_URL="http://127.0.0.1:8088"   # pages are checked on oracle itself, behind nginx basic auth (no password here)

RUN_ID="$(date +%Y%m%d-%H%M%S)-$$"   # names the rollback marker of this run on oracle
# Without the keepalive a dead connection would hang here forever instead of rolling back.
SSH=(ssh -o ConnectTimeout=15 -o ServerAliveInterval=15 -o ServerAliveCountMax=4 oracle)

# ── 1. Ship only what gets tested: main, with nothing uncommitted or untracked ─
require_clean_main() {
  local branch dirty
  branch=$(git branch --show-current)
  if [ "$branch" != "main" ]; then
    echo "ERROR: On branch '${branch:-detached HEAD}', but main is what ships. Switch to main first." >&2
    exit 1
  fi
  # static/map-pieces is personal artwork that never ships
  dirty=$(git status --porcelain --untracked-files=all -- ':/' ':(top,exclude)static/map-pieces')
  if [ -n "$dirty" ]; then
    printf 'ERROR: Local git tree is dirty. Commit, stash or remove before deploying:\n%s\n' "$dirty" >&2
    exit 1
  fi
}
require_clean_main
SHA=$(git rev-parse HEAD)

# ── 1b. Offline regression evals (fake claude CLI, no server needed) ───────────
echo "→ Running offline evals..."
for eval_file in evals/test_*.py; do
  "${OBS_PYTHON:-$HOME/Library/Scripts/entertainment-env/bin/python}" "$eval_file" > /dev/null 2>&1 \
    || { echo "ERROR: $eval_file failed, run it to see why." >&2; exit 1; }
done

require_clean_main
if [ "$(git rev-parse HEAD)" != "$SHA" ]; then
  echo "ERROR: main moved while the evals ran, so the new commit is untested. Run the deploy again." >&2
  exit 1
fi

# ── 2. Push ────────────────────────────────────────────────────────────────────
echo "→ Pushing to GitHub..."
git push origin "$SHA:refs/heads/main"

# ── 3. Page checks and rollback (used by the steps below) ─────────────────────
pages_ok() {
  local path status ok=true
  for path in "${PAGES[@]}"; do
    status=""
    for _ in 1 2 3 4 5; do  # uvicorn may still be starting
      # `|| true`: under set -e a refused connection would exit before the rollback
      status=$("${SSH[@]}" "curl -s -m 20 -o /dev/null -w '%{http_code}' '$LOCAL_URL$path'" || true)
      [ "$status" = "200" ] && break
      sleep 2
    done
    if [ "$status" != "200" ]; then
      echo "  FAIL $path → HTTP $status" >&2
      ok=false
    else
      echo "  OK   $path → $status"
    fi
  done
  [ "$ok" = "true" ]
}

# Remote exit codes: 0 rolled back, 3 the marker on oracle is not from this run, anything else: the rollback
# did not finish. Safe to repeat after a dropped connection.
remote_rollback() {
  "${SSH[@]}" "bash -s -- '$RUN_ID'" << 'ROLLBACK'
main() {
  set -euo pipefail
  cd /home/ubuntu/observatory
  exec 9> .git/obs-deploy.lock
  flock -w 180 9 || { echo "ERROR: the deploy is still busy on oracle" >&2; exit 5; }  # it outlives a dropped connection

  local run="" prev=""
  if [ -f .git/obs-deploy ]; then read -r run prev < .git/obs-deploy || true; fi  # empty file: read fails
  if [ "$run" != "$1" ]; then exit 3; fi

  # --hard, so the next deploy finds HEAD, index and files in agreement. Untracked and ignored files (data/,
  # the database) stay, and the tree was clean when this run started.
  echo "  Rolling back to $prev"
  git reset -q --hard "$prev"
  if [ -f dashboard.html.bak ]; then
    cp dashboard.html.bak dashboard.html
    echo "  Restored dashboard.html from backup"
  fi
  sudo systemctl restart observatory || true  # the page checks that follow decide
}
main "$@"; exit
ROLLBACK
}

rollback_and_exit() {
  local rc=0
  echo "→ $1 — rolling back..." >&2
  for _ in 1 2 3 4 5; do
    rc=0
    remote_rollback || rc=$?
    [ "$rc" = "255" ] || break  # 255: ssh itself failed
    sleep 10
  done
  case "$rc" in
    3) echo "→ This run has nothing to roll back on oracle. Deploy FAILED." >&2
       exit 1 ;;
    0) echo "→ Checking the pages after the rollback..." >&2
       if pages_ok; then
         echo "→ Rollback complete, the old version is healthy. Deploy FAILED." >&2
         exit 1
       fi
       echo "→ Rolled back, but the site is STILL DOWN. Look at: ssh oracle journalctl -u observatory -n 50" >&2
       exit 2 ;;
    *) echo "→ ROLLBACK DID NOT RUN (exit $rc): oracle may still be on $SHA. Deploy FAILED." >&2
       echo "  The commit to go back to is the second word in /home/ubuntu/observatory/.git/obs-deploy." >&2
       exit 2 ;;
  esac
}

# ── 4. Oracle: back up, write this run's marker, pull, build, restart ─────────
# .git/obs-deploy holds "<run id> <commit to go back to>".
# main() makes bash read the whole script before it runs anything, so a cut connection cannot run half of it.
echo "→ Deploying on oracle..."
DEPLOY_RC=0
"${SSH[@]}" "bash -s -- '$RUN_ID' '$SHA'" << 'REMOTE' || DEPLOY_RC=$?
main() {
  set -euo pipefail
  cd /home/ubuntu/observatory
  local run=$1 sha=$2 head edits path keys clash=""

  exec 9> .git/obs-deploy.lock
  flock -n 9 || { echo "ERROR: another deploy is running on oracle" >&2; exit 1; }

  # Nothing changes until all of these pass
  edits=$(git status --porcelain --untracked-files=no)
  if [ -n "$edits" ]; then
    printf 'ERROR: tracked files were edited on oracle; a rollback would discard them:\n%s\n' "$edits" >&2
    exit 1
  fi
  git -c gc.auto=0 fetch -q origin main  # a background gc would inherit the lock and keep it
  head=$(git rev-parse HEAD)
  git merge-base --is-ancestor "$head" "$sha" \
    || { echo "ERROR: oracle is on $head, which is not part of $sha" >&2; exit 1; }
  # Personal content that is not in the public repo. Copy it by hand; nothing here ever writes these two.
  for path in data/processed/private.json data/processed/chapters.html; do
    [ -s "$path" ] || { echo "ERROR: $path is missing on oracle; copy it from the Mac first" >&2; exit 1; }
  done
  # The new commit names the keys it reads: private("key", ...), see scripts/db.py
  keys=$(git grep -hoE 'private\("[a-z_]+"' "$sha" -- 'scripts/*.py' | cut -d'"' -f2) \
    || { echo "ERROR: found no private() keys in $sha" >&2; exit 1; }
  python3 -c '
import json, sys
try:
    data = json.load(open("data/processed/private.json", encoding="utf-8"))
except ValueError as e:
    sys.exit(f"ERROR: data/processed/private.json on oracle is not valid JSON: {e}")
missing = set(sys.argv[1:]) - set(data if isinstance(data, dict) else [])
if missing:
    sys.exit("ERROR: data/processed/private.json on oracle lacks " + ", ".join(sorted(missing)))
' $keys
  # git overwrites ignored files without asking, and a rollback would then delete them
  while IFS= read -r -d '' path; do
    if [ -e "$path" ] || [ -L "$path" ]; then clash+="  $path"$'\n'; fi
  done < <(git diff --no-renames --name-only --diff-filter=A -z "$head" "$sha")
  if [ -n "$clash" ]; then
    printf 'ERROR: this commit adds files that already exist untracked on oracle:\n%s' "$clash" >&2
    exit 1
  fi

  rm -f dashboard.html.bak
  if [ -f dashboard.html ]; then
    cp dashboard.html dashboard.html.bak
    echo "  Backed up dashboard.html"
  fi
  echo "$run $head" > .git/obs-deploy.tmp
  mv .git/obs-deploy.tmp .git/obs-deploy
  echo "  Rollback ref: $head"

  git -c gc.auto=0 merge -q --ff-only "$sha"

  echo "  Building dashboard..."
  .venv/bin/python scripts/build_dashboard.py
  echo "  Build OK ($(wc -c < dashboard.html) bytes)"

  sudo systemctl restart observatory
  sleep 2
  sudo systemctl is-active --quiet observatory || { echo "ERROR: Service failed to start" >&2; exit 1; }
  echo "  Service restarted OK"
}
main "$@"; exit
REMOTE
[ "$DEPLOY_RC" = "0" ] || rollback_and_exit "DEPLOY STEP FAILED ON ORACLE (exit $DEPLOY_RC)"

# ── 5. Health checks ──────────────────────────────────────────────────────────
echo "→ Health-checking live pages..."
PUBLIC=$(curl -s -m 20 -o /dev/null -w "%{http_code}" "$BASE_URL/" || true)
if [ "$PUBLIC" != "401" ]; then
  # Warn only: nginx/tunnel problems are not fixed by rolling back the app
  echo "  ⚠️  public $BASE_URL/ → HTTP ${PUBLIC:-none} (expected 401 from the basic-auth gate)" >&2
else
  echo "  OK   public auth gate → 401"
fi
pages_ok || rollback_and_exit "HEALTH CHECK FAILED"

# ── 6. Oracle (Ask) end-to-end probe — warn only: a rollback can't fix an expired Claude login ──
ORACLE=$("${SSH[@]}" "curl -s -m 90 '$LOCAL_URL/api/oracle/health?fresh=1'" || true)
if echo "$ORACLE" | grep -q '"ok":true'; then
  echo "  OK   oracle answers ($ORACLE)"
else
  echo "" >&2
  echo "  ⚠️  ORACLE IS BROKEN — Ask will fail: $ORACLE" >&2
  echo "  ⚠️  Fix: see AGENTS.md → Oracle auth" >&2
fi

echo "→ Deploy complete ✓"
