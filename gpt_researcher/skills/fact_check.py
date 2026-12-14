"""Citation verification ("fact-check") skill.

After a report is written, split it into sentences that carry citations,
match every cited URL against the source text collected during the research,
and ask the fast LLM to judge whether the source supports that sentence
(LLM-as-judge). The result is a structured per-claim verdict list plus a
summary block that the API / desktop client can display.

Design constraints:
- bounded: at most ``FACT_CHECK_MAX_CLAIMS`` claims, ``FACT_CHECK_CONCURRENCY``
  parallel judge calls, per-call ``FACT_CHECK_TIMEOUT``;
- read-only: never edits the report text; a failing judge call degrades to
  ``unverifiable`` instead of failing the research task;
- cost-tracked: judge calls go through the researcher's cost callback so
  ``get_costs()`` / ``get_step_costs()["fact_check"]`` include them.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Any, Dict, List, Optional, Tuple

import json_repair
from langchain_core.utils.json import parse_json_markdown

from ..utils.llm import create_chat_completion

logger = logging.getLogger(__name__)

_REFERENCES_HEADING = re.compile(
    r"(?:^|\n)#{1,3}\s*(?:references|references\s*:|参考文献|参考资料)\s*\n",
    re.IGNORECASE,
)
_MD_LINK = re.compile(r"\[([^\]]+)\]\((https?://[^\s)]+)\)")
_BARE_URL = re.compile(r"https?://[^\s)\]>\"'，。；]+")
# ASCII sentence punctuation only splits when followed by whitespace, so URLs
# like "https://mock.local/x" are never cut in the middle.
_SENTENCE_SPLIT = re.compile(r"(?<=[。！？])\s*|(?<=[.!?])\s+|\n+")
_SOURCE_BLOCK = re.compile(
    r"Source:\s*(\S+)\n(?:Title:[^\n]*\n)?Content:\s*(.*?)(?=\n\nSource:|\Z)",
    re.DOTALL,
)
_TOKEN = re.compile(r"[a-z0-9]+|[\u4e00-\u9fff]")
_VERDICTS = {"supported", "partial", "unsupported", "unverifiable"}
_VERDICT_RANK = {"supported": 2, "partial": 1, "unsupported": 0, "unverifiable": 0}

_SYSTEM_PROMPT = (
    "You are a strict citation verifier. You get a CLAIM taken from a research "
    "report, the URL it cites, and an excerpt from that source. Decide whether "
    "the excerpt actually supports the claim.\n"
    "Rules:\n"
    "- supported: the excerpt directly states or clearly entails the claim.\n"
    "- partial: the excerpt supports part of the claim, or is close but weaker/more general.\n"
    "- unsupported: the excerpt contradicts the claim, or does not contain the information.\n"
    "Answer with JSON only, no prose:\n"
    '{"verdict": "supported" | "partial" | "unsupported", '
    '"confidence": 0.0-1.0, "reason": "<=25 words", "evidence": "short quote from the excerpt or null"}'
)


def normalize_url(url: str) -> str:
    """Canonical form used to match citations against visited source URLs."""
    return (url or "").strip().rstrip(".,;:!?)]}>\"'，。；：！？）】").rstrip("/")


def strip_references_section(report: str) -> str:
    """Drop the trailing 'References / 参考文献' block from a report."""
    match = None
    for match in _REFERENCES_HEADING.finditer(report or ""):
        pass
    return report[: match.start()] if match else report


def _strip_links(text: str) -> str:
    """Turn [label](url) into a clean claim text (numeric labels dropped)."""
    def repl(m: re.Match) -> str:
        label = m.group(1).strip()
        return "" if label.isdigit() else label

    cleaned = _MD_LINK.sub(repl, text)
    cleaned = re.sub(r"^\s*[-*+]\s+", "", cleaned)
    cleaned = re.sub(r"[*_`#]+", "", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def _citations_in(text: str, known_urls: set[str]) -> List[str]:
    """Citation URLs in ``text``: every markdown link, plus bare URLs that match a
    collected source (markdown links to unknown URLs are kept on purpose so the
    verifier can flag them as unverifiable)."""
    urls: List[str] = []
    for match in _MD_LINK.finditer(text):
        url = match.group(2)
        if url not in urls:
            urls.append(url)
    for match in _BARE_URL.finditer(text):
        url = match.group(0)
        if normalize_url(url) in known_urls and url not in urls:
            urls.append(url)
    return urls


def extract_claims(
    report: str, known_urls: set[str], max_claims: int
) -> Tuple[List[Dict[str, Any]], int]:
    """Return (claims[:max_claims], total citation-bearing claims found).

    Handles both citation styles models emit:
    - ``claim（[1](url)）。``  -- link inside the sentence;
    - ``claim. [Source](url)`` -- link trailing the sentence (attached to the
      preceding sentence of the same line).
    """
    body = strip_references_section(report or "")
    claims: List[Dict[str, Any]] = []
    for line in body.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or line.startswith("|") or re.fullmatch(r"[-*_]{3,}", line):
            continue
        pending_claim: Optional[str] = None
        for sentence in _SENTENCE_SPLIT.split(line):
            sentence = sentence.strip()
            if not sentence:
                continue
            citations = _citations_in(sentence, known_urls)
            claim_text = _strip_links(sentence)
            if not citations:
                if len(claim_text) >= 8:
                    pending_claim = claim_text
                continue
            if len(claim_text) < 8:
                # Citation-only fragment (link sits after the sentence period):
                # bind it to the preceding sentence on this line.
                if pending_claim:
                    claims.append({"claim": pending_claim, "citations": citations})
                    pending_claim = None
                elif claims and claims[-1].get("_line") == line:
                    for url in citations:
                        if url not in claims[-1]["citations"]:
                            claims[-1]["citations"].append(url)
                continue
            claims.append({"claim": claim_text, "citations": citations, "_line": line})
            pending_claim = None
    total = len(claims)
    result = [
        {"claim": entry["claim"], "citations": entry["citations"]}
        for entry in claims[: max(0, max_claims)]
    ]
    return result, total


def select_evidence(source_text: str, claim: str, max_chars: int = 1200) -> str:
    """Pick the source sentences with the highest overlap with the claim.

    Sources shorter than ``max_chars`` are returned whole: lexical overlap is
    language-dependent and would otherwise drop the supporting sentence when
    the claim is Chinese and the source is English (or vice versa).
    """
    if not source_text:
        return ""
    if len(source_text) <= max_chars:
        return source_text
    sentences = [s.strip() for s in _SENTENCE_SPLIT.split(source_text) if s.strip()]
    claim_tokens = set(_TOKEN.findall(claim.lower()))
    if not sentences or not claim_tokens:
        return source_text[:max_chars]

    scored = []
    for idx, sentence in enumerate(sentences):
        tokens = set(_TOKEN.findall(sentence.lower()))
        overlap = len(claim_tokens & tokens)
        scored.append((overlap, idx, sentence))
    best = sorted(scored, key=lambda item: (-item[0], item[1]))[:4]
    best = [item for item in best if item[0] > 0] or scored[:4]
    chosen = sorted(best, key=lambda item: item[1])
    excerpt = " ".join(item[2] for item in chosen)
    return excerpt[:max_chars]


def build_source_map(researcher: Any) -> Dict[str, str]:
    """Collect {url: source_text} from the researcher's context/sources."""
    sources: Dict[str, str] = {}

    def put(url: str, content: Optional[str]) -> None:
        if not url or not content:
            return
        key = normalize_url(url)
        if len(content) > len(sources.get(key, "")):
            sources[key] = content

    context = getattr(researcher, "context", None)
    if isinstance(context, str):
        for match in _SOURCE_BLOCK.finditer(context):
            put(match.group(1), match.group(2).strip())

    for item in getattr(researcher, "research_sources", None) or []:
        if not isinstance(item, dict):
            continue
        url = item.get("url") or item.get("source") or ""
        content = item.get("content") or item.get("raw_content") or item.get("body")
        put(url, content)

    return sources


class CitationVerifier:
    """Verify report citations against collected sources (LLM-as-judge)."""

    def __init__(
        self,
        researcher: Any,
        *,
        max_claims: Optional[int] = None,
        concurrency: Optional[int] = None,
        timeout_s: Optional[float] = None,
    ):
        cfg = researcher.cfg
        self.researcher = researcher
        self.max_claims = int(
            max_claims if max_claims is not None else getattr(cfg, "fact_check_max_claims", 25)
        )
        self.concurrency = max(
            1,
            int(
                concurrency
                if concurrency is not None
                else getattr(cfg, "fact_check_concurrency", 3)
            ),
        )
        self.timeout_s = float(
            timeout_s if timeout_s is not None else getattr(cfg, "fact_check_timeout", 90)
        )

    async def verify(self, report: str) -> Dict[str, Any]:
        started = time.perf_counter()
        started_cost = float(self.researcher.get_costs() or 0.0)
        sources = build_source_map(self.researcher)
        visited = getattr(self.researcher, "visited_urls", None) or set()
        known_urls = set(sources.keys()) | {normalize_url(u) for u in visited}

        claims, total = extract_claims(report, known_urls, self.max_claims)
        semaphore = asyncio.Semaphore(self.concurrency)
        previous_step = getattr(self.researcher, "_current_step", None)
        previous_step_costs = getattr(self.researcher, "step_costs", {}).get("fact_check", 0.0)
        # Attribute all judge-call costs to the fact_check step.
        self.researcher._current_step = "fact_check"
        try:
            results = await asyncio.gather(
                *(self._verify_claim(index + 1, claim, semaphore, sources) for index, claim in enumerate(claims))
            )
        finally:
            self.researcher._current_step = previous_step  # type: ignore[assignment]

        flat = [cit for claim in results for cit in claim["citations"]]
        counts = {verdict: sum(1 for c in flat if c["verdict"] == verdict) for verdict in _VERDICTS}
        judged = counts["supported"] + counts["partial"] + counts["unsupported"]
        confidences = [c["confidence"] for c in flat if c["verdict"] != "unverifiable"]
        needs_review = [
            claim["id"]
            for claim in results
            if claim["verdict"] in {"partial", "unsupported", "unverifiable"}
        ]

        return {
            "summary": {
                "total_claims_in_report": total,
                "checked_claims": len(results),
                "skipped_claims": max(0, total - len(results)),
                "citation_judgements": len(flat),
                "supported": counts["supported"],
                "partial": counts["partial"],
                "unsupported": counts["unsupported"],
                "unverifiable": counts["unverifiable"],
                "claims_fully_supported": len(results) - len(needs_review),
                "claims_needing_review": needs_review,
                "support_rate": round((counts["supported"] + 0.5 * counts["partial"]) / judged, 4)
                if judged
                else 0.0,
                "avg_confidence": round(sum(confidences) / len(confidences), 3)
                if confidences
                else 0.0,
                "model": f"{self.researcher.cfg.fast_llm_provider}:{self.researcher.cfg.fast_llm_model}",
                "max_claims": self.max_claims,
                "cost_usd": round(
                    previous_step_costs + (float(self.researcher.get_costs() or 0.0) - started_cost),
                    6,
                ),
                "elapsed_ms": int((time.perf_counter() - started) * 1000),
            },
            "claims": results,
        }

    async def _verify_claim(
        self, claim_id: int, entry: Dict[str, Any], semaphore: asyncio.Semaphore, sources: Dict[str, str]
    ) -> Dict[str, Any]:
        citations = []
        for url in entry["citations"]:
            source_text = sources.get(normalize_url(url), "")
            citation = await self._judge(entry["claim"], url, source_text, semaphore)
            citations.append(citation)
        overall = min(
            (c["verdict"] for c in citations), key=lambda verdict: _VERDICT_RANK[verdict]
        ) if citations else "unverifiable"
        return {"id": claim_id, "claim": entry["claim"], "verdict": overall, "citations": citations}

    async def _judge(
        self, claim: str, url: str, source_text: str, semaphore: asyncio.Semaphore
    ) -> Dict[str, Any]:
        if not source_text:
            return {
                "url": url,
                "verdict": "unverifiable",
                "confidence": 0.0,
                "reason": "source text not available for verification",
                "evidence": None,
            }
        evidence = select_evidence(source_text, claim)
        cfg = self.researcher.cfg
        messages = [
            {"role": "system", "content": _SYSTEM_PROMPT},
            {"role": "user", "content": f"CLAIM: {claim}\nCITED URL: {url}\nSOURCE EXCERPT:\n{evidence}"},
        ]
        try:
            async with semaphore:
                response = await asyncio.wait_for(
                    create_chat_completion(
                        model=cfg.fast_llm_model,
                        messages=messages,
                        temperature=0.0,
                        max_tokens=400,
                        llm_provider=cfg.fast_llm_provider,
                        llm_kwargs=cfg.llm_kwargs,
                        cost_callback=self.researcher.add_costs,
                    ),
                    timeout=self.timeout_s,
                )
        except asyncio.TimeoutError:
            return {
                "url": url,
                "verdict": "unverifiable",
                "confidence": 0.0,
                "reason": f"verifier timed out after {self.timeout_s:.0f}s",
                "evidence": None,
            }
        except Exception as exc:  # judge failure must not fail the whole task
            logger.warning("Fact-check judge call failed for %s: %s", url, exc)
            return {
                "url": url,
                "verdict": "unverifiable",
                "confidence": 0.0,
                "reason": f"judge error: {type(exc).__name__}",
                "evidence": None,
            }
        return self._parse_verdict(url, response)

    @staticmethod
    def _parse_verdict(url: str, response: str) -> Dict[str, Any]:
        try:
            parsed = parse_json_markdown(response, parser=json_repair.loads)
        except Exception:
            parsed = None
        if not isinstance(parsed, dict):
            # json_repair can return a JSON string or partial garbage; try one
            # more pass on the raw text before giving up.
            try:
                candidate = json_repair.loads(response)
                parsed = candidate if isinstance(candidate, dict) else None
            except Exception:
                parsed = None
        if not isinstance(parsed, dict):
            return {
                "url": url,
                "verdict": "unverifiable",
                "confidence": 0.0,
                "reason": "verifier output was not valid JSON",
                "evidence": None,
            }
        verdict = str(parsed.get("verdict") or "").strip().lower()
        if verdict not in {"supported", "partial", "unsupported"}:
            return {
                "url": url,
                "verdict": "unverifiable",
                "confidence": 0.0,
                "reason": "verifier returned an unknown verdict",
                "evidence": None,
            }
        try:
            confidence = float(parsed.get("confidence", 0.0))
        except (TypeError, ValueError):
            confidence = 0.0
        confidence = max(0.0, min(1.0, confidence))
        evidence = parsed.get("evidence")
        return {
            "url": url,
            "verdict": verdict,
            "confidence": round(confidence, 3),
            "reason": str(parsed.get("reason") or "")[:400],
            "evidence": (str(evidence)[:400] if evidence not in (None, "", "null") else None),
        }
