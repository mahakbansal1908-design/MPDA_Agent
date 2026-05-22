"""Memory role implementation for EAGV3 Session 6.
Manages typed facts, preferences, tool outcomes, and scratchpads with file-backed persistence.
"""
from __future__ import annotations

import json
import re
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field
from llm_gatewayV3.client import LLM
from schemas import MemoryItem, MemoryWritePayload, ToolCall

MEMORY_FILE = Path("state/memory.json")

STOPWORDS = {
    "a", "about", "above", "after", "again", "against", "all", "am", "an", "and", "any", "are", "arent",
    "as", "at", "be", "because", "been", "before", "being", "below", "between", "both", "but", "by",
    "cant", "cannot", "could", "couldnt", "did", "didnt", "do", "does", "doesnt", "doing", "dont",
    "down", "during", "each", "few", "for", "from", "further", "had", "hadnt", "has", "hasnt", "have",
    "havent", "having", "he", "hed", "hell", "hes", "her", "here", "heres", "hers", "herself", "him",
    "himself", "his", "how", "hows", "i", "id", "ill", "im", "ive", "if", "in", "into", "is", "isnt",
    "it", "its", "itself", "lets", "me", "more", "most", "mustnt", "my", "myself", "no", "nor", "not",
    "of", "off", "on", "once", "only", "or", "other", "ought", "our", "ours", "ourselves", "out",
    "over", "own", "same", "shant", "she", "shed", "shell", "shes", "should", "shouldnt", "so", "some",
    "such", "than", "that", "thats", "the", "their", "theirs", "them", "themselves", "then", "there",
    "theres", "these", "they", "theyd", "theyll", "theyre", "theyve", "this", "those", "through",
    "to", "too", "under", "until", "up", "very", "was", "wasnt", "we", "wed", "well", "were", "weve",
    "werent", "what", "whats", "when", "whens", "where", "wheres", "which", "while", "who", "whos",
    "whom", "why", "whys", "with", "wont", "would", "wouldnt", "you", "youd", "youll", "youre",
    "youve", "your", "yours", "yourself", "yourselves"
}


def tokenize(text: str) -> set[str]:
    """Extract lowercase alphanumeric tokens excluding stopwords."""
    tokens = set(re.findall(r"[a-z0-9]+", text.lower()))
    return tokens - STOPWORDS


class RelevanceScore(BaseModel):
    item_id: str
    score: float = Field(description="Relevance score between 0.0 and 1.0")


class RelevanceScoringOutput(BaseModel):
    scores: list[RelevanceScore]


class MemoryStore:
    def __init__(self, memory_file: Path = MEMORY_FILE):
        self.memory_file = memory_file
        self.items: list[MemoryItem] = []
        self._load()

    def _load(self) -> None:
        """Load memory items from the JSON backing file."""
        if not self.memory_file.exists():
            self.items = []
            return
        try:
            content = self.memory_file.read_text(encoding="utf-8").strip()
            if not content:
                self.items = []
                return
            data = json.loads(content)
            self.items = [MemoryItem.model_validate(item) for item in data]
        except Exception as e:
            print(f"[MemoryStore] Error loading memory file: {e}. Starting fresh.")
            self.items = []

    def save(self) -> None:
        """Atomically write memory items back to the JSON file."""
        self.memory_file.parent.mkdir(parents=True, exist_ok=True)
        data = [item.model_dump(mode="json") for item in self.items]
        # Write to temp file first then replace to ensure atomicity
        temp_file = self.memory_file.with_suffix(".tmp")
        temp_file.write_text(json.dumps(data, indent=2), encoding="utf-8")
        temp_file.replace(self.memory_file)

    def clear(self) -> None:
        """Clear all memory items and delete the backing file."""
        self.items = []
        if self.memory_file.exists():
            self.memory_file.unlink()

    # ========================================================================
    # READ METHODS
    # ========================================================================

    def read(self, query: str, history: list[Any], kinds: list[str] | None = None, top_k: int = 8) -> list[MemoryItem]:
        """Keyword overlap across keywords plus tokens of descriptor. Returns ranked top-k. Pure Python."""
        candidates = self.items
        if kinds:
            candidates = [item for item in candidates if item.kind in kinds]
        
        if not candidates:
            return []

        query_tokens = tokenize(query)
        # Extract tokens from recent history to enrich query context
        for entry in history[-3:]:
            if isinstance(entry, dict) and "content" in entry:
                query_tokens.update(tokenize(str(entry["content"])))
            elif isinstance(entry, str):
                query_tokens.update(tokenize(entry))

        scored_items = []
        for item in candidates:
            item_tokens = set(item.keywords) | tokenize(item.descriptor)
            overlap = len(query_tokens & item_tokens)
            scored_items.append((overlap, item))

        # Sort by overlap score descending, then by created_at descending
        scored_items.sort(key=lambda x: (x[0], x[1].created_at), reverse=True)
        
        # Filter out zero overlap items
        results = [item for score, item in scored_items if score > 0]
        if not results:
            # Fallback: return most recent items if no keyword match
            results = [item for _, item in scored_items]

        return results[:top_k]

    def filter(self, kinds: list[str] | None = None, goal_id: str | None = None, recent: int | None = None) -> list[MemoryItem]:
        """Structured filter by kind, goal, recency. Pure Python."""
        results = self.items
        if kinds:
            results = [item for item in results if item.kind in kinds]
        if goal_id:
            results = [item for item in results if item.goal_id == goal_id]
        
        results.sort(key=lambda item: item.created_at, reverse=True)
        if recent is not None:
            results = results[:recent]
        return results

    def relevant(self, query: str, kinds: list[str] | None = None, top_k: int = 5) -> list[MemoryItem]:
        """LLM-scored relevance over a kind-filtered candidate pool.
        Used only when keyword recall is weak. Routed auto_route="memory".
        """
        candidates = self.filter(kinds=kinds)
        if not candidates:
            return []
        if len(candidates) <= top_k:
            return candidates

        # Prepare candidate payload for LLM
        candidate_list = [
            {"id": item.id, "descriptor": item.descriptor, "kind": item.kind}
            for item in candidates
        ]

        system_prompt = (
            "You are an expert relevance scoring AI. Your task is to score the relevance "
            "of candidate memory items against the user query.\n"
            "Assign a score between 0.0 (completely irrelevant) and 1.0 (highly relevant)."
        )
        prompt = (
            f"Query: {query}\n\n"
            f"Candidate Items:\n{json.dumps(candidate_list, indent=2)}\n\n"
            "Evaluate each item and return the scoring list."
        )

        llm = LLM()
        res = llm.chat(
            prompt=prompt,
            system=system_prompt,
            provider="g",
            auto_route="memory",
            response_format={"type": "json_schema", "schema": RelevanceScoringOutput.model_json_schema()}
        )

        parsed = res.get("parsed")
        if not parsed or "scores" not in parsed:
            # Fallback to keyword read if LLM fails or returns malformed output
            return self.read(query, history=[], kinds=kinds, top_k=top_k)

        score_map = {s["item_id"]: s["score"] for s in parsed["scores"]}
        
        # Sort candidates by LLM score descending
        scored_candidates = [(score_map.get(item.id, 0.0), item) for item in candidates]
        scored_candidates.sort(key=lambda x: (x[0], x[1].created_at), reverse=True)

        return [item for score, item in scored_candidates if score > 0.1][:top_k]

    # ========================================================================
    # WRITE METHODS
    # ========================================================================

    def remember(self, raw_text: str, source: str, run_id: str, goal_id: str | None = None) -> MemoryItem | None:
        """Free-form ambiguous content (user input, observed statement).
        One classification call (auto_route="memory", pinned to Gemini).
        Returns a typed item with kind, keywords, descriptor, and structured value extracted by the LLM, or None if not worth storing.
        """
        system_prompt = (
            "You are an expert AI memory classifier and structurer. Your task is to analyze raw text "
            "and determine if it contains durable knowledge worth storing in long-term memory.\n"
            "Memory items carry a kind discriminator. You MUST classify the text into exactly one of these kinds based on the following strict definitions:\n\n"
            "Kind          Carries                                Example\n"
            "fact          A durable observed truth.              \"John's office is HSR Layout, Bangalore.\"\n"
            "preference    A user-stated or inferred preference.  \"User prefers morning meetings.\"\n"
            "tool_outcome  The record of one MCP dispatch.        \"fetch_url(https://...) → artifact art:09ff...\"\n"
            "scratchpad    A run-scoped working note.             Intermediate planner state generated during the current run.\n"
            "none          No durable knowledge worth storing.    Purely imperative task instructions (e.g., \"Fetch https://... and tell me X\"), general questions, or greetings.\n\n"
            "If the text is purely an imperative task instruction, general question, or contains no durable facts/preferences, you MUST classify it as 'none'.\n"
            "Otherwise, extract a comprehensive list of individual keywords for indexing. CRITICAL: If the text contains both a durable fact/preference AND an imperative request (e.g., 'My office address is 123 Broadway, navigate me there'), you MUST classify it as fact/preference but strictly ignore the imperative request portion during extraction. Extract keywords, descriptor, and value that ONLY represent the durable knowledge itself (e.g., keywords should be about the office and address, NOT the navigation/map request).\n"
            "Ensure that you extract all key entities, names, locations, and dates (including the day, month, and specific year as separate keywords, e.g., '2026', 'May', '15') as separate keywords so that they can be successfully matched via keyword indexing.\n"
            "Also, extract a single short human-readable descriptor line and a structured JSON dictionary representing the core value/attributes.\n"
            "Also assign a confidence score between 0.0 and 1.0."
        )

        llm = LLM()
        res = llm.chat(
            prompt=f"Analyze and structure the following text into memory:\n\n{raw_text}",
            system=system_prompt,
            provider="g",
            auto_route="memory",
            response_format={"type": "json_schema", "schema": MemoryWritePayload.model_json_schema()}
        )

        parsed = res.get("parsed")
        if not parsed:
            # Fallback if LLM parsing failed
            parsed = {
                "kind": "none",
                "keywords": [],
                "descriptor": "",
                "value": {},
                "confidence": 1.0
            }

        if parsed["kind"] == "none":
            print(f"[memory.remember]  ignored {repr(raw_text)} (classified as 'none')")
            return None

        item = MemoryItem(
            id=f"mem_{uuid.uuid4().hex[:12]}",
            kind=parsed["kind"],
            keywords=parsed["keywords"],
            descriptor=parsed["descriptor"],
            value=parsed["value"],
            artifact_id=None,
            source=source,
            run_id=run_id,
            goal_id=goal_id,
            confidence=parsed.get("confidence", 1.0),
            created_at=datetime.now()
        )

        self.items.append(item)
        self.save()
        print(f"[memory.remember]  classified '{item.descriptor}' as {item.kind}")
        print(f"                   keywords: {json.dumps(item.keywords)}")
        return item

    def record_outcome(self, tool_call: ToolCall, result_text: str, artifact_id: str | None, source: str, run_id: str, goal_id: str | None = None) -> MemoryItem:
        """An MCP dispatch returned a result. Pure Python, zero LLM cost.
        Kind is tool_outcome by construction; keywords come from tool name and argument tokens.
        """
        # Extract keywords from tool name and stringified arguments
        args_str = " ".join(str(v) for v in tool_call.arguments.values())
        keywords = list(tokenize(tool_call.name) | tokenize(args_str))

        descriptor = f"Executed {tool_call.name}"
        value = {
            "tool_name": tool_call.name,
            "arguments": tool_call.arguments,
            "result_summary": result_text[:300]
        }

        item = MemoryItem(
            id=f"mem_{uuid.uuid4().hex[:12]}",
            kind="tool_outcome",
            keywords=keywords,
            descriptor=descriptor,
            value=value,
            artifact_id=artifact_id,
            source=source,
            run_id=run_id,
            goal_id=goal_id,
            confidence=1.0,
            created_at=datetime.now()
        )

        self.items.append(item)
        self.save()
        return item
