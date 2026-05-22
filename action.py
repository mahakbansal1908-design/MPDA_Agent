"""Action role implementation for EAGV3 Session 6.
Pure dispatch layer that executes MCP tool calls, blocks invalid artifact handle arguments,
and automatically offloads large payloads (>4KB) to the content-addressable artifact store.
"""
from __future__ import annotations

from typing import Any

from mcp.client.session import ClientSession
from artifact import ArtifactStore
from schemas import ToolCall

ARTIFACT_THRESHOLD_BYTES = 4096


async def execute(
    session: ClientSession,
    tool_call: ToolCall,
) -> tuple[str, str | None]:
    """Dispatch a tool call to the MCP server.
    Enforces artifact handle argument guards and 4KB payload offloading.
    Returns (descriptor, artifact_id_or_None).
    """
    # 1. Guard: Reject any tool call where an argument starts with 'art:'
    for arg_key, arg_val in tool_call.arguments.items():
        if isinstance(arg_val, str) and arg_val.startswith("art:"):
            err_msg = (
                f"Error: Invalid argument '{arg_key}'. Artifact handle '{arg_val}' "
                "cannot be passed as a file path or URL argument to MCP tools."
            )
            return err_msg, None

    # 2. Await live MCP tool dispatch
    try:
        result = await session.call_tool(tool_call.name, arguments=tool_call.arguments)
    except Exception as e:
        return f"Error executing tool '{tool_call.name}': {e}", None

    # 3. Collapse result content blocks into a single text string
    text_blocks = []
    if hasattr(result, "content") and result.content:
        for block in result.content:
            if hasattr(block, "text"):
                text_blocks.append(block.text)
            elif isinstance(block, dict) and "text" in block:
                text_blocks.append(block["text"])
            else:
                text_blocks.append(str(block))
    else:
        text_blocks.append(str(result))

    result_text = "\n".join(text_blocks)
    blob = result_text.encode("utf-8", errors="replace")

    # 4. Threshold Check: Offload payloads > 4KB to ArtifactStore
    if len(blob) > ARTIFACT_THRESHOLD_BYTES:
        store = ArtifactStore()
        content_type = "text/markdown" if tool_call.name == "fetch_url" else "text/plain"
        
        art_id = store.put(
            blob,
            content_type=content_type,
            source=tool_call.name,
            descriptor=f"Result of {tool_call.name}"
        )
        
        preview = result_text[:200].replace("\n", " ")
        descriptor = f"[artifact {art_id}, {len(blob)} bytes] preview: {preview}..."
        return descriptor, art_id

    # Payload <= 4KB: Return text directly, no artifact created
    return result_text, None
