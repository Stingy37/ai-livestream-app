"""Cross-run memory for the discovery agent. Standard library only.

The agent in ``scraper.agent`` starts every scene from nothing, and a broadcast
regenerates the same scenes again and again. This module lets it carry two small
lessons from one run to the next:

  * which websites keep failing (robots.txt, JavaScript-only pages, no main body),
    so the agent stops spending its page budget on them;
  * which search queries found usable pages for a scene, so the next run can
    start from them.

Both are advisory. Memory only changes *which* pages the agent tries to read and
*which* queries it tries first. It never builds, edits or filters a
``ScrapedDocument``, so the scraper's output keeps exactly the same shape.

Safety rules, each covered by tests/scraper/test_memory.py:

  * Off unless a path is given (see ``WebScraper``), and the user-supplied
    ``sources`` path never touches it.
  * Fails open: a damaged or unreadable memory file means "remember nothing".
  * A host counts as bad only after failing in at least two separate runs with
    no success in the last WINDOW, and one success clears it, so one bad day on
    a good site does not blacklist it.
  * A run where every page fetch failed (about three or more) is treated as an
    outage and recorded as nothing, so a dead network cannot poison the memory.
  * Append-only event rows aggregated when read, so several scene processes can
    write at once without overwriting each other (SQLite WAL, busy timeout).
  * Old rows expire (KEEP) and are pruned on open.
"""

from __future__ import annotations

import hashlib
import logging
import sqlite3
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit

log = logging.getLogger(__name__)

WINDOW = 7 * 24 * 3600  # seconds an observation still counts
KEEP = 30 * 24 * 3600  # seconds before an old row is deleted
BAD_MIN_RUNS = 2  # separate runs a host must fail in, with no success, to count as bad
OUTAGE_MIN_PAGES = 3  # a run that fetched this many pages and got none is read as an outage
GOOD_QUERY_LIMIT = 2  # remembered queries offered to the agent per scene
BUSY_TIMEOUT = 30  # seconds to wait for another scene process's write

SCHEMA = """
CREATE TABLE IF NOT EXISTS fetch_events (ts REAL NOT NULL, run TEXT NOT NULL, host TEXT NOT NULL, ok INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS fetch_host ON fetch_events (host, ts);
CREATE TABLE IF NOT EXISTS query_events (ts REAL NOT NULL, scene TEXT NOT NULL, query TEXT NOT NULL, usable INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS query_scene ON query_events (scene, ts);
"""


def host_of(url):
    """The site a URL belongs to: lower-case, without a leading www."""
    return urlsplit(url).netloc.lower().removeprefix("www.")


def scene_key(scene):
    """A stable id for 'the same segment' across runs: its title and topic, not the per-run scene id."""
    text = " ".join(f"{scene.title} {scene.topic_description}".lower().split())
    return hashlib.sha256(text.encode()).hexdigest()[:16]


class ScraperMemory:
    """One SQLite file shared by every scene process. Open one per process."""

    def __init__(self, path, clock=time.time):
        self.path = Path(path)
        self.clock = clock
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path, timeout=BUSY_TIMEOUT, check_same_thread=False)
        try:
            self.conn.execute("PRAGMA journal_mode=WAL")  # readers and a writer do not block each other
        except sqlite3.OperationalError:
            pass  # some network drives refuse WAL; the default mode still works
        self.conn.executescript(SCHEMA)
        self._prune()

    def close(self):
        self.conn.close()

    def _prune(self):
        cutoff = self.clock() - KEEP
        with self.conn:
            self.conn.execute("DELETE FROM fetch_events WHERE ts < ?", (cutoff,))
            self.conn.execute("DELETE FROM query_events WHERE ts < ?", (cutoff,))

    # ── writing: one call per finished discovery run ─────────────────────────

    def record_run(self, key, fetches, query_yield):
        """Store what one run learned.

        ``fetches`` is a list of (url, ok) for every page the run tried to read;
        ``query_yield`` maps each query it ran to the number of usable pages it found.
        """
        now = self.clock()
        if len(fetches) >= OUTAGE_MIN_PAGES and not any(ok for _url, ok in fetches):
            log.info("memory: every page failed this run, so it looks like an outage; recording no fetch results")
            fetches = []
        run = uuid.uuid4().hex
        with self.conn:
            self.conn.executemany(
                "INSERT INTO fetch_events VALUES (?, ?, ?, ?)",
                [(now, run, host_of(url), int(bool(ok))) for url, ok in fetches],
            )
            self.conn.executemany(
                "INSERT INTO query_events VALUES (?, ?, ?, ?)",
                [(now, key, query, int(n)) for query, n in query_yield.items()],
            )

    # ── reading: once per run, before the agent starts ───────────────────────

    def bad_hosts(self):
        """Hosts that failed in at least BAD_MIN_RUNS separate runs and never succeeded, within WINDOW."""
        rows = self.conn.execute(
            "SELECT host FROM fetch_events WHERE ts >= ? GROUP BY host "
            "HAVING SUM(ok) = 0 AND COUNT(DISTINCT run) >= ?",
            (self.clock() - WINDOW, BAD_MIN_RUNS),
        ).fetchall()
        return {host for (host,) in rows}

    def good_queries(self, key):
        """Queries that found usable pages for this scene within WINDOW, best first."""
        rows = self.conn.execute(
            "SELECT query FROM query_events WHERE scene = ? AND ts >= ? GROUP BY query "
            "HAVING SUM(usable) > 0 ORDER BY SUM(usable) DESC, MAX(ts) DESC LIMIT ?",
            (key, self.clock() - WINDOW, GOOD_QUERY_LIMIT),
        ).fetchall()
        return [query for (query,) in rows]
