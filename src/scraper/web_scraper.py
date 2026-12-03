"""Contains methods for scraping and extracting information from the open web.

From a scene's title and description, uses an agentic framework to find and scrape websites relevant to a scene.
Output is cleaned, unsplit text of the website's main body, used for downstream scoring, splitting, clustering, and retrieval.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

from contracts import Scene, ScrapedDocument

log = logging.getLogger(__name__)

MEMORY_ENV = "SCRAPER_MEMORY_PATH"  # optional: path of the SQLite file the discovery agent keeps its memory in

# Heavy libraries (langgraph, trafilatura, httpx, openai) are imported inside
# gather(), so importing this module stays cheap and dependency-free — the
# contract tests import it with nothing but pytest installed.


class WebScraper:
    """Public interface for turning a scene into a set of cleaned source documents.

    One instance per scene process. Concurrency *inside* a scene — fetching and
    cleaning the sites — is threads owned by this class; the caller has
    already given us our own process.

    Two source paths, chosen per scene by ``Scene.sources``:

      * ``sources`` non-empty — the user supplied those URLs; they are the input
        set and no discovery happens.
      * ``sources`` empty — the agent discovers its own sites from the scene's
        title and topic description.

    Either way the output shape is identical, so downstream stages never branch
    on which path produced a document.

    Optional memory: if ``memory_path`` (or the SCRAPER_MEMORY_PATH environment
    variable) names a file, the discovery agent remembers which sites keep failing
    and which queries worked, across runs. It is off by default, never used on the
    user-supplied ``sources`` path, and does not change what ``gather`` returns.
    """

    def __init__(self, max_threads: int = 8, memory_path: str | os.PathLike | None = None) -> None:
        self.max_threads = max(1, max_threads)
        self.memory_path = memory_path

    def gather(self, scene: Scene) -> list[ScrapedDocument]:
        """Find, fetch, and clean this scene's source documents.

        Returns documents in relevance order, cleaned and ready for scoring.
        Partial failure is expected and tolerated: a site that will not fetch or
        yields no main body is dropped from the result rather than raising, so a
        scene with several sources survives losing one. Returning an empty list
        is how this reports that nothing usable was found — the caller decides
        that is fatal for the scene.

        Where the agent already has parsing capability, the main body comes back
        directly from the agent rather than through a separate extraction pass.
        """
        from models.llm_api import KEY_NAME, LumenClient
        from scraper.fetch import Fetcher

        _load_dotenv()
        fetcher = None
        llm = None
        searcher = None
        memory = None
        sources = [url.strip() for url in scene.sources if url and url.strip()]
        try:
            fetcher = Fetcher(max_threads=self.max_threads)
            if sources:
                log.info("%s: fetching %d user-supplied source(s), no discovery", scene.title, len(sources))
                documents = fetcher.fetch_all(sources)
                for document in documents:
                    document.metadata.setdefault("discovered_via", "user")
            else:
                from scraper.agent import DiscoveryAgent
                from scraper.search import Searcher

                if os.environ.get(KEY_NAME):
                    llm = LumenClient()
                else:
                    log.warning("%s is not set; discovering sources without the LLM.", KEY_NAME)
                log.info("%s: no sources given, discovering sites", scene.title)
                searcher = Searcher()
                memory = _open_memory(self.memory_path or os.environ.get(MEMORY_ENV, ""))
                if memory is not None:
                    agent = DiscoveryAgent(searcher, fetcher, llm, memory=memory)
                else:  # memory off: build the agent exactly as before
                    agent = DiscoveryAgent(searcher, fetcher, llm)
                documents = agent.run(scene)
        except Exception:  # an empty result is how we report failure; the caller decides it is fatal
            log.exception("%s: scraping failed", scene.title)
            documents = []
        finally:
            if fetcher is not None:
                fetcher.client.close()
            if memory is not None:
                memory.close()

        log.info("%s: %d usable document(s)", scene.title, len(documents))
        if llm is not None:
            log.info("%s: LLM usage this run: %s", scene.title, llm.usage_summary())
        if searcher is not None and searcher.tavily_calls:
            log.info("%s: Tavily usage this run: %d search(es), ~%d credit(s)",
                     scene.title, searcher.tavily_calls, searcher.tavily_calls)
        return documents


def _open_memory(path):
    """The discovery agent's memory, or None if it is switched off or cannot be opened (never raises)."""
    if not path:
        return None
    try:
        from scraper.memory import ScraperMemory

        return ScraperMemory(path)
    except Exception as error:
        log.warning("memory file %s could not be opened (%s); running without memory", path, error)
        return None


def _load_dotenv() -> None:
    """Fill in LUMEN_API_KEY / SEARXNG_URL / TAVILY_API_KEY from a local .env, never overriding real environment variables."""
    try:
        from dotenv import load_dotenv
    except ImportError:
        return
    load_dotenv(Path(__file__).resolve().parents[2] / ".env")  # the repo root's .env, wherever we are run from
