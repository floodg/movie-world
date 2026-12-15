"""Regression checks for imports against the existing catalogue and LAN deltas."""

from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import Mock, patch
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import catalogue_updates as catalogue
import server


BASE = Path(__file__).resolve().parents[1] / "sql-lite" / "movie-world.sqlite"


def linked_document():
    buffer = BytesIO()
    with ZipFile(buffer, "w") as archive:
        archive.writestr("word/document.xml", """<w:document
            xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"
            xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
          <w:body>
            <w:p><w:r><w:t>2 Fast 2 Furious 2003</w:t></w:r>
              <w:hyperlink r:id="old"><w:r><w:t>https://t.me/c/1/123</w:t></w:r></w:hyperlink></w:p>
            <w:p><w:hyperlink r:id="new"><w:r><w:t>Catalogue Test Title (2026)</w:t></w:r></w:hyperlink></w:p>
            <w:p><w:r><w:t>Second Test Title 2026 https://t.me/c/1/456</w:t></w:r></w:p>
          </w:body>
        </w:document>""")
        archive.writestr("word/_rels/document.xml.rels", """<Relationships>
          <Relationship Id="old" Target="https://t.me/c/1/123" />
          <Relationship Id="new" Target="https://t.me/c/1/234" />
        </Relationships>""")
    return buffer.getvalue()


class CatalogueUpdatesTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "catalogue.sqlite"
        catalogue.initialize(BASE, self.path)
        self.db = sqlite3.connect(self.path)
        self.db.row_factory = sqlite3.Row
        self.addCleanup(self.db.close)

    def connect(self):
        reader = sqlite3.connect(self.path)
        reader.row_factory = sqlite3.Row
        return reader

    def feed(self, source="", after=0, through=None):
        with closing(self.connect()) as reader:
            return catalogue.changes(reader, source, after, through)

    def test_attempt_time_survives_failure_and_restart(self):
        now = 2 * catalogue.INTERVAL
        self.assertTrue(catalogue.reserve_run(self.db, now))
        with closing(sqlite3.connect(self.path)) as restarted:
            self.assertFalse(catalogue.reserve_run(restarted, now + catalogue.INTERVAL - 1))
            self.assertTrue(catalogue.reserve_run(restarted, now + catalogue.INTERVAL))
        self.assertFalse(catalogue.reserve_run(self.db, now + catalogue.INTERVAL + 1))

    def test_only_new_titles_and_metadata_updates_enter_feed(self):
        entries = list(catalogue.document_entries(linked_document()))
        self.assertEqual([row.title for row in entries], [
            "2 Fast 2 Furious", "Catalogue Test Title", "Second Test Title",
        ])
        old = self.db.execute("SELECT * FROM movies WHERE id=1").fetchone()
        self.assertEqual(catalogue.import_entries(self.db, entries, 100), (2, []))
        self.assertEqual(catalogue.import_entries(self.db, reversed(entries), 200), (0, []))
        self.assertEqual(old, self.db.execute("SELECT * FROM movies WHERE id=1").fetchone())
        self.assertEqual(self.feed()["movies"], [])

        def tmdb(path, key, params=None):
            if path == "search/movie":
                return {"results": [{"title": "Catalogue Test Title", "id": 123, "release_date": "2026-01-01"}]} if (
                    params["query"] == "Catalogue Test Title"
                ) else {"results": []}
            return {"id": 123, "overview": "Test overview", "poster_path": "/test.jpg",
                    "runtime": 98, "genres": [{"name": "Mystery"}],
                    "credits": {"cast": [{"id": 123, "name": "Test Actor", "character": "Lead"}]}}

        with patch.object(catalogue, "api", side_effect=tmdb), patch.object(catalogue.time, "sleep"):
            self.assertTrue(catalogue.enrich_pending(self.db, "test-key"))
        self.assertEqual(self.feed()["movies"], [])
        self.assertEqual(catalogue.publish_completed(self.db, 300), 1)
        update = self.feed()
        self.assertEqual(len(update["movies"]), 1)
        enriched = update["movies"][0]
        self.assertEqual((enriched["id"], enriched["added_at"]), (catalogue.stable_movie_id(entries[1].link), 100))
        self.assertEqual(enriched["overview"], "Test overview")
        self.assertEqual(enriched["genres"], ["Mystery"])
        self.assertEqual(enriched["cast"][0]["name"], "Test Actor")
        self.assertEqual(self.feed(update["source"], enriched["revision"])["movies"], [])

    def mark_ready(self, entry):
        with self.db:
            self.db.execute("""UPDATE movies SET tmdb_status='matched', cast_status='matched',
                poster_url='https://image.tmdb.org/t/p/w500/test.jpg'
                WHERE telegram_url=?""", (entry.link,))

    def test_waiters_wake_on_commit_and_subsequent_pages_keep_the_same_boundary(self):
        entries = list(catalogue.document_entries(linked_document()))[1:]
        catalogue.import_entries(self.db, entries, 100)
        empty = self.feed()
        subscribed = Event()

        def connect():
            subscribed.set()
            return self.connect()

        with ThreadPoolExecutor(max_workers=1) as executor, patch.object(catalogue, "PAGE_SIZE", 1):
            pending = executor.submit(catalogue.wait_for_changes, connect, empty["source"], 0, None, 5)
            self.assertTrue(subscribed.wait(2))
            for entry in entries:
                self.mark_ready(entry)
            self.assertEqual(self.feed()["movies"], [])
            self.assertFalse(pending.done())
            catalogue.publish_completed(self.db, 200)
            first = pending.result(timeout=2)
            self.assertTrue(first["more"])
            self.assertEqual(first["completed_at"], 200)
            later = catalogue.Entry("A later import", 2026, "https://t.me/c/1/765")
            catalogue.import_entries(self.db, [later], 300)
            self.mark_ready(later)
            catalogue.publish_completed(self.db, 400)
            second = self.feed(first["source"], first["movies"][0]["revision"], first["through"])
            self.assertFalse(second["more"])
            self.assertEqual(second["movies"][0]["title"], entries[1].title)
            self.assertEqual(self.feed(first["source"], first["through"])["movies"][0]["title"], later.title)

    def test_website_orders_visible_imports_by_first_added_date(self):
        entries = [
            catalogue.Entry("Earlier website movie", 2025, "https://t.me/c/1/101"),
            catalogue.Entry("Latest website movie", 2024, "https://t.me/c/1/102"),
            catalogue.Entry("Hidden website movie", 2026, "https://t.me/c/1/103"),
        ]
        for index, entry in enumerate(entries, 1):
            catalogue.import_entries(self.db, [entry], index * 100)
        with self.db:
            self.db.execute("UPDATE catalogue_additions SET revision = 4 WHERE movie_id = ?",
                            (catalogue.stable_movie_id(entries[0].link),))
            self.db.execute("INSERT OR IGNORE INTO genres (name) VALUES ('Adult')")
            self.db.execute("INSERT INTO movie_genres SELECT ?, id FROM genres WHERE name = 'Adult'",
                            (catalogue.stable_movie_id(entries[2].link),))
        with patch.object(server, "DB", self.path):
            self.assertEqual([movie["title"] for movie in server.recently_added_movies()],
                             ["Latest website movie", "Earlier website movie"])
        with patch.object(server, "DB", BASE):
            self.assertEqual(server.recently_added_movies(), [])

    def test_scheduled_import_passes_new_movies_to_tmdb(self):
        stopping = Mock()
        stopping.is_set.side_effect = [False, False, False, True]

        def check_pending(db, key, stop):
            self.assertEqual(key, "test-key")
            self.assertIs(stop, stopping)
            self.assertEqual(db.execute("""SELECT COUNT(*) FROM catalogue_additions a
                JOIN movies m ON m.id = a.movie_id WHERE m.tmdb_status = 'pending'""").fetchone()[0], 2)
            return True

        with patch.object(catalogue, "source_export", return_value=linked_document()), \
                patch.object(catalogue, "enrich_pending", side_effect=check_pending) as enrich, \
                patch.object(catalogue, "event"):
            catalogue.run_imports(self.path, "https://docs.google.com/document/d/test/edit", "test-key", stopping)
        enrich.assert_called_once()
        self.assertIsNotNone(self.feed()["completed_at"])


if __name__ == "__main__":
    unittest.main()
