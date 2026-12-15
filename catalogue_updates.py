"""Import new linked titles and serve incremental catalogue updates over the LAN."""

from contextlib import closing
from dataclasses import dataclass
from hashlib import sha256
from http.client import HTTPException
from io import BytesIO
import json
import os
from pathlib import Path
import re
import sqlite3
from threading import BoundedSemaphore, Condition, Thread
import time
import unicodedata
from urllib.parse import urlsplit
from urllib.request import urlopen
from uuid import uuid4
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZipFile

from scripts.enrich_cast import save_cast
from scripts.enrich_johns_movies import api, choose
from tvplay.links import MESSAGE_LINK
from tvplay.operations import event


INTERVAL = 3 * 24 * 60 * 60
MAX_DOCUMENT_BYTES = 32 * 1024 * 1024
PAGE_SIZE = 25
PUBLICATION_READY = Condition()
WAITERS = BoundedSemaphore(16)
WORD = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
REL_ID = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
VIDEO = re.compile(r"https://t\.me/c/[0-9]{1,20}/[0-9]{1,12}(?![0-9/])")
TITLE_YEAR = re.compile(r"^(.+?)(?:\s+[([]?|[([])(18\d{2}|19\d{2}|20\d{2}|21\d{2})[)\]]?$")


@dataclass(frozen=True)
class Entry:
    title: str
    year: int | None
    link: str


def tmdb_key(env_file: Path):
    key = os.environ.get("TMDB_API_KEY", "").strip()
    if key or not env_file.is_file():
        return key
    for line in env_file.read_text(encoding="utf-8-sig").splitlines():
        name, separator, value = line.partition("=")
        if separator and name.strip() == "TMDB_API_KEY":
            return value.strip().strip("'\"")
    return ""


def source_export(url):
    parsed = urlsplit(url)
    match = re.fullmatch(r"/document/d/([\w-]+)(?:/.*)?", parsed.path)
    if parsed.scheme != "https" or parsed.netloc != "docs.google.com" or not match:
        raise ValueError("Expected a Google Docs sharing URL")
    export = f"https://docs.google.com/document/d/{match[1]}/export?format=docx"
    with urlopen(export, timeout=30) as response:
        data = response.read(MAX_DOCUMENT_BYTES + 1)
    if len(data) > MAX_DOCUMENT_BYTES:
        raise ValueError("Catalogue document exceeds the size limit")
    return data


def document_entries(data):
    with ZipFile(BytesIO(data)) as archive:
        def xml(name):
            if archive.getinfo(name).file_size > MAX_DOCUMENT_BYTES:
                raise ValueError("Catalogue document XML exceeds the size limit")
            return ET.fromstring(archive.read(name))

        document = xml("word/document.xml")
        rels = xml("word/_rels/document.xml.rels") if "word/_rels/document.xml.rels" in archive.namelist() else ()
        links = {rel.get("Id"): rel.get("Target", "") for rel in rels}

    def words(element):
        return "".join(node.text or "" for node in element.iter(WORD + "t"))

    def entry(label, link):
        label = " ".join(label.split()).strip(" -–—:|•\t")
        if not label or len(label) > 300 or VIDEO.search(label):
            return None
        match = TITLE_YEAR.fullmatch(label)
        return Entry(match[1].strip(), int(match[2]), link) if match else Entry(label, None, link)

    seen = set()
    for paragraph in document.iter(WORD + "p"):
        anchors = [(words(node), links.get(node.get(REL_ID), "")) for node in paragraph.iter(WORD + "hyperlink")]
        anchors = [(label, url) for label, url in anchors if MESSAGE_LINK.fullmatch(url)]
        plain = "".join(words(node) for node in paragraph if node.tag != WORD + "hyperlink")
        candidates = []
        for label, link in anchors:
            if len(anchors) == 1 and (label == link or label.strip().casefold() in {"watch", "play", "video", "link"}):
                label = plain
            candidates.append((label, link))
        if not anchors:
            matches = list(VIDEO.finditer(plain))
            if len(matches) == 1:
                candidates.append((plain[:matches[0].start()], matches[0][0]))
        for label, link in candidates:
            result = entry(label, link)
            if result and link not in seen:
                seen.add(link)
                yield result


def initialize(base, live):
    if not live.exists():
        live.parent.mkdir(parents=True, exist_ok=True)
        temp = live.with_name(f"{live.name}.{uuid4().hex}.tmp")
        try:
            with closing(sqlite3.connect(base.as_uri() + "?mode=ro", uri=True)) as source:
                with closing(sqlite3.connect(temp)) as target:
                    source.backup(target)
            # A second server can start concurrently. Publish only if still absent.
            try:
                if os.name == "nt":
                    temp.rename(live)
                else:
                    os.link(temp, live)
            except FileExistsError:
                pass
        finally:
            temp.unlink(missing_ok=True)
    with closing(sqlite3.connect(live, timeout=30)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS catalogue_feed (
            singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
            source_id TEXT NOT NULL, last_attempt INTEGER
        )""")
        db.execute("INSERT OR IGNORE INTO catalogue_feed (singleton, source_id) VALUES (1, ?)", (uuid4().hex,))
        db.execute("""CREATE TABLE IF NOT EXISTS catalogue_additions (
            movie_id INTEGER PRIMARY KEY REFERENCES movies(id),
            added_at INTEGER NOT NULL, revision INTEGER NOT NULL UNIQUE
        )""")
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name = 'catalogue_publications'").fetchone():
            db.execute("""CREATE TABLE catalogue_publications (
                revision INTEGER PRIMARY KEY, movie_json TEXT NOT NULL
            )""")
            db.execute("ALTER TABLE catalogue_feed ADD COLUMN last_completed_at INTEGER")
            # Old phones may have cursor positions from the draft feed.
            db.execute("UPDATE catalogue_feed SET source_id = ?", (uuid4().hex,))
            save_publications(db)


def reserve_run(db, now):
    with db:
        return db.execute("""UPDATE catalogue_feed SET last_attempt = ?
            WHERE last_attempt IS NULL OR last_attempt <= ?""", (now, now - INTERVAL)).rowcount == 1


def title_key(title):
    return " ".join(unicodedata.normalize("NFKC", title).casefold().split())


def import_entries(db, entries, now):
    inserted = 0
    ambiguous = []
    with db:
        db.execute("BEGIN IMMEDIATE")
        links, titles = set(), {}
        for movie_id, title, raw, year, link in db.execute(
            "SELECT id, title, source_title, release_year, telegram_url FROM movies"
        ):
            links.add(link.strip())
            source = TITLE_YEAR.fullmatch(raw.strip())
            for name in {title, source[1].strip() if source else raw} - {None, ""}:
                titles.setdefault(title_key(name), {})[movie_id] = year or (int(source[2]) if source else None)
        revision = db.execute("SELECT COALESCE(MAX(revision), 0) FROM catalogue_additions").fetchone()[0]
        for item in entries:
            if item.link in links:
                continue
            key = title_key(item.title)
            known = titles.get(key, {})
            candidates = [year for year in known.values() if year is None or item.year is None or item.year == year]
            if candidates:
                if len(candidates) > 1 or (item.year is not None and None in candidates):
                    ambiguous.append(item)
                continue
            # Keep IDs stable across server rebuilds and within the existing signed-int playback APIs.
            movie_id = stable_movie_id(item.link)
            if db.execute("SELECT 1 FROM movies WHERE id = ?", (movie_id,)).fetchone():
                ambiguous.append(item)
                continue
            db.execute("""INSERT INTO movies
                (id, source_title, title, release_year, telegram_url, source_page, tmdb_status)
                VALUES (?, ?, ?, ?, ?, 0, 'pending')""",
                (movie_id, item.title, item.title, item.year, item.link))
            revision += 1
            db.execute("INSERT INTO catalogue_additions VALUES (?, ?, ?)", (movie_id, now, revision))
            links.add(item.link)
            titles.setdefault(key, {})[movie_id] = item.year
            inserted += 1
    return inserted, ambiguous


def stable_movie_id(link):
    return 1_000_000_000 + int.from_bytes(sha256(link.encode()).digest()[:8], "big") % 1_000_000_000


def enrich_pending(db, key, stopping=None):
    for movie_id, title, year, tmdb_id in db.execute("""SELECT m.id, m.title, m.release_year, m.tmdb_id
        FROM movies m JOIN catalogue_additions a ON a.movie_id = m.id
        WHERE m.tmdb_status = 'pending' OR (m.tmdb_status = 'matched' AND NULLIF(m.poster_url, '') IS NULL)
        ORDER BY a.revision""").fetchall():
        if stopping is not None and stopping.is_set():
            return False
        try:
            if not tmdb_id:
                params = {"query": title}
                if year:
                    params["year"] = year
                match = choose(api("search/movie", key, params).get("results", []), title, year)
                if not match:
                    continue
                tmdb_id = match["id"]
            detail = api(f"movie/{tmdb_id}", key, {"append_to_response": "credits,external_ids"})
            if not detail or "credits" not in detail:
                continue
            poster, backdrop = detail.get("poster_path"), detail.get("backdrop_path")
            genres = {genre["name"] for genre in detail.get("genres", [])}
            if detail.get("adult"):
                genres.add("Adult")
            with db:
                db.execute("""UPDATE movies SET tmdb_id = ?, poster_url = ?, backdrop_url = ?, overview = ?,
                    runtime_minutes = ?, imdb_id = ?, tmdb_status = 'matched', cast_status = 'matched'
                    WHERE id = ?""", (detail["id"],
                    "https://image.tmdb.org/t/p/w500" + poster if poster else None,
                    "https://image.tmdb.org/t/p/w1280" + backdrop if backdrop else None,
                    detail.get("overview"), detail.get("runtime"),
                    (detail.get("external_ids") or {}).get("imdb_id") or detail.get("imdb_id"), movie_id))
                save_cast(db, movie_id, detail["credits"])
                for genre in sorted(genres):
                    db.execute("INSERT OR IGNORE INTO genres (name) VALUES (?)", (genre,))
                    db.execute("INSERT OR IGNORE INTO movie_genres SELECT ?, id FROM genres WHERE name = ?", (movie_id, genre))
                db.execute("""UPDATE catalogue_additions SET revision =
                    (SELECT MAX(revision) + 1 FROM catalogue_additions) WHERE movie_id = ?""", (movie_id,))
            time.sleep(0.25)
        except (OSError, RuntimeError, ValueError):
            event("catalogue", "TMDB enrichment paused. Pending movies will be retried during the next check.", "warning")
            return False
    return True


def run_imports(path, url, key, stopping):
    with closing(sqlite3.connect(path, timeout=30)) as db:
        db.row_factory = sqlite3.Row
        while not stopping.is_set():
            now = int(time.time())
            try:
                due = reserve_run(db, now)
            except sqlite3.Error:
                event("catalogue", "Could not start the catalogue check. Will retry when SQLite is available.", "error")
                due = False
            if due:
                imported = False
                try:
                    entries = list(document_entries(source_export(url)))
                    if not entries:
                        raise ValueError("No linked movie titles were found")
                    inserted, ambiguous = import_entries(db, entries, now)
                    imported = True
                    event("catalogue", f"Imported {inserted} new movies. {len(ambiguous)} entries need review.",
                          "warning" if ambiguous else "info")
                    for entry in ambiguous[:25]:
                        label = f"{entry.title} ({entry.year})" if entry.year else entry.title
                        event("catalogue", f"Review catalogue match for {label}.", "warning")
                except (OSError, ValueError, BadZipFile, HTTPException, ET.ParseError, sqlite3.Error, KeyError) as failure:
                    event("catalogue", f"Google Docs import failed ({type(failure).__name__}).", "error")
                if imported and key and not stopping.is_set():
                    try:
                        if enrich_pending(db, key, stopping) and not stopping.is_set():
                            publish_completed(db, int(time.time()))
                    except sqlite3.Error:
                        event("catalogue", "Could not save TMDB updates. Pending movies will be retried during the next check.", "error")
                elif not key and db.execute("""SELECT 1 FROM catalogue_additions a JOIN movies m ON m.id = a.movie_id
                    WHERE m.tmdb_status = 'pending' LIMIT 1""").fetchone():
                    event("catalogue", "Posters and other metadata are pending because TMDB_API_KEY is unavailable.", "warning")
            stopping.wait(60)


def start_imports(path: Path, url, key, stopping):
    Thread(target=run_imports, args=(path, url, key, stopping), name="catalogue-import", daemon=True).start()


def save_publications(db):
    movies = [dict(row) for row in db.execute("""SELECT a.revision, a.added_at, m.id, m.title,
        m.release_year, m.telegram_url, m.tmdb_id, m.imdb_id, m.poster_url, m.backdrop_url,
        m.overview, m.runtime_minutes FROM catalogue_additions a JOIN movies m ON m.id = a.movie_id
        WHERE m.tmdb_status = 'matched' AND m.cast_status = 'matched' AND m.poster_url <> ''
        AND NOT EXISTS (SELECT 1 FROM catalogue_publications p WHERE p.revision = a.revision)
        ORDER BY a.revision""")]
    for movie in movies:
        movie["genres"] = [row[0] for row in db.execute("""SELECT g.name FROM genres g
            JOIN movie_genres mg ON mg.genre_id = g.id WHERE mg.movie_id = ?""", (movie["id"],))]
        movie["cast"] = [dict(row) for row in db.execute("""SELECT a.tmdb_person_id, a.name,
            ma.billing_order, ma.character FROM actors a JOIN movie_actors ma ON ma.actor_id = a.id
            WHERE ma.movie_id = ? ORDER BY ma.billing_order""", (movie["id"],))]
        db.execute("INSERT INTO catalogue_publications VALUES (?, ?)", (movie["revision"], json.dumps(movie)))
    return len(movies)


def publish_completed(db, completed_at):
    with db:
        db.execute("BEGIN IMMEDIATE")
        published = save_publications(db)
        db.execute("UPDATE catalogue_feed SET last_completed_at = ?", (completed_at,))
    if published:
        with PUBLICATION_READY:
            PUBLICATION_READY.notify_all()
    event("catalogue", f"Catalogue import and TMDB pass finished. Published {published} complete titles for Android.")
    return published


def changes(db, source, after, through=None):
    db.execute("BEGIN")
    source_id, completed_at = db.execute("SELECT source_id, last_completed_at FROM catalogue_feed").fetchone()
    if source != source_id:
        after, through = 0, None
    latest = db.execute("SELECT COALESCE(MAX(revision), 0) FROM catalogue_publications").fetchone()[0]
    if through is None:
        through = latest
    if not 0 <= after <= through <= latest:
        raise ValueError("Invalid catalogue revision range")
    movies = [json.loads(row[0]) for row in db.execute("""SELECT movie_json FROM catalogue_publications
        WHERE revision > ? AND revision <= ? ORDER BY revision LIMIT ?""", (after, through, PAGE_SIZE + 1))]
    return {"version": 1, "source": source_id, "after": after, "through": through,
            "completed_at": completed_at, "more": len(movies) > PAGE_SIZE, "movies": movies[:PAGE_SIZE]}


def wait_for_changes(connect, source, after, through, wait):
    def read():
        with closing(connect()) as db:
            return changes(db, source, after, through)

    if not wait or through is not None or not WAITERS.acquire(blocking=False):
        return read()
    try:
        deadline = time.monotonic() + wait
        with PUBLICATION_READY:
            while True:
                payload = read()
                remaining = deadline - time.monotonic()
                if payload["movies"] or payload["source"] != source or remaining <= 0:
                    return payload
                PUBLICATION_READY.wait(remaining)
    finally:
        WAITERS.release()
