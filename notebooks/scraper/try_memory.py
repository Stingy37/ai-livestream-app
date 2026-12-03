import logging
from contracts import Scene
from scraper import WebScraper

logging.basicConfig(level=logging.INFO, format="%(levelname)-7s %(message)s")

scene = Scene(id="t1", node_key="n1", title="Typhoon forecast Philippines",
              topic_description="current tropical cyclone track and warnings",
              system_instructions="", sources=[], language="en",
              script_model="m", tts_model="t", tts_voice="v")

for i in range(3):
    docs = WebScraper().gather(scene)
    print(f"\n=== run {i + 1}: {len(docs)} documents ===")
    for d in docs:
        print("  ", d.source_name, d.url)