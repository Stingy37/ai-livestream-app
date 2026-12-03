"""Offline tests for the discovery agent's optional memory.

The point of these tests is the guarantee, not the feature: memory must never change
the shape of what the scraper returns, must do nothing while it is empty, and must
fail open when it breaks.
"""

import subprocess
import sys
from pathlib import Path

import pytest

import scraper.agent
import scraper.fetch
from contracts import Scene, ScrapedDocument
from scraper import WebScraper
from scraper.agent import DiscoveryAgent
from scraper.memory import KEEP, WINDOW, ScraperMemory, host_of, scene_key
from scraper.search import SearchResult

SCENE = Scene(id="s1", node_key="n1", title="Typhoon Marisol", topic_description="landfall and evacuations",
              system_instructions="", sources=[], language="en", script_model="m", tts_model="t", tts_voice="v")
KEY = scene_key(SCENE)


class HostSearcher:
    """Every query returns ``n`` pages for each (host, n) given, with URLs unique to the query."""

    def __init__(self, hosts=(("news.example", 3),)):
        self.hosts = hosts
        self.queries = []

    def search(self, query):
        self.queries.append(query)
        slug = query.replace(" ", "-")
        return [SearchResult(f"https://{h}/{slug}/{i}", f"{h} {i}", "snippet", "fake") for h, n in self.hosts for i in range(n)]


class FakeFetcher:
    def __init__(self, broken_hosts=()):
        self.requested = []
        self.broken_hosts = set(broken_hosts)

    def fetch_all(self, urls):
        self.requested.extend(urls)
        return [ScrapedDocument(url=u, title=u, main_text="body " * 500, source_name="Fake News")
                for u in urls if host_of(u) not in self.broken_hosts]


class FakeLLM:
    def __init__(self, replies):
        self.replies = list(replies)
        self.prompts = []

    def ask_json(self, system_prompt, user_text, max_tokens=None):
        self.prompts.append(user_text)
        return self.replies.pop(0)


def llm_replies():
    return [{"enough": False, "queries": ["marisol landfall"]}, {"picks": [3, 1]}, {"enough": True, "queries": []}]


def snapshot(docs):
    """Everything about the output that a downstream stage could see."""
    return [(type(d).__name__, d.url, d.title, d.main_text, d.source_name, d.published_at, d.author, dict(d.metadata)) for d in docs]


@pytest.fixture
def memory(tmp_path):
    mem = ScraperMemory(tmp_path / "memory.db")
    yield mem
    mem.close()


class BrokenMemory:
    def good_queries(self, key):
        raise RuntimeError("disk gone")

    bad_hosts = good_queries
    record_run = good_queries


# ── the guarantee: nothing changes while memory is empty or broken ───────────


def test_empty_memory_changes_nothing_without_llm(memory):
    searcher_a, fetcher_a = HostSearcher(), FakeFetcher()
    searcher_b, fetcher_b = HostSearcher(), FakeFetcher()
    plain = DiscoveryAgent(searcher_a, fetcher_a, llm=None).run(SCENE)
    remembering = DiscoveryAgent(searcher_b, fetcher_b, llm=None, memory=memory).run(SCENE)
    assert snapshot(plain) == snapshot(remembering)
    assert searcher_a.queries == searcher_b.queries
    assert fetcher_a.requested == fetcher_b.requested


def test_empty_memory_changes_nothing_with_llm(memory):
    llm_a, llm_b = FakeLLM(llm_replies()), FakeLLM(llm_replies())
    plain = DiscoveryAgent(HostSearcher(), FakeFetcher(), llm_a).run(SCENE)
    remembering = DiscoveryAgent(HostSearcher(), FakeFetcher(), llm_b, memory=memory).run(SCENE)
    assert snapshot(plain) == snapshot(remembering)
    assert llm_a.prompts == llm_b.prompts  # the model sees byte-identical prompts


def test_a_second_clean_run_behaves_like_the_first(memory):
    first = DiscoveryAgent(HostSearcher(), FakeFetcher(), llm=None, memory=memory).run(SCENE)
    searcher, fetcher = HostSearcher(), FakeFetcher()
    second = DiscoveryAgent(searcher, fetcher, llm=None, memory=memory).run(SCENE)
    assert snapshot(first) == snapshot(second)  # nothing failed, so nothing was learned that changes behaviour


def test_broken_memory_is_ignored(caplog):
    plain_searcher, plain_fetcher = HostSearcher(), FakeFetcher()
    broken_searcher, broken_fetcher = HostSearcher(), FakeFetcher()
    plain = DiscoveryAgent(plain_searcher, plain_fetcher, llm=None).run(SCENE)
    broken = DiscoveryAgent(broken_searcher, broken_fetcher, llm=None, memory=BrokenMemory()).run(SCENE)
    assert snapshot(plain) == snapshot(broken)
    assert plain_searcher.queries == broken_searcher.queries
    assert "memory unavailable" in caplog.text and "could not save" in caplog.text


def test_output_shape_is_the_same_even_after_learning(memory):
    memory.record_run(KEY, [("https://bad.example/a", False)], {"typhoon marisol": 2})
    memory.record_run(KEY, [("https://bad.example/b", False), ("https://news.example/x", True)], {"typhoon marisol": 2})
    docs = DiscoveryAgent(HostSearcher((("news.example", 3), ("bad.example", 3))), FakeFetcher(), llm=None, memory=memory).run(SCENE)
    assert docs and all(type(d) is ScrapedDocument for d in docs)
    assert all(d.metadata == {"discovered_via": "search"} for d in docs)  # memory adds no keys of its own


# ── what memory is allowed to change, and its limits ─────────────────────────


def test_a_site_needs_two_failing_runs_to_count_as_bad(memory):
    memory.record_run(KEY, [("https://flaky.example/a", False), ("https://ok.example/a", True)], {})
    assert memory.bad_hosts() == set()
    memory.record_run(KEY, [("https://flaky.example/b", False), ("https://ok.example/b", True)], {})
    assert memory.bad_hosts() == {"flaky.example"}


def test_one_success_clears_a_bad_site(memory):
    for _ in range(2):
        memory.record_run(KEY, [("https://flaky.example/a", False), ("https://ok.example/a", True)], {})
    assert memory.bad_hosts() == {"flaky.example"}
    memory.record_run(KEY, [("https://flaky.example/c", True)], {})
    assert memory.bad_hosts() == set()


def test_www_prefix_and_case_do_not_split_a_site():
    assert host_of("https://WWW.Example.com/x") == host_of("https://example.com/y") == "example.com"


def test_old_observations_expire(tmp_path):
    now = [1_000_000.0]
    mem = ScraperMemory(tmp_path / "m.db", clock=lambda: now[0])
    for _ in range(2):
        mem.record_run(KEY, [("https://flaky.example/a", False), ("https://ok.example/a", True)], {"q": 1})
    assert mem.bad_hosts() == {"flaky.example"} and mem.good_queries(KEY) == ["q"]
    now[0] += WINDOW + 1
    assert mem.bad_hosts() == set() and mem.good_queries(KEY) == []  # forgiven after the window
    now[0] += KEEP
    ScraperMemory(tmp_path / "m.db", clock=lambda: now[0]).close()  # opening prunes
    assert mem.conn.execute("SELECT COUNT(*) FROM fetch_events").fetchone()[0] == 0
    mem.close()


def test_a_run_where_every_page_failed_is_read_as_an_outage(memory):
    outage = [("https://a.example/1", False), ("https://b.example/1", False), ("https://c.example/1", False)]
    for _ in range(3):
        memory.record_run(KEY, outage, {})
    assert memory.bad_hosts() == set()  # a dead network must not blacklist anyone


def test_known_bad_sites_are_skipped(memory):
    for _ in range(2):
        memory.record_run(KEY, [("https://bad.example/a", False), ("https://news.example/a", True)], {})
    fetcher = FakeFetcher()
    DiscoveryAgent(HostSearcher((("news.example", 3), ("bad.example", 3))), fetcher, llm=None, memory=memory).run(SCENE)
    assert fetcher.requested and all(host_of(u) == "news.example" for u in fetcher.requested)


def test_results_never_run_dry_because_of_memory(memory):
    for _ in range(2):
        memory.record_run(KEY, [("https://bad.example/a", False), ("https://news.example/a", True)], {})
    fetcher = FakeFetcher()
    # only one good result would be left, so the known-bad site is tried anyway rather than starving the scene
    DiscoveryAgent(HostSearcher((("news.example", 1), ("bad.example", 4))), fetcher, llm=None, memory=memory).run(SCENE)
    assert any(host_of(u) == "bad.example" for u in fetcher.requested)


def test_remembered_queries_come_first_without_llm(memory):
    memory.record_run(KEY, [], {"marisol evacuation orders": 3})
    searcher = HostSearcher()
    DiscoveryAgent(searcher, FakeFetcher(), llm=None, memory=memory).run(SCENE)
    assert searcher.queries[0] == "marisol evacuation orders"
    assert "Typhoon Marisol" in searcher.queries  # the usual fallback queries are still tried


def test_remembered_queries_reach_the_planner_once_and_only_when_they_exist(memory):
    llm = FakeLLM(llm_replies())
    DiscoveryAgent(HostSearcher(), FakeFetcher(), llm, memory=memory).run(SCENE)
    assert "earlier runs" not in llm.prompts[0]  # empty memory: prompt untouched

    memory.record_run(KEY, [], {"marisol evacuation orders": 3})
    llm = FakeLLM(llm_replies())
    DiscoveryAgent(HostSearcher(), FakeFetcher(), llm, memory=memory).run(SCENE)
    assert "marisol evacuation orders" in llm.prompts[0]
    assert "earlier runs" not in llm.prompts[2]  # only the first planning round gets the hint


def test_other_scenes_do_not_borrow_each_others_queries(memory):
    memory.record_run("someone-elses-scene", [], {"unrelated query": 5})
    assert memory.good_queries(KEY) == []


def test_runs_teach_the_memory(memory):
    hosts = (("news.example", 3), ("bad.example", 3))
    for _ in range(2):
        DiscoveryAgent(HostSearcher(hosts), FakeFetcher(broken_hosts={"bad.example"}), llm=None, memory=memory).run(SCENE)
    assert memory.bad_hosts() == {"bad.example"}
    assert memory.good_queries(KEY) == ["Typhoon Marisol"]  # the query that found pages, not the one that found none
    fetcher = FakeFetcher(broken_hosts={"bad.example"})
    DiscoveryAgent(HostSearcher(hosts), fetcher, llm=None, memory=memory).run(SCENE)
    assert all(host_of(u) == "news.example" for u in fetcher.requested)


def test_several_processes_can_write_at_once(tmp_path):
    db = tmp_path / "shared.db"
    src = Path(__file__).resolve().parents[2] / "src"
    code = (
        "import sys; sys.path.insert(0, sys.argv[1])\n"
        "from scraper.memory import ScraperMemory\n"
        "m = ScraperMemory(sys.argv[2])\n"
        "for i in range(30):\n"
        "    m.record_run('k', [('https://h%d.example/p' % (i % 3), True)], {'q%s-%d' % (sys.argv[3], i): 1})\n"
        "m.close()\n"
    )
    procs = [subprocess.Popen([sys.executable, "-c", code, str(src), str(db), str(n)]) for n in range(4)]
    assert [p.wait(timeout=120) for p in procs] == [0, 0, 0, 0]
    mem = ScraperMemory(db)
    assert mem.conn.execute("SELECT COUNT(*) FROM query_events").fetchone()[0] == 120  # no write was lost
    assert mem.conn.execute("SELECT COUNT(*) FROM fetch_events").fetchone()[0] == 120
    mem.close()


# ── WebScraper wiring: off by default, never on the user-sources path ────────


class WiringFetcher:
    def __init__(self, max_threads=8):
        self.client = type("Client", (), {"close": lambda self: None})()

    def fetch_all(self, urls):
        return [ScrapedDocument(url=u, title=u, main_text="text", source_name="X") for u in urls]


def scene_with(sources):
    return Scene(id="s1", node_key="n1", title="Typhoon Marisol", topic_description="landfall",
                 system_instructions="", sources=sources, language="en", script_model="m", tts_model="t", tts_voice="v")


@pytest.fixture
def wiring(monkeypatch):
    monkeypatch.setattr(scraper.fetch, "Fetcher", WiringFetcher)
    monkeypatch.setattr("dotenv.load_dotenv", lambda *a, **k: False)
    monkeypatch.delenv("LUMEN_API_KEY", raising=False)
    monkeypatch.delenv("SCRAPER_MEMORY_PATH", raising=False)
    built = {}

    class RecordingAgent:
        def __init__(self, searcher, fetcher, llm, **kwargs):
            built["kwargs"] = kwargs

        def run(self, scene):
            return [ScrapedDocument(url="https://found.example", title="t", main_text="x", source_name="F")]

    monkeypatch.setattr(scraper.agent, "DiscoveryAgent", RecordingAgent)
    return built


def test_memory_is_off_by_default(wiring):
    docs = WebScraper().gather(scene_with([]))
    assert [d.url for d in docs] == ["https://found.example"]
    assert wiring["kwargs"] == {}  # the agent is built exactly as it was before memory existed


def test_memory_turns_on_with_a_path_or_the_environment(wiring, tmp_path, monkeypatch):
    WebScraper(memory_path=tmp_path / "a.db").gather(scene_with([]))
    assert isinstance(wiring["kwargs"]["memory"], ScraperMemory) and (tmp_path / "a.db").exists()
    monkeypatch.setenv("SCRAPER_MEMORY_PATH", str(tmp_path / "b.db"))
    WebScraper().gather(scene_with([]))
    assert (tmp_path / "b.db").exists()


def test_user_supplied_sources_never_touch_memory(wiring, tmp_path):
    docs = WebScraper(memory_path=tmp_path / "never.db").gather(scene_with(["https://a.example/1"]))
    assert [d.url for d in docs] == ["https://a.example/1"]
    assert docs[0].metadata == {"discovered_via": "user"}
    assert not (tmp_path / "never.db").exists()


def test_an_unusable_memory_path_just_means_no_memory(wiring, tmp_path):
    docs = WebScraper(memory_path=tmp_path).gather(scene_with([]))  # a folder, not a file
    assert [d.url for d in docs] == ["https://found.example"]
    assert wiring["kwargs"] == {}
