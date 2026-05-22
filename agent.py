"""Orchestrator loop for EAGV3 Session 6.
Ties together Memory, Perception, Decision, and Action roles across bounded iterations.
"""
from __future__ import annotations

import asyncio
import json
import sys
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

import action
import artifact
import decision
import memory as memory_mod
import perception
from schemas import Goal, MemoryItem, Observation

MAX_ITERATIONS = 15


def ensure_gateway() -> None:
    """Ensure the LLM gateway V3 is reachable before starting the agent run."""
    url = "http://localhost:8101/v1/capabilities"
    try:
        r = httpx.get(url, timeout=5.0)
        r.raise_for_status()
    except Exception as e:
        print(f"[Warning] LLM Gateway check failed at {url}: {e}. Ensure the gateway is running.")


def cleanup() -> None:
    """Clean up artifacts in state/artifacts and reminder files in sandbox."""
    # 1. Clean state/artifacts
    deleted_artifact_ids = []
    artifacts_dir = Path("state/artifacts")
    if artifacts_dir.exists():
        for item in artifacts_dir.iterdir():
            if item.is_file():
                name = item.name
                if name.startswith("art:"):
                    # Extract the artifact ID without extension (e.g. "art:XYZ")
                    art_id = name.rsplit(".", 1)[0]
                    if art_id not in deleted_artifact_ids:
                        deleted_artifact_ids.append(art_id)
                try:
                    item.unlink()
                except Exception:
                    pass

    # 2. Clean sandbox reminder files
    sandbox_dir = Path("sandbox")
    if sandbox_dir.exists():
        for item in sandbox_dir.iterdir():
            if item.is_file() and item.name.startswith("reminder_"):
                try:
                    item.unlink()
                except Exception:
                    pass

    # 3. Clean up memory references to these deleted artifacts
    if deleted_artifact_ids:
        memory_file = Path("state/memory.json")
        if memory_file.exists():
            try:
                content = memory_file.read_text(encoding="utf-8").strip()
                if content:
                    import json
                    data = json.loads(content)
                    cleaned_data = [
                        item for item in data
                        if item.get("artifact_id") not in deleted_artifact_ids
                    ]
                    memory_file.write_text(json.dumps(cleaned_data, indent=2), encoding="utf-8")
            except Exception as e:
                print(f"[cleanup] Error cleaning memory references: {e}")


@asynccontextmanager
async def mcp_session():
    """Manage a live MCP client session over stdio transport to mcp_server.py."""
    script_dir = Path(__file__).parent.resolve()
    venv_path = script_dir / ".venv"
    python_exe = sys.executable
    if venv_path.exists():
        for p in ["bin/python3", "bin/python", "Scripts/python.exe"]:
            candidate = venv_path / p
            if candidate.exists():
                python_exe = str(candidate.absolute())
                break

    server_script = str((script_dir / "mcp_server.py").resolve())
    server_params = StdioServerParameters(
        command=python_exe,
        args=[server_script],
        env=None
    )
    async with stdio_client(server_params) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()
            yield session


async def load_tools(session: ClientSession) -> list[dict[str, Any]]:
    """Retrieve available tools from the live MCP server."""
    res = await session.list_tools()
    tools = []
    if hasattr(res, "tools") and res.tools:
        for t in res.tools:
            tools.append({
                "name": t.name,
                "description": t.description,
                "input_schema": t.inputSchema
            })
    return tools


def mcp_tools_for_decision(mcp_tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Filter or format MCP tools for the Decision LLM prompt."""
    return mcp_tools


def final_answer_from(history: list[dict[str, Any]]) -> str:
    """Derive the final summary answer from accumulated run history."""
    answers = [entry["text"] for entry in history if entry.get("kind") == "answer"]
    if answers:
        return answers[-1]
    
    actions = [
        f"{entry.get('tool', 'action')}: {entry.get('result_descriptor', '')}"
        for entry in history if entry.get("kind") == "action"
    ]
    if actions:
        return "Agent finished after actions:\n" + "\n".join(actions[-3:])
    
    return "Agent finished with no definitive answer."


async def run(query: str) -> str:
    """Main orchestrator loop executing the agent lifecycle across iterations."""
    ensure_gateway()
    run_id = uuid.uuid4().hex[:8]
    history: list[dict[str, Any]] = []
    prior_goals: list[Goal] = []

    memory = memory_mod.MemoryStore()
    artifacts = artifact.ArtifactStore()

    # Durable memory: classify the user's query so facts/preferences survive into future runs.
    memory.remember(query, source="user_query", run_id=run_id)

    async with mcp_session() as session:
        mcp_tools = await load_tools(session)
        tools = mcp_tools_for_decision(mcp_tools)

        for it in range(1, MAX_ITERATIONS + 1):
            print(f"\n─── iter {it} ───")
            hits = memory.read(query, history)
            print(f"[memory.read]   {len(hits)} hits")
            
            obs = perception.observe(query, hits, history, prior_goals, run_id)
            prior_goals = obs.goals
            
            for idx, g in enumerate(obs.goals):
                prefix = "[perception]    " if idx == 0 else "                "
                status = "[done]" if g.done else "[open]"
                print(f"{prefix}{status} {g.text}")
                if g.attach_artifact_ids:
                    print(f"                  attach={','.join(g.attach_artifact_ids)}")

            if obs.all_done:
                print(f"\n[done] all {len(obs.goals)} goals satisfied")
                break

            goal = obs.next_unfinished()
            if not goal:
                break

            attached = []
            for art_id in goal.attach_artifact_ids:
                if artifacts.exists(art_id):
                    blob = artifacts.get_bytes(art_id)
                    attached.append((art_id, blob))
                    print(f"[attach]        {art_id} ({len(blob)} bytes)")

            out = decision.next_step(goal, hits, attached, history, tools)

            if out.is_answer:
                print(f"[decision]      ANSWER: {out.answer}")
                history.append({
                    "iter": it, 
                    "kind": "answer",
                    "goal_id": goal.id, 
                    "text": out.answer
                })
                continue
            else:
                if out.tool_call:
                    args_str = json.dumps(out.tool_call.arguments)
                    print(f"[decision]      TOOL_CALL: {out.tool_call.name}({args_str})")

            if not out.tool_call:
                break

            result_text, art_id = await action.execute(session, out.tool_call)
            print(f"[action]        → {result_text.strip()[:300]}...")
            
            memory.record_outcome(
                tool_call=out.tool_call,
                result_text=result_text,
                artifact_id=art_id,
                source="action",
                run_id=run_id,
                goal_id=goal.id,
            )
            
            history.append({
                "iter": it, 
                "kind": "action",
                "goal_id": goal.id, 
                "tool": out.tool_call.name,
                "arguments": out.tool_call.arguments,
                "result_descriptor": result_text[:300],
                "artifact_id": art_id
            })

    final_ans = final_answer_from(history)
    print(f"\nFINAL: {final_ans}\n")
    cleanup()
    return final_ans


if __name__ == "__main__":
    import sys
    import select
    if len(sys.argv) > 1:
        user_q = sys.argv[1]
    else:
        print("\n============================================================")
        print("           Memory, Perception, Decision and Agent")
        print("============================================================\n")
        print("Enter your query:")
        lines = []
        while True:
            try:
                line = input()
                if line.strip():
                    lines.append(line)
                r, w, x = select.select([sys.stdin], [], [], 0.05)
                if not r:
                    if lines:
                        break
            except (EOFError, KeyboardInterrupt):
                break
        user_q = " ".join(lines).strip()
    asyncio.run(run(user_q))


