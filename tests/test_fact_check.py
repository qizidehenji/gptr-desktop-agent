"""Unit tests for the citation verification (fact-check) skill."""

import asyncio
import json

import pytest

from gpt_researcher.skills import fact_check as fc

CONTEXT = (
    "Source: https://example.com/a\nTitle: A\nContent: Deep research agents run multiple "
    "iterations of search and note taking. They produce reports with inline citations.\n\n"
    "Source: https://example.com/b\nTitle: B\nContent: Citation verification checks whether "
    "the cited passage supports the claim. An LLM-as-judge can return supported, partial or unsupported.\n"
)


class FakeCfg:
    fast_llm_provider = "fake"
    fast_llm_model = "fake-model"
    llm_kwargs = {}
    fact_check_max_claims = 25
    fact_check_concurrency = 3
    fact_check_timeout = 2.0


class FakeResearcher:
    def __init__(self, context=CONTEXT, research_sources=None, visited=None):
        self.cfg = FakeCfg()
        self.context = context
        self.research_sources = research_sources or []
        self.visited_urls = visited if visited is not None else {"https://example.com/a", "https://example.com/b"}
        self.research_costs = 0.0
        self.step_costs = {}
        self._current_step = "report_writing"

    def get_costs(self):
        return self.research_costs

    def add_costs(self, cost):
        self.research_costs += cost
        self.step_costs[self._current_step] = self.step_costs.get(self._current_step, 0.0) + cost


@pytest.fixture
def fake_llm(monkeypatch):
    calls = []

    async def _completion(**kwargs):
        prompt = kwargs["messages"][-1]["content"]
        calls.append(prompt)
        cost_callback = kwargs.get("cost_callback")
        if cost_callback:
            cost_callback(0.002)
        if "ALWAYS-UNSUPPORTED" in prompt:
            payload = {"verdict": "unsupported", "confidence": 0.9, "reason": "not in source", "evidence": None}
        elif "PARTIAL-CLAIM" in prompt:
            payload = {"verdict": "partial", "confidence": 0.6, "reason": "partly there", "evidence": "quote"}
        elif "BAD-JSON" in prompt:
            return "I think it is probably fine."
        else:
            payload = {"verdict": "supported", "confidence": 0.95, "reason": "directly stated", "evidence": "Deep research agents run"}
        return json.dumps(payload)

    monkeypatch.setattr(fc, "create_chat_completion", _completion)
    return calls


# ---------------------------------------------------------------------------
# Parsing helpers
# ---------------------------------------------------------------------------


def test_normalize_url_and_strip_references():
    assert fc.normalize_url("https://example.com/a/") == "https://example.com/a"
    assert fc.normalize_url("https://example.com/a).，") == "https://example.com/a"

    report = "# T\nBody claim [1](https://example.com/a).\n\n## References\n\n- [1](https://example.com/a)\n"
    body = fc.strip_references_section(report)
    assert "## References" not in body
    assert "Body claim" in body

    zh = "# 标题\n正文（[来源](https://example.com/a)）。\n\n## 参考文献\n\n[来源](https://example.com/a)\n"
    assert "参考文献" not in fc.strip_references_section(zh)


def test_extract_claims_inline_trailing_and_limits():
    report = "\n".join(
        [
            "# 标题",
            "深度研究代理通过多轮迭代搜索提高质量（[Citation Verification](https://example.com/a)）。这是第二句。",
            "Citation verification checks whether the cited source supports the claim. [Source](https://example.com/b)",
            "Unrelated paragraph without any citation at all.",
            "Another claim pointing at an unknown url. [Source](https://unknown.example/x)",
            "Bare url claim https://example.com/a mentioned here.",
            "## References",
            "[1](https://example.com/a)",
        ]
    )
    claims, total = fc.extract_claims(report, {"https://example.com/a", "https://example.com/b"}, max_claims=25)
    texts = [c["claim"] for c in claims]
    assert total == 4  # unknown-md-link and bare-url claims count; references + uncited don't
    assert any("深度研究代理" in t for t in texts)
    assert "[1]" not in "".join(texts) and "[Citation Verification]" not in "".join(texts)  # md links stripped
    assert any("Citation verification checks" in t for t in texts)
    assert claims[1]["citations"] == ["https://example.com/b"]
    assert claims[2]["citations"] == ["https://unknown.example/x"]
    assert claims[3]["citations"] == ["https://example.com/a"]  # bare URL matched known source

    limited, total2 = fc.extract_claims(report, {"https://example.com/a", "https://example.com/b"}, max_claims=2)
    assert total2 == 4 and len(limited) == 2


def test_select_evidence_prefers_overlapping_sentence():
    source = (
        "Cats are popular pets. Deep research agents run multiple iterations of search and note taking. "
        "The weather is nice today."
    )
    assert fc.select_evidence(source, "Deep research agents run multiple iterations of search") == source
    excerpt = fc.select_evidence(
        source, "Deep research agents run multiple iterations of search", max_chars=60
    )
    assert "multiple iterations" in excerpt
    assert "Cats are popular" not in excerpt


def test_build_source_map_from_context_and_sources():
    researcher = FakeResearcher(
        research_sources=[{"url": "https://example.com/b", "raw_content": "x" * 10}, {"url": "https://example.com/c", "content": "from sources"}]
    )
    sources = fc.build_source_map(researcher)
    assert set(sources) == {"https://example.com/a", "https://example.com/b", "https://example.com/c"}
    assert "Depth" in sources.get("https://example.com/a", "") or "deep research" in sources["https://example.com/a"].lower()
    assert sources["https://example.com/c"] == "from sources"
    # longer context text wins for b
    assert len(sources["https://example.com/b"]) > 10


# ---------------------------------------------------------------------------
# CitationVerifier
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_verifier_end_to_end_verdicts_and_costs(fake_llm):
    researcher = FakeResearcher()
    verifier = fc.CitationVerifier(researcher, max_claims=10, concurrency=2, timeout_s=2.0)
    report = "\n".join(
        [
            "# Report",
            "Deep research agents run multiple iterations of search. [Source](https://example.com/a)",
            "ALWAYS-UNSUPPORTED claim about something wild. [Source](https://example.com/a)",
            "PARTIAL-CLAIM about citation verification. [Source](https://example.com/b)",
            "BAD-JSON claim about verification. [Source](https://example.com/b)",
            "Claim citing an uncollected url. [Source](https://missing.example/none)",
            "## References",
            "[1](https://example.com/a)",
        ]
    )
    result = await verifier.verify(report)
    claims = result["claims"]
    assert [c["verdict"] for c in claims] == ["supported", "unsupported", "partial", "unverifiable", "unverifiable"]

    summary = result["summary"]
    assert summary["total_claims_in_report"] == 5
    assert summary["checked_claims"] == 5
    assert summary["skipped_claims"] == 0
    assert summary["supported"] == 1
    assert summary["unsupported"] == 1
    assert summary["partial"] == 1
    assert summary["unverifiable"] == 2
    assert summary["claims_fully_supported"] == 1
    assert summary["claims_needing_review"] == [2, 3, 4, 5]
    assert summary["support_rate"] == pytest.approx((1 + 0.5) / 3, abs=1e-4)
    assert summary["avg_confidence"] == pytest.approx((0.95 + 0.9 + 0.6) / 3, abs=1e-3)
    assert summary["model"] == "fake:fake-model"

    # Missing source never reaches the LLM: 4 claims have a source, 5th doesn't.
    assert len(fake_llm) == 4
    # Cost was attributed to the fact_check step and the previous step restored.
    assert researcher.step_costs.get("fact_check") == pytest.approx(4 * 0.002)
    assert researcher._current_step == "report_writing"
    assert summary["cost_usd"] > 0


@pytest.mark.asyncio
async def test_verifier_max_claims_and_skipped(fake_llm):
    researcher = FakeResearcher()
    verifier = fc.CitationVerifier(researcher, max_claims=1, concurrency=1, timeout_s=2.0)
    report = "\n".join(
        [
            "First claim about search iterations. [Source](https://example.com/a)",
            "Second claim about citation verification. [Source](https://example.com/b)",
        ]
    )
    result = await verifier.verify(report)
    assert len(result["claims"]) == 1
    assert result["summary"]["total_claims_in_report"] == 2
    assert result["summary"]["checked_claims"] == 1
    assert result["summary"]["skipped_claims"] == 1
    assert len(fake_llm) == 1


@pytest.mark.asyncio
async def test_verifier_timeout_degrades_to_unverifiable(monkeypatch):
    async def _slow(**kwargs):
        await asyncio.sleep(5)
        return "{}"

    monkeypatch.setattr(fc, "create_chat_completion", _slow)
    researcher = FakeResearcher()
    verifier = fc.CitationVerifier(researcher, timeout_s=0.05)
    result = await verifier.verify("A claim about searches. [Source](https://example.com/a)")
    assert result["claims"][0]["verdict"] == "unverifiable"
    assert "timed out" in result["claims"][0]["citations"][0]["reason"]


@pytest.mark.asyncio
async def test_verifier_no_citations_returns_empty_summary(fake_llm):
    researcher = FakeResearcher()
    verifier = fc.CitationVerifier(researcher)
    result = await verifier.verify("# T\nJust prose with no citations at all.\n\n## References\n[x](https://example.com/a)")
    assert result["claims"] == []
    assert result["summary"]["total_claims_in_report"] == 0
    assert result["summary"]["support_rate"] == 0.0
    assert fake_llm == []
