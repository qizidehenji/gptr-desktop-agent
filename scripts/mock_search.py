"""Tiny offline search stub for gpt-researcher's `custom` retriever contract.

GET /search?query=... -> JSON list of {url, title, raw_content}.
Used for baseline smoke tests when no real search API key is configured.
"""
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

DOCS = [
    {
        "url": "https://mock.local/agent-overview",
        "title": "LLM Agent Overview",
        "raw_content": (
            "An LLM agent combines a large language model with tools, memory and a control loop. "
            "The agent plans sub-queries, retrieves evidence, reflects on gaps and then writes an answer. "
            "Planner and executor separation is a common architecture: the planner decomposes a task "
            "into research questions while the executor runs retrieval and content extraction for each "
            "question. Citations let users verify each claim against its source, which reduces hallucination."
        ),
    },
    {
        "url": "https://mock.local/deep-research",
        "title": "Deep Research Agents",
        "raw_content": (
            "Deep research agents extend standard retrieval augmented generation by running multiple "
            "iterations of search, reading and note taking. After each round the agent generates "
            "follow-up questions from what it has learned so far. A final report is synthesized from "
            "the collected notes with inline references. Common failure modes include unsupported "
            "citations, duplicated sources and cost blowups when the loop is not bounded." 
        ),
    },
    {
        "url": "https://mock.local/verification",
        "title": "Citation Verification",
        "raw_content": (
            "Citation verification checks whether the cited passage actually supports the sentence that "
            "references it. A practical method is an LLM-as-judge pass: for every sentence citation pair, "
            "the verifier receives the claim and the cited snippet and returns supported, partial or "
            "unsupported with a short reason. Reports can then show a confidence score and list the "
            "claims that need human review. Bounding the number of verification calls keeps cost predictable."
        ),
    },
]


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path != "/search":
            self.send_response(404)
            self.end_headers()
            return
        qs = parse_qs(parsed.query)
        query = (qs.get("query") or [""])[0]
        payload = json.dumps(DOCS).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, fmt, *args):
        pass


if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", 8765), Handler).serve_forever()
