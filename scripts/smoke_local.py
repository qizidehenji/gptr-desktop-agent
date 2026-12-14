"""Offline-ish smoke test: local ollama LLM + local stub retriever.

Run from repo root:
    .venv/bin/python scripts/smoke_local.py (start scripts/mock_search.py first, port 8765)
Env contract:
    RETRIEVER_ENDPOINT must point at mock_search.py (http://127.0.0.1:8765/search)
"""
import asyncio
import os
import sys
import time

os.environ.setdefault("RETRIEVER", "custom")
os.environ.setdefault("RETRIEVER_ENDPOINT", "http://127.0.0.1:8765/search")
os.environ.setdefault("FAST_LLM", "ollama:qwen2.5:3b")
os.environ.setdefault("SMART_LLM", "ollama:qwen2.5:3b")
os.environ.setdefault("STRATEGIC_LLM", "ollama:qwen2.5:3b")
os.environ.setdefault("CONTEXT_FILTER", "keyword")
os.environ.setdefault("CURATE_SOURCES", "false")
os.environ.setdefault("TOTAL_WORDS", "350")
os.environ.setdefault("MAX_SEARCH_RESULTS_PER_QUERY", "3")
os.environ.setdefault("LANGUAGE", "chinese")
os.environ.setdefault("VERBOSE", "true")
os.environ.setdefault("REPORT_FORMAT", "APA")
os.environ.setdefault("TEMPERATURE", "0.2")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from gpt_researcher import GPTResearcher  # noqa: E402


async def main():
    t0 = time.time()
    researcher = GPTResearcher(
        query="What makes a deep research agent reliable?",
        report_type="research_report",
    )
    await researcher.conduct_research()
    report = await researcher.write_report()
    print("=" * 30, "REPORT", "=" * 30)
    print(report[:3000])
    print("=" * 70)
    print(f"elapsed={time.time() - t0:.1f}s report_chars={len(report)} sources={len(researcher.get_source_urls())} costs={researcher.get_costs()}")


if __name__ == "__main__":
    asyncio.run(main())
