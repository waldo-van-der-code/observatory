"""Regression ME-873: the fixture loader and the demo build never touch the real database or its output.

Offline. Works in a temp copy of the repo with a pretend "real" database in it, never in the checkout.
"""

from __future__ import annotations

import hashlib
import html
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

import use_project_venv  # noqa: F401  re-runs under the project venv when fastapi is missing (ME-397)

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from db import init_db  # noqa: E402

SECRET = "Real Pick Of Waldo"
failures = 0


def check(label, condition, info=""):
    global failures
    print(f"{'PASS' if condition else 'FAIL'} ME-873: {label}" + (f" ({info})" if not condition and info else ""))
    failures += not condition


def copy_repo(tmp: Path) -> Path:
    repo = tmp / "repo"
    for name in ("scripts", "config", "data/fixtures", "static", "docs"):
        shutil.copytree(ROOT / name, repo / name, ignore=shutil.ignore_patterns("__pycache__"))
    for name in ("brain.html", "server.py", "ask-oracle.html", ".gitignore"):
        shutil.copy(ROOT / name, repo / name)
    return repo


# Personal content the app shows and the public repo must not hold; next to the database, see db.private().
PRIVATE = ("private.json", "chapters.html")
VALUES = {
    "zone_exemplars": {"DRAMA": [f"map {SECRET}"]}, "favourite_podcasts": [f"podcast {SECRET}"],
    "comics_note": f"note {SECRET}", "youtube_topic_colors": {f"topic {SECRET}": "#abcdef"},
    "youtube_ring_legend": [["#abcdef", f"legend {SECRET}"]],
    "youtube_background": [["quiet", f"background {SECRET}", "#fedcba"]],
    "hidden_artists": [f"artist {SECRET}"], "noise_artists": [SECRET], "netflix_profile": SECRET, "comics_sheet": SECRET}


def plant_private(folder: Path) -> None:
    (folder / "chapters.html").write_text(f"<p>chapter {SECRET}</p>")
    (folder / "private.json").write_text(json.dumps(VALUES))


def plant_inputs(repo: Path, home: Path) -> None:
    """The marker in every other place that holds real data and that a build could read."""
    trail = {"topic": SECRET, "distinct_days": 9, "capped_min": 90, "interest_score": 5, "return_rate": 2}
    for path, text in {
        "data/cache/youtube_curiosity_trails.json": json.dumps([trail]),
        "data/cache/dismissed_recs.json": "[1]",
        "data/cache/brain_art/DRAMA.png": SECRET,
        "data/raw/imdb_ratings.csv": SECRET,
        "data/raw/goodreads_import.csv": SECRET,
        "static/map-pieces/DRAMA.png": SECRET,   # gitignored: derived from his listening and viewing
        "static/icon-private.png": SECRET,
        "dashboard.html.tmp": SECRET,  # left behind by an interrupted rebuild
        "dashboard.html.bak": SECRET,
    }.items():
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text(text)
    plant_private(repo / "data" / "processed")
    (home / ".config" / "tmdb").mkdir(parents=True)
    (home / ".config" / "tmdb" / "key").write_text(SECRET)


# Loaded by every Python the build starts: writes down each file it opens.
SPY = """
import os, sys
def _spy(event, args, log=os.environ["ME873_LOG"]):
    if event in ("open", "sqlite3.connect") and isinstance(args[0], (str, bytes)):
        fd = os.open(log, os.O_WRONLY | os.O_APPEND | os.O_CREAT) if not os.fsdecode(args[0]) == log else None
        if fd is not None:
            os.write(fd, (os.path.realpath(os.fsdecode(args[0])) + "\\n").encode()); os.close(fd)
sys.addaudithook(_spy)
"""


def words(text: str) -> list[str]:
    text = re.sub(r"<style\b.*?</style>|<!--.*?-->|<[^>]+>", " ", text, flags=re.S)
    return re.findall(r"[^\W_]+", html.unescape(text).lower())


def shared_with_real(docs: Path) -> dict[str, int] | None:
    """How much of the owner's private files is in the public files. Counts only, never the text.

    None in a checkout without those files. Names are looked for on the demo pages only: a famous artist may be
    in a genre table for another reason.
    """
    folder = ROOT / "data" / "processed"
    if not all((folder / name).exists() for name in PRIVATE):
        return None
    private, chapters = json.loads((folder / "private.json").read_text()), (folder / "chapters.html").read_text()
    pills = re.findall(r'class="ch-pill">(.*?)</span>', chapters, re.S)
    lists = [v for v in re.findall(r'class="ch-media-val">(.*?)</div>', chapters, re.S) if "ch-pill" not in v]
    works = {re.sub(r"\s*\d+/\d+\s*$", "", w) for w in pills + [x for v in lists for x in v.split("·")]}

    pages = {p.name: words(p.read_text()) for p in docs.glob("*.html")}
    tracked = subprocess.run(["git", "-C", str(ROOT), "ls-files", "-z"], check=True, capture_output=True, text=True)
    files = [ROOT / name for name in tracked.stdout.split("\0") if name]
    source = [words(p.read_text(errors="ignore")) for p in files if p.is_file() and p.suffix not in (".png", ".jpg", ".ico")]
    phrases = lambda w: {" ".join(w[i:i + 6]) for i in range(len(w) - 5)}  # noqa: E731
    public = set().union(*map(phrases, [*pages.values(), *source]))

    def named(names, on=pages) -> int:
        text = " | ".join(" ".join(pages[p]) for p in on)
        return sum(f" {' '.join(words(n))} " in f" {text} " for n in names)

    return {"chapter phrases": len(phrases(words(chapters)) & public),
            "comics note phrases": len(phrases(words(private["comics_note"])) & public),
            "chapter titles and artists": named(works), "favourite podcasts": named(private["favourite_podcasts"]),
            "other private values": sum(f" {' '.join(words(v))} " in f" {' '.join(w)} " for w in [*pages.values(), *source] for v in [
                private["netflix_profile"], private["comics_sheet"], *private["noise_artists"],
                *(label for _, label, _ in private["youtube_background"])]),
            # The fixture library has some famous directors too, so only the map counts.
            "map artists": named((n for names in private["zone_exemplars"].values() for n in names[:4]), on=["brain.html"])}


def tracked_leaks(repo: Path) -> list[str]:
    """Files with the marker that git would commit."""
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    names = subprocess.run(["git", "ls-files", "-coz", "--exclude-standard"], cwd=repo, check=True, capture_output=True, text=True)
    return sorted({n for n in names.stdout.split("\0") if n and SECRET.encode() in (repo / n).read_bytes()})


APP = """
import re, sqlite3, subprocess, sys
import server
from fastapi.testclient import TestClient
conn = sqlite3.connect(server.DB_PATH)
conn.execute("INSERT INTO media_items (id, media_type, title) VALUES ('p', 'podcast', 'podcast %(s)s')")
conn.execute("INSERT INTO user_interactions (media_id, interaction) VALUES ('p', 'completed')")
conn.execute("INSERT INTO youtube_videos (video_id, title, duration_sec) VALUES ('v', 'x', 600)")
conn.execute("INSERT INTO youtube_video_enrichment (video_id, ambient_class, topics) VALUES ('v', 'foreground', '[\\"topic %(s)s\\"]')")
conn.execute("INSERT INTO youtube_watch_events (video_id, watched_at) VALUES ('v', '2025-01-01T10:00:00')")
conn.execute("INSERT INTO youtube_videos (video_id, title, duration_sec) VALUES ('q', 'x', 600)")
conn.execute("INSERT INTO youtube_video_enrichment (video_id, ambient_class, topics) VALUES ('q', 'quiet', '[]')")
conn.execute("INSERT INTO youtube_watch_events (video_id, watched_at) VALUES ('q', '2025-01-02T10:00:00')")
conn.execute("CREATE TABLE IF NOT EXISTS spotify_plays (ended_at, track, artist, album, ms_played)")
conn.executemany("INSERT INTO spotify_plays (ended_at, track, artist, album, ms_played) VALUES (?, 'track %(s)s', 'artist %(s)s', 'x', 60000)",
                 [(f"2025-01-01T10:{i:02d}:00",) for i in range(60)])
conn.commit()
subprocess.run([sys.executable, "scripts/build_dashboard.py"], check=True, stdout=subprocess.DEVNULL)
with TestClient(server.app, raise_server_exceptions=False) as client:
    pages = {p: client.get(p) for p in ("/", "/brain", "/ask", "/picks", "/api/recs", "/api/brain/zones")}
print("status", *(r.status_code for r in pages.values()))
print("shown", *(name for name, on in {
    "podcast": re.search(r"podcast %(s)s[^<]*<span[^>]*>Huge fan", pages["/"].text), "note": "note %(s)s" in pages["/"].text,
    "topic": "background:#abcdef;flex-shrink:0" in pages["/"].text,
    "background": "background %(s)s: 1" in pages["/"].text and 'background:#fedcba;flex-shrink:0" title="quiet"' in pages["/"].text,
    "track": "track %(s)s" in pages["/"].text, "legend": "legend %(s)s" in pages["/"].text,
    "map": "map %(s)s" in pages["/api/brain/zones"].text, "chapter": "chapter %(s)s" in pages["/brain"].text}.items() if on))
print("section", "hidden" if re.search(r'<section id="chapters-section" hidden>\\s*</section>', pages["/brain"].text) else "visible")
""" % {"s": SECRET}


def leaks(repo: Path) -> list[str]:
    return sorted(str(p.relative_to(repo / "docs")) for p in (repo / "docs").rglob("*")
                  if p.is_file() and SECRET.encode() in p.read_bytes())


def broken_links(docs: Path) -> list[str]:
    """Links and assets GitHub Pages cannot serve: a path that needs the server, or a file that is not in docs/."""
    broken = set()
    for page in docs.glob("*.html"):
        for ref in re.findall(r'(?:src|href)="([^"]+)"', page.read_text()):
            if "$" not in ref and not re.match(r"[a-z]+:|//|#", ref) \
                    and (ref.startswith("/") or not (docs / re.split(r"[?#]", ref)[0]).exists()):
                broken.add(f"{page.name}: {ref}")
    return sorted(broken)


def plant_real(repo: Path) -> list[Path]:
    """A database, map, brain and dashboard that stand in for the real ones."""
    real = repo / "data" / "processed"
    real.mkdir(parents=True)
    conn = sqlite3.connect(real / "entertainment.db")
    init_db(conn)
    conn.execute("INSERT INTO media_items (id, media_type, title) VALUES ('real:1', 'film', ?)", (SECRET,))
    conn.commit()
    conn.close()
    (real / "map_data.json").write_text('{"nodes": [], "note": "%s"}' % SECRET)
    (real / "brain_data.json").write_text('[{"id": "%s"}]' % SECRET)
    (repo / "dashboard.html").write_text(f"<html><head></head><body>{SECRET}</body></html>")
    return [real / "entertainment.db", real / "map_data.json", real / "brain_data.json", repo / "dashboard.html"]


def digest(paths: list[Path]) -> dict[str, str]:
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() if p.exists() else "DELETED" for p in paths}


def changed(before: dict, paths: list[Path]) -> str:
    after = digest(paths)
    return ", ".join(f"{n} {'deleted' if after[n] == 'DELETED' else 'changed'}" for n in before if after[n] != before[n])


def run(repo: Path, *cmd: str, db: Path | None = None, **extra: str) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if not k.startswith("OBS_")}
    env["PATH"] = f"{Path(sys.executable).parent}{os.pathsep}{env.get('PATH', '')}"
    if db:
        env["OBS_DB_PATH"] = str(db)
    env.update(extra)
    return subprocess.run(cmd, cwd=repo, env=env, capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL)


def titles(db: Path) -> int:
    conn = sqlite3.connect(db)
    try:
        return conn.execute("SELECT COUNT(*) FROM media_items").fetchone()[0]
    finally:
        conn.close()


def scenario(name: str):
    tmp = Path(tempfile.mkdtemp(prefix=f"me873-{name}-")).resolve()
    repo = copy_repo(tmp)
    real = plant_real(repo)
    return tmp, repo, real, digest(real)


LOAD = (sys.executable, "scripts/load_fixtures.py")


def main() -> int:
    tmps = []

    for flags in (("--reset",), ()):
        tmp, repo, real, before = scenario("default")
        tmps.append(tmp)
        r = run(repo, *LOAD, *flags)
        diff = changed(before, real)
        name = " ".join(("load_fixtures.py", *flags))
        check(f"{name} leaves the real database and map alone", not diff, diff)
        check(f"{name} without a fixture database refuses", r.returncode != 0, f"exit {r.returncode}")

    tmp, repo, real, before = scenario("elsewhere")
    tmps.append(tmp)
    fixture = tmp / "fixture-db" / "entertainment.db"
    first = run(repo, *LOAD, "--reset", db=fixture)
    diff = changed(before, real)
    check("--reset with OBS_DB_PATH elsewhere leaves the real files alone", not diff, diff)
    count = titles(fixture) if fixture.exists() else 0
    again = run(repo, *LOAD, "--reset", db=fixture)
    check("a fixture database loads and resets", first.returncode == again.returncode == 0 and count > 0
          and titles(fixture) == count, (first.stderr + again.stderr)[-300:])
    brain = run(repo, sys.executable, "scripts/build_brain.py", db=fixture)
    diff = changed(before, real)
    check("build_brain.py on a fixture database leaves the real files alone", brain.returncode == 0 and not diff,
          diff or brain.stderr[-300:])

    # A real database that ends up behind a fixture path is still refused.
    tmp, repo, real, before = scenario("disguised")
    tmps.append(tmp)
    copied = tmp / "fixture-db" / "entertainment.db"
    copied.parent.mkdir()
    shutil.copy(real[0], copied)
    r = run(repo, *LOAD, "--reset", db=copied)
    check("a database without the fixture marker is refused in a fixture folder",
          r.returncode != 0 and titles(copied) == 1, f"exit {r.returncode}, {titles(copied)} titles")
    link = tmp / "link" / "fixture-db"
    link.parent.mkdir()
    link.symlink_to(real[0].parent)
    r = run(repo, *LOAD, "--reset", db=link / "entertainment.db")
    diff = changed(before, real)
    check("a symlink to the real folder is refused", r.returncode != 0 and not diff, diff or f"exit {r.returncode}")

    # No database there yet, so only following the link shows that this is the real folder.
    r = run(repo, *LOAD, db=link / "new.db")
    diff = changed(before, real)
    check("a new file behind a symlink to the real folder is refused", r.returncode != 0 and not diff,
          diff or f"exit {r.returncode}")
    link = real[0].parent / "link.db"
    link.symlink_to(tmp / "other" / "fixture-db" / "entertainment.db")
    r = run(repo, *LOAD, db=link)
    diff = changed(before, real)
    check("a link inside the real folder is refused", r.returncode != 0 and not diff, diff or f"exit {r.returncode}")

    tmp, repo, real, before = scenario("demo")
    tmps.append(tmp)
    home, spy, log = tmp / "home", tmp / "spy", tmp / "opened.log"
    home.mkdir()
    spy.mkdir()
    (spy / "sitecustomize.py").write_text(SPY)
    plant_inputs(repo, home)
    r = run(repo, "bash", "scripts/build_demo.sh", HOME=str(home), PYTHONPATH=str(spy), ME873_LOG=str(log))
    diff = changed(before, real)
    check("build_demo.sh leaves the real files alone", not diff, diff)
    check("build_demo.sh works", r.returncode == 0, (r.stdout + r.stderr)[-400:])
    check("build_demo.sh puts nothing real in the public docs/", not leaks(repo), ", ".join(leaks(repo)))
    planted = [n for n in tracked_leaks(repo) if n not in ("static/icon-private.png",)]
    check("the private files and everything built from them stay out of git", not planted, ", ".join(planted))
    shared = shared_with_real(repo / "docs")
    if shared is None:
        print("SKIP ME-873: no private files in this checkout, so no comparison with the owner's own text")
    else:
        check("the public files share nothing with the private ones", not any(shared.values()), str(shared))
    check("every link and asset on the demo pages works without the server", not broken_links(repo / "docs"),
          ", ".join(broken_links(repo / "docs")))
    check("the demo has watch topics", 'title="return rate"' in (repo / "docs" / "analytics.html").read_text())
    check("build_demo.sh does not show which zones have private art",
          '"art_cached":true' not in (repo / "docs" / "brain.html").read_text())
    opened = {Path(line) for line in log.read_text().splitlines()} if log.exists() else set()
    private = sorted(str(p.relative_to(tmp)) for p in opened if p.is_relative_to(home) or (
        p.is_relative_to(repo / "data") and not p.is_relative_to(repo / "data" / "fixtures")))
    check("build_demo.sh opens nothing in data/ or the home folder except the fixtures",
          repo / "data" / "fixtures" / "fixture_data.json" in opened and not private, ", ".join(private) or "no log")

    # bake_demo alone must not fall back to the real dashboard.
    tmp, repo, real, before = scenario("bake")
    tmps.append(tmp)
    r = run(repo, sys.executable, "scripts/bake_demo.py")
    check("bake_demo.py without a fixture database refuses", r.returncode != 0 and not leaks(repo),
          f"exit {r.returncode}, real data in {', '.join(leaks(repo)) or 'nothing'}")

    # The app itself, on its default database. Last column: lines about the private files in the log.
    broken = {"private.json": b"", "chapters.html": b"<p>\xff</p>"}
    wrong = {key: [[5]] for key in VALUES} | {"zone_exemplars": {"DRAMA": None}, "youtube_ring_legend": [["#abcdef"]]}
    for private, label, said, logged in (
            (None, "the app shows what is in the private files", "shown podcast note topic background legend map chapter\nsection visible", 0),
            ({}, "without the private files every page still answers and the chapters are hidden", "shown track\nsection hidden", 0),
            # One line from the dashboard build, one from the Taste Map, one about the chapters
            (broken, "an empty private.json and chapters that are not UTF-8 count as missing, with a line in the log", "shown track\nsection hidden", 3),
            ({"private.json": b'{"comics_note": '}, "a cut-off private.json counts as missing", "shown track\nsection hidden", 2),
            ({"private.json": b"[]"}, "a private.json that is not an object counts as missing", "shown track\nsection hidden", 2),
            ({"private.json": json.dumps(wrong).encode()}, "wrongly shaped values count as missing", "shown track\nsection hidden", 7)):
        tmp, repo, real, before = scenario("app")
        tmps.append(tmp)
        fixture = tmp / "fixture-db" / "entertainment.db"
        run(repo, *LOAD, db=fixture)
        for name in ("entertainment.db", "map_data.json"):
            shutil.copy(fixture.parent / name, real[0].parent / name)
        if private is None:
            plant_private(real[0].parent)
        for name, content in (private or {}).items():
            (real[0].parent / name).write_bytes(content)
        r = run(repo, sys.executable, "-c", APP)
        lines = [line for line in r.stderr.splitlines() if line.startswith(PRIVATE)]
        check(label, f"status{' 200' * 6}\n{said}\n" in r.stdout and len(lines) == logged,
              r.stdout[-200:] + r.stderr[-300:] + f" {len(lines)} log lines")

    # data/fixture-db is a neighbour of the real data/cache.
    tmp, repo, real, before = scenario("server")
    tmps.append(tmp)
    plant_inputs(repo, tmp / "home")
    fixture = repo / "data" / "fixture-db" / "entertainment.db"
    page = tmp / "dashboard.html"
    run(repo, *LOAD, db=fixture)
    r = run(repo, sys.executable, "scripts/build_dashboard.py", "--out", str(page), db=fixture)
    check("a dashboard on a fixture database ignores the real cache",
          r.returncode == 0 and SECRET not in page.read_text(), r.stderr[-300:] or "real trail on the page")
    r = run(repo, sys.executable, "-c", "import server; print(server.api_brain_zones().body.decode())", db=fixture)
    check("the server on a fixture database serves the fixture Taste Map",
          r.returncode == 0 and '"DRAMA"' in r.stdout and SECRET not in r.stdout,
          r.stderr[-300:] or "served the real brain_data.json")
    r = run(repo, sys.executable, "-c", "import sys; sys.path.insert(0, 'scripts'); import build_brain, build_dashboard, "
            "db; print(db.CACHE_DIR, build_dashboard.DISMISSED, build_brain.OUT_PATH, sep='\\n')")
    check("without OBS_DB_PATH the app keeps its own paths", r.stdout.split("\n")[:3] == [
        str(repo / "data" / "cache"), str(repo / "data" / "cache" / "dismissed_recs.json"),
        str(repo / "data" / "processed" / "brain_data.json")], (r.stdout + r.stderr)[-300:])

    for tmp in tmps:
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"{'FAILED' if failures else 'OK'}: {failures} failure(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
