"""Pydantic v2 schemas defining the contracts between the four agent roles:
Memory, Perception, Decision, and Action, plus supporting components.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Literal
from pydantic import BaseModel, Field, ConfigDict


# ============================================================================
# 1. CORE ENTITIES & MEMORY SCHEMAS
# ============================================================================

class MemoryItem(BaseModel):
    """A single stored memory entry (fact, preference, tool outcome, scratchpad)."""
    id: str
    kind: Literal["fact", "preference", "tool_outcome", "scratchpad"]
    keywords: list[str]
    descriptor: str = Field(description="One short human-readable line")
    value: dict[str, Any] = Field(description="Structured payload")
    artifact_id: str | None = Field(default=None, description="Handle into the artifact store")
    source: str
    run_id: str
    goal_id: str | None = None
    confidence: float
    created_at: datetime

    model_config = ConfigDict(extra="allow")


class Artifact(BaseModel):
    """A large result or attachment stored in the artifact store."""
    id: str = Field(description="e.g. 'art:<sha256-prefix>'")
    content_type: str
    size_bytes: int
    source: str
    descriptor: str


class MemoryWritePayload(BaseModel):
    """Schema used by the LLM to classify and structure a new memory write."""
    kind: Literal["fact", "preference", "tool_outcome", "scratchpad", "none"]
    keywords: list[str]
    descriptor: str
    value: dict[str, Any]
    confidence: float = 1.0


class MemoryReadResult(BaseModel):
    """Output contract for Memory.read(query, history)."""
    hits: list[MemoryItem] = Field(default_factory=list)


# ============================================================================
# 2. PERCEPTION ROLE SCHEMAS (Orchestrator)
# ============================================================================

class Goal(BaseModel):
    """A bounded goal or sub-task tracked by the Perception orchestrator."""
    id: str
    text: str = Field(description="Short imperative description")
    done: bool
    attach_artifact_ids: list[str] = Field(default_factory=list)


class Observation(BaseModel):
    """Emitted by the Perception orchestrator LLM on every iteration."""
    goals: list[Goal]

    @property
    def all_done(self) -> bool:
        """True if all goals in the observation are marked done."""
        return all(g.done for g in self.goals)

    def next_unfinished(self) -> Goal | None:
        """Return the first unfinished goal in the list, or None if all done."""
        for g in self.goals:
            if not g.done:
                return g
        return None


# ============================================================================
# 3. DECISION ROLE SCHEMAS
# ============================================================================

class ToolCall(BaseModel):
    """Specification for a single tool call to be dispatched to the MCP server."""
    name: str
    arguments: dict[str, Any]


class DecisionOutput(BaseModel):
    """Emitted by the Decision LLM for one bounded goal."""
    answer: str | None = Field(default=None, description="Exactly one of answer or tool_call is populated")
    tool_call: ToolCall | None = Field(default=None, description="Exactly one of answer or tool_call is populated")

    @property
    def is_answer(self) -> bool:
        """True if this decision is a final plain-text answer."""
        return self.answer is not None

    @property
    def is_tool_call(self) -> bool:
        """True if this decision is an MCP tool call."""
        return self.tool_call is not None


# ============================================================================
# 4. ACTION ROLE & AGENT STATE SCHEMAS
# ============================================================================

class ActionOutput(BaseModel):
    """Emitted by the Action component after dispatching an MCP tool."""
    tool_name: str
    arguments: dict[str, Any]
    descriptor: str
    artifact_id: str | None = None
    success: bool = True


class AgentState(BaseModel):
    """Tracks the overall state of the agent across iterations."""
    iteration: int = 0
    query: str
    history: list[dict[str, Any]] = Field(default_factory=list)
    memory_hits: list[MemoryItem] = Field(default_factory=list)
    observation: Observation | None = None
    current_decision: DecisionOutput | None = None
    last_action_output: ActionOutput | None = None
    final_answer: str | None = None
