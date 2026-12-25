"""Regression ME-873: the documented browser run cannot dismiss picks or write anything on a real site.

Runs the Playwright specs against a local stand-in for the live site: the real server on a temp fixture
database, without the throwaway marker of oracle_local_server.py. Never contacts the live site.
Needs node_modules (npm install) and Playwright's Chromium. Takes about a minute.
"""

from __future__ import annotations

import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

import use_project_venv  # noqa: F401  re-runs under the project venv when fastapi is missing (ME-397)

ROOT = Path(__file__).resolve().parents[1]
BROWSER = ROOT / "evals" / "browser"
failures = 0

PROBE = """
import { test, expect } from "%s";
test("a click on Dismiss is stopped in the browser", async ({ page }) => {
  await page.goto("/picks");
  const stopped = page.waitForEvent("requestfailed", r => r.url().includes("/api/recs/") && r.method() === "POST");
  await page.locator(".action-btn.dismiss").first().click();
  await stopped;
});
"""


# Ways around guard.ts, and the samples that prove each one is caught.
UNGUARDED = r"@playwright/test|newContext\(|newPage\(|\.launch\w*\("  # a page guard.ts never saw
WRITES = r"request\.(post|put|patch|delete|fetch)\(|\.unroute\w*\(|\.(continue|fetch)\("  # skips its route
BYPASSES = {
    "browser.newPage()": "const page = await browser.newPage();",
    "browser.newContext()": "const ctx = await browser.newContext({});",
    "page.route() with continue()": "await page.route('**/*', route => route.continue());",
    "page.route() with fetch()": "await page.route('**/*', async r => r.fulfill({ response: await r.fetch() }));",
    "page.unrouteAll()": "await page.unrouteAll();",
    "page.request.post()": "await page.request.post('/api/recs/1', {});",
}


def bypasses(spec: str) -> bool:
    if re.search(UNGUARDED, spec):
        return True
    return bool(re.search(WRITES, spec)) and "test.beforeEach(({ request }) => requireThrowaway(request));" not in spec


def check(label, condition, info=""):
    global failures
    print(f"{'PASS' if condition else 'FAIL'} ME-873: {label}" + (f" ({info})" if not condition and info else ""))
    failures += not condition


def dump(db: Path) -> list[str]:
    conn = sqlite3.connect(db)
    try:
        return list(conn.iterdump())
    finally:
        conn.close()


def dismissed(db: Path) -> int:
    conn = sqlite3.connect(db)
    try:
        return conn.execute("SELECT COUNT(*) FROM recommendations WHERE status='dismissed'").fetchone()[0]
    finally:
        conn.close()


def playwright(url: str, *args: str, **extra: str) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if not k.startswith("OBS_")}
    env.update(OBS_BASE_URL=url, OBS_AUTH_USER="nobody", OBS_AUTH_PASS="nothing", **extra)
    # flybot searches Open Library, a real outside service this check does not need.
    return subprocess.run(["npx", "--no-install", "playwright", "test", "--grep-invert", "flybot", *args], cwd=ROOT,
                          env=env, capture_output=True, text=True, timeout=200, stdin=subprocess.DEVNULL)


def tally(run: subprocess.CompletedProcess) -> str:
    return ", ".join(re.findall(r"^\s+(\d+ (?:passed|failed|skipped))", run.stdout, re.M)) or run.stderr[-200:]


def main() -> int:
    for spec in sorted(BROWSER.glob("*.spec.ts")):
        check(f"{spec.name} does not go around guard.ts", not bypasses(spec.read_text()))
    for name, line in BYPASSES.items():
        check(f"a spec with {name} is caught", bypasses(f'import {{ test }} from "./guard";\n{line}\n'))

    tmp = Path(tempfile.mkdtemp(prefix="me873-browser-")).resolve()
    db = tmp / "fixture-db" / "entertainment.db"
    env = {**os.environ, "HOME": str(tmp), "OBS_DB_PATH": str(db), "OBS_CLAUDE_CLI": "/usr/bin/false",
           "OBS_CLAUDE_TOKEN_FILE": str(tmp / "no-token")}
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    server = None
    try:
        subprocess.run([sys.executable, "scripts/load_fixtures.py"], cwd=ROOT, env=env, check=True, capture_output=True)
        server = subprocess.Popen([sys.executable, "-m", "uvicorn", "server:app", "--port", str(port)], cwd=ROOT,
                                  env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(60):
            try:
                urllib.request.urlopen(f"{url}/api/recs", timeout=2)
                break
            except OSError:
                time.sleep(0.5)
        before = dump(db)

        run = playwright(url)
        check("the documented full run changes nothing in the database", dump(db) == before,
              f"{dismissed(db)} pick(s) dismissed; {tally(run)}")
        check("the documented full run really ran", " passed" in run.stdout, tally(run))

        before = dump(db)
        run = playwright(url, "evals/browser/oracle-sessions.spec.ts", OBS_ORACLE_LOCAL="1")
        check("the writing spec refuses a server without the throwaway marker",
              dump(db) == before and "oracle_local_server.py only" in run.stdout and " passed" not in run.stdout, tally(run))

        probes = tmp / "probes"
        probes.mkdir()
        (probes / "dismiss.spec.ts").write_text(PROBE % (BROWSER / "guard"))
        (tmp / "probe.config.ts").write_text(f'export default {{ testDir: "{probes}", use: {{ baseURL: "{url}" }} }};')
        run = playwright(url, "--config", str(tmp / "probe.config.ts"))
        check("a spec that clicks Dismiss is stopped in the browser", dump(db) == before and "1 passed" in run.stdout,
              f"{dismissed(db)} pick(s) dismissed; {tally(run)}")
    finally:
        if server:
            server.terminate()
            server.wait(timeout=15)
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"{'FAILED' if failures else 'OK'}: {failures} failure(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
