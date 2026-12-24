"""Actual connect/initialize contract: descriptions never imply automatic write permission."""
from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


def test_default_connect_skill_and_actual_initialize_agree():
    home = Path.home()
    (home / ".cursor").mkdir()
    command = [sys.executable, "-m", "penpal"]
    result = subprocess.run(command + ["connect", "--auto"], text=True, capture_output=True, check=True)
    assert "所有检测到" in result.stdout
    with sqlite3.connect(home / ".penpal" / "penpal.db") as conn:
        rows = conn.execute("SELECT operations FROM access_grants WHERE client_id='cursor' AND revoked_at IS NULL").fetchall()
    assert [json.loads(row[0]) for row in rows] == [["read"]]
    cfg = json.loads((home / ".cursor" / "mcp.json").read_text())
    env = {**os.environ, **cfg["mcpServers"]["penpal"]["env"]}
    skill = (home / ".cursor" / "skills" / "penpal" / "SKILL.md").read_text()
    assert "新接入默认只读" in skill and "不能判断具体原因" in skill
    assert "不要重试或自行修改授权" in skill and "--allow-write" not in skill
    assert "不是事实或作者证明" in skill

    async def call():
        params = StdioServerParameters(command=sys.executable, args=["-m", "penpal", "mcp", "serve"], env=env)
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as client:
                init = await client.initialize()
                instructions = init.instructions
                assert "read-only by default" in instructions
                assert "permission_denied does not identify the cause" in instructions
                assert "Never change grants, tokens or host connection settings yourself" in instructions
                assert "not verified answers" in instructions and "authorship is unknown" in instructions
                assert "penpal connect --auto grants it" not in instructions
                listed = {t.name: t.description for t in (await client.list_tools()).tools}
                for name in ("commit_memory", "update_memory", "propose_source_recipe"):
                    assert "Requires explicit write access" in listed[name]
                    assert "Do not retry or elevate permissions" in listed[name]
                assert "not truth or authorship verification" in listed["search_context"]
                assert "authorship not established by capture alone" in listed["search_context"]
                args = {"items": [{"type": "fact", "scope": "global", "content": "synthetic fixture"}]}
                denied = json.loads((await client.call_tool("commit_memory", args)).content[0].text)
                assert denied["status"] == "permission_denied"
                assert denied["next_action"] == "review_access_in_penpal"
    asyncio.run(asyncio.wait_for(call(), 15))
