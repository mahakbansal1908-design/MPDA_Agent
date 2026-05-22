"""Perception role implementation for EAGV3 Session 6.
Orchestrates the agent loop by decomposing queries into goals, tracking completion flags,
and attaching artifact handles via positional identity and indexed references.
"""
from __future__ import annotations

import json
from typing import Any

from pydantic import BaseModel, Field
from llm_gatewayV3.client import LLM
from schemas import Goal, MemoryItem, Observation


# ============================================================================
# INTERNAL LLM CONTRACTS (Preventing Hallucination via Indices & Position)
# ============================================================================

class LLMGoal(BaseModel):
    """Prompt-facing goal schema omitting string IDs and artifact handles."""
    text: str = Field(description="Short imperative description of the goal.")
    done: bool = Field(description="True if this goal has been satisfied by an action in history.")
    artifact_indices: list[int] = Field(
        default_factory=list, 
        description="List of integer indices i of artifacts to attach from memory hits, or empty list."
    )


class LLMObservation(BaseModel):
    """Prompt-facing observation schema emitted by the Perception LLM."""
    goals: list[LLMGoal]


# ============================================================================
# PERCEPTION ORCHESTRATOR IMPLEMENTATION
# ============================================================================

def observe(
    query: str,
    hits: list[MemoryItem],
    history: list[dict[str, Any]],
    prior_goals: list[Goal],
    run_id: str,
) -> Observation:
    """Execute the Perception orchestrator turn.
    Decomposes queries, updates done flags, and attaches artifact handles.
    """
    # 1. Prepare memory hits with integer indices for artifact mapping
    artifact_map: dict[int, str] = {}
    formatted_hits: list[dict[str, Any]] = []
    
    curr_idx = 0
    for hit in hits:
        hit_info = {
            "descriptor": hit.descriptor,
            "kind": hit.kind,
            "content_summary": str(hit.value)[:200]
        }
        if hit.artifact_id:
            artifact_map[curr_idx] = hit.artifact_id
            hit_info["artifact_index"] = curr_idx
            curr_idx += 1
        formatted_hits.append(hit_info)

    # 2. Prepare prior goals summary
    formatted_prior_goals = [
        {"position": idx, "text": g.text, "done": g.done, "attached_artifacts": g.attach_artifact_ids}
        for idx, g in enumerate(prior_goals)
    ]

    # 3. Prepare prompt and system instructions
    system_prompt = (
        "You are Perception, the orchestrator AI of an advanced agentic loop.\n"
        "Your responsibilities are defined by four strict obligations:\n"
        "1. DECOMPOSITION: If the prior goal list is empty, decompose the user query into specific, atomic, bounded goals following these four strict rules:\n"
        "   a. SEPARATION OF ACTIONS: Any action task (e.g., fetching a URL, searching the web, or executing a tool like create_calendar_reminder) MUST be a separate, dedicated goal (e.g., 'Fetch content from https://en.wikipedia.org/wiki/Claude_Shannon'). NEVER combine an action task and an extraction/synthesis task into the same goal.\n"
        "   b. ATOMIC SYNTHESIS: All related extraction, analysis, or answering tasks that depend on that action MUST be grouped together into a single subsequent goal. Do not split related questions into multiple goals.\n"
        "   c. DURABLE MEMORY EXCLUSION: If the query contains statements of fact, preferences, or instructions to remember/store information (e.g., 'My mom's birthday is X' or 'Remember X'), do NOT create a goal for storing or remembering it. Facts and preferences are automatically stored by the memory system in the background. Only create goals for the actual actions or questions requested by the user (e.g., creating calendar reminders).\n"
        "   d. IN-CONTEXT ARITHMETIC RESOLUTION: If any task involves simple arithmetic, date offsets, or time interval calculations (e.g., 'two weeks before 15 May 2026'), perform these calculations immediately in-context and emit goals with concrete, fully resolved values (e.g., 'Create a reminder for 2026-05-01' and 'Create a reminder for 2026-05-15'). Do NOT emit vague or unresolved calculation goals.\n"
        "   You MUST preserve all specific constraints, exact questions, and explicit instructions from the user query without generalizing or assuming anything.\n"
        "2. TRACK COMPLETION: For each prior goal, examine the run history. Mark the goal `done: true` ONLY when the Run History contains a tool execution (action) or a final answer that explicitly satisfies it. CRITICAL: A goal must NEVER be marked done: true on the first iteration (when the Run History is empty). Even if the required information is already visible in the MEMORY HITS or attached artifacts, the goal is only satisfied when an action or answer has actually been recorded in the Run History.\n"
        "3. ATTACH ARTIFACTS: For the first unfinished goal in the list, decide whether it needs raw bytes from any previously fetched artifacts. If yes, populate `artifact_indices` with a list of integer indices of those artifacts from MEMORY HITS.\n"
        "4. IMMUTABLE PLANNING: Once the prior goal list is populated (not empty), you MUST preserve the list of goals exactly. You MUST NOT append new goals, insert goals, reorder goals, or drop a goal. Your only task in subsequent iterations is to update the `done` status of the existing goals based on the run history.\n\n"
        "CRITICAL: You do not emit goal IDs or artifact handle strings. You identify goals purely by position, and you attach artifacts purely by their integer indices i presented in the memory hits."
    )

    prompt = (
        f"User Query: {query}\n\n"
        f"Memory Hits:\n{json.dumps(formatted_hits, indent=2)}\n\n"
        f"Prior Goals:\n{json.dumps(formatted_prior_goals, indent=2)}\n\n"
        f"Run History:\n{json.dumps(history, indent=2)}\n\n"
        "Examine the state and emit the updated goals observation."
    )

    # 4. Execute gateway call pinned to Gemini
    llm = LLM()
    res = llm.chat(
        prompt=prompt,
        system=system_prompt,
        provider="g",
        auto_route="perception",
        response_format={"type": "json_schema", "schema": LLMObservation.model_json_schema()}
    )

    parsed = res.get("parsed")
    
    # 5. Fallback handling if LLM parsing failed
    if not parsed or "goals" not in parsed or not parsed["goals"]:
        if prior_goals:
            return Observation(goals=prior_goals)
        # Initial fallback goal if query decomposition failed
        fallback_goal = Goal(id="goal_1", text=query, done=False, attach_artifact_ids=[])
        return Observation(goals=[fallback_goal])

    # 6. Map LLM positional goals back to canonical Goal objects with stable IDs
    canonical_goals: list[Goal] = []
    llm_goals: list[LLMGoal] = [LLMGoal.model_validate(g) for g in parsed["goals"]]

    for idx, l_goal in enumerate(llm_goals):
        # Preserve stable ID from prior goals, or generate new positional ID
        goal_id = prior_goals[idx].id if idx < len(prior_goals) else f"goal_{idx+1}"

        # Map integer artifact indices back to string handles
        attach_ids = []
        for idx_val in l_goal.artifact_indices:
            if idx_val in artifact_map:
                attach_ids.append(artifact_map[idx_val])

        canonical_goals.append(Goal(
            id=goal_id,
            text=l_goal.text,
            done=l_goal.done,
            attach_artifact_ids=attach_ids
        ))

    # 7. Robust guardrail: ensure no prior goal was dropped by LLM truncation
    if len(canonical_goals) < len(prior_goals):
        for missing_idx in range(len(canonical_goals), len(prior_goals)):
            canonical_goals.append(prior_goals[missing_idx])

    return Observation(goals=canonical_goals)
