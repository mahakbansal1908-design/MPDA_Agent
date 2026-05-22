"""Decision role implementation for EAGV3 Session 6.
Selects the next action for a bounded goal by returning either a final plain-text answer
or a single MCP tool call, dynamically routed via the gateway's router pool.
"""
from __future__ import annotations

import json
from typing import Any

from llm_gatewayV3.client import LLM
from schemas import DecisionOutput, Goal, MemoryItem, ToolCall


def next_step(
    goal: Goal,
    hits: list[MemoryItem],
    attached: list[tuple[str, bytes]],
    history: list[dict[str, Any]],
    mcp_tools: list[dict[str, Any]],
) -> DecisionOutput:
    """Execute the Decision turn for a single bounded goal.
    Returns either a final substantive answer or a single MCP tool call.
    """
    # 1. Format memory hits
    formatted_hits = [
        {
            "id": hit.id,
            "descriptor": hit.descriptor,
            "kind": hit.kind,
            "content_summary": str(hit.value)[:300]
        }
        for hit in hits
    ]

    # 2. Format attached artifacts section
    attached_section = ""
    if attached:
        attached_blocks = []
        for art_id, blob in attached:
            # Decode bytes to string safely
            content_str = blob.decode("utf-8", errors="replace")
            attached_blocks.append(f"Artifact ID: {art_id}\nContent:\n{content_str}\n")
        
        attached_section = "ATTACHED ARTIFACTS:\n---\n" + "\n---\n".join(attached_blocks) + "\n---\n"

    # 3. Construct system prompt with the three substantive instructions
    system_prompt = (
        "You are Decision, the action selection AI of an advanced agentic loop.\n"
        "Your task is to evaluate the current goal and choose the next step.\n\n"
        "Your behavior is governed by four strict rules:\n"
        "1. THE CHOICE: Respond with EXACTLY ONE of two outputs. Either call a tool, or provide a final plain text answer. Do not do both. Do not narrate your thought process. CRITICAL: If the Current Goal explicitly instructs or implies using a specific tool (e.g., 'Fetch content from URL' implies `fetch_url`), you MUST call that exact tool. Do NOT substitute it with a different tool (e.g., do not use `web_search` when the goal asks to fetch a URL).\n"
        "2. NO MARKDOWN RULE: Your final answer MUST be written in strictly plain text. Do NOT use any markdown formatting (such as bolding '**', italics '*', headings '#', bullet points like '-', or backticks '`'). If you need to present a list, format it with plain-text numbers (e.g., '1. ', '2. ') or simple indentations, but never use asterisks, hashtags, or other markdown characters.\n"
        "3. ARTIFACT HANDLES RULE: Strings beginning with `art:` are internal artifact handles referencing the content-addressable store. MCP tools accept real file paths and URLs as their arguments and reject `art:` prefixes at dispatch time. When a goal requires the bytes of an artifact, those bytes appear in your prompt under the `ATTACHED ARTIFACTS:` section. Read them there. NEVER pass an `art:` handle as an argument to tools like `read_file` or `fetch_url`.\n"
        "4. ANSWER CONCISENESS & SUBSTANCE RULE: If the goal is a simple, direct question asking for a specific fact (e.g., 'What is the capital of France?'), you MUST answer concisely and directly in a single sentence or short phrase, completely free of meta-commentary, justifications, or extra details. If the goal asks for an extensive extraction, a list, a comparison, or a synthesis of large documents, your answer must be substantive and detailed, avoiding meta-answers (e.g., 'the page has been fetched, how would you like to proceed?') instead of doing the actual work."
    )

    # 4. Construct user prompt
    prompt = (
        f"Current Goal: {goal.text}\n\n"
        f"Memory Hits:\n{json.dumps(formatted_hits, indent=2)}\n\n"
        f"{attached_section}\n"
        f"Run History:\n{json.dumps(history, indent=2)}\n\n"
        "Choose the next tool call from the available tools, or provide the final substantive answer."
    )

    # 5. Execute gateway call dynamically routed via router pool (auto_route="decision")
    llm = LLM()
    res = llm.chat(
        prompt=prompt,
        system=system_prompt,
        tools=mcp_tools if mcp_tools else None,
        tool_choice="auto" if mcp_tools else None,
        provider="g",
        auto_route="decision"
    )

    # 6. Parse gateway response matching the DecisionOutput contract
    tool_calls = res.get("tool_calls")
    if tool_calls and isinstance(tool_calls, list) and len(tool_calls) > 0:
        tc = tool_calls[0]
        t_call = ToolCall(name=tc["name"], arguments=tc.get("arguments", {}))
        return DecisionOutput(answer=None, tool_call=t_call)

    # If no tool call was selected, return the text as the final answer
    answer_text = res.get("text", "")
    if not answer_text:
        answer_text = f"Goal '{goal.text}' completed successfully."

    return DecisionOutput(answer=answer_text, tool_call=None)
