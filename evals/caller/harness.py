"""Isolated environment for the caller-requirement eval: fake HOME, temp DB, fixture plugins,
two grants (all buckets / Work only) and a synchronous MCP client."""
from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from evals.caller import fixtures as fx

BUCKETS = ("Work", "Personal", "Private", "Financial")


class ToolError(Exception):
    """The tool does not exist or rejected the call outright (MCP isError)."""


class Harness:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.tokens: dict[str, str] = {}
        self.memory_ids: dict[str, str] = {}

    # -- lifecycle -------------------------------------------------------------------------------

    def __enter__(self) -> "Harness":
        from penpal.sources import registry
        from penpal.sources.cleaning.config import CleaningConfig
        from penpal.store.db import init_db

        self._old_home = os.environ.get("HOME")
        home = self.root / "home"
        home.mkdir()
        os.environ["HOME"] = str(home)
        self._registry = registry
        self._old_plugins = dict(registry._PLUGINS)
        self._old_cleaning = registry.load_cleaning_config
        registry._PLUGINS.clear()
        registry._PLUGINS.update(self._plugins())
        registry.load_cleaning_config = lambda: CleaningConfig()
        init_db(self.root / "eval.db")
        self._ingest()
        self._apply_project_rules()
        self._grant()
        self._memories()
        return self

    def __exit__(self, *exc: object) -> None:
        from penpal.store.db import close

        close()
        self._registry._PLUGINS.clear()
        self._registry._PLUGINS.update(self._old_plugins)
        self._registry.load_cleaning_config = self._old_cleaning
        if self._old_home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = self._old_home

    # -- setup -----------------------------------------------------------------------------------

    def _plugins(self) -> dict[str, object]:
        from penpal.sources.plugins.ai_tools import AiToolsSource
        from penpal.sources.plugins.claude_code import ClaudeCodeSource

        return {
            "claude_code": ClaudeCodeSource(projects_root=fx.write_claude_code(self.root), self_exclude_dirs=set(), use_cursor=True),
            "ai_tools": AiToolsSource(catalog_dir=fx.write_opencode(self.root), use_cursor=True, env={"EVAL_DIR": str(self.root)}),
        }

    def _ingest(self) -> None:
        from penpal.capture import normalizer as n
        from penpal.sources import registry
        from penpal.sources.sink import flush_named_entity_backfill
        from penpal.store.repository import insert_raw_event

        list(registry.read_all(datetime(2000, 1, 1, tzinfo=timezone.utc), datetime.now(timezone.utc)))
        flush_named_entity_backfill()
        base = datetime(2026, 11, 6, 9, 0, tzinfo=timezone.utc)
        insert_raw_event(n.normalize_keyboard_chunk_event(fx.PINYIN_TEXT, app_name="Notes", ts_start=base.isoformat()))
        for i in range(fx.TITLE_SPAM_REPEATS):
            ts = base + timedelta(minutes=1, seconds=20 * i)
            insert_raw_event(n.normalize_window_event(
                "window_focus_session", "Google Chrome", fx.TITLE_SPAM, None,
                ts_start=ts.isoformat(), ts_end=(ts + timedelta(seconds=10)).isoformat()))

    def _apply_project_rules(self) -> None:
        from penpal.store.buckets import reapply_buckets
        from penpal.store.db import get_conn
        from penpal.store.models import Policy
        from penpal.store.repository import insert_policy
        from penpal.foundation.project import normalize_project

        insert_policy(Policy(scope_type="project", scope_value=normalize_project(f"/Users/demo/{fx.PRIVATE_PROJECT}"),
                             mode="bucket", config_json=json.dumps({"bucket": "Private"})))
        reapply_buckets(get_conn())

    def _grant(self) -> None:
        from penpal.mcp import auth

        self.tokens["full"] = auth.create_grant("eval-full", buckets=list(BUCKETS), operations=["read", "write"])
        self.tokens["work"] = auth.create_grant("eval-work", buckets=["Work"], operations=["read", "write"])
        self.tokens["other"] = auth.create_grant("eval-other", buckets=["Work"], operations=["read", "write"])

    def _memories(self) -> None:
        from penpal.store.memories import confirm_memories

        res = self.call("commit_memory", {"items": [
            {"type": "decision", "scope": "project", "project": fx.WORK_PROJECT, "content": fx.MEMORY_CONFIRMED, "bucket": "Work"},
            {"type": "fact", "scope": "project", "project": fx.WORK_PROJECT, "content": fx.MEMORY_INFERRED, "bucket": "Work", "confidence": 0.6,
             # the inferred guess deliberately shares its subject with the confirmed decision (R04)
             "acknowledge_conflicts": True},
        ]}, token="work")
        confirmed, inferred = (item["id"] for item in res["items"])
        confirm_memories([int(confirmed.removeprefix("mem_"))])
        self.memory_ids = {"confirmed": confirmed, "inferred": inferred}

    # -- helpers for checks ----------------------------------------------------------------------

    def call(self, tool: str, args: dict[str, Any], *, token: str = "full") -> dict[str, Any]:
        from mcp.shared.memory import create_connected_server_and_client_session

        from penpal.mcp.auth import hash_token
        from penpal.mcp.server import build_server
        from penpal.store.db import get_conn

        logging.getLogger("mcp").setLevel(logging.WARNING)
        plain = self.tokens[token]

        def client_of() -> str | None:
            row = get_conn().execute("SELECT client_id FROM access_grants WHERE token_hash = ?", (hash_token(plain),)).fetchone()
            return row["client_id"] if row else None

        server = build_server(token_provider=lambda: plain, client_provider=client_of)

        async def run() -> Any:
            async with create_connected_server_and_client_session(server._mcp_server) as client:
                return await client.call_tool(tool, args)

        res = asyncio.run(run())
        text = res.content[0].text if res.content else ""
        if res.isError:
            raise ToolError(text[:200])
        try:
            return json.loads(text)
        except json.JSONDecodeError as exc:
            raise ToolError(f"non-JSON response: {text[:120]}") from exc

    def turn_event_id(self, turn_id: str) -> str:
        """evt_ id of a fixture turn, found by the start of its text and its time (ingest may mask a
        value further on, e.g. a phone number, so the stored text need not match exactly)."""
        from penpal.store.db import get_conn

        turn = next(t for t in (*fx.TURNS, *fx.OPENCODE_TURNS) if t.id == turn_id)
        ts = datetime.fromisoformat(turn.ts).replace(tzinfo=timezone.utc)
        prefix = turn.text[:16].replace("%", "").replace("_", "")
        for row in get_conn().execute("SELECT id, ts_start FROM raw_events WHERE content_text LIKE ?", (prefix + "%",)):
            if datetime.fromisoformat(row["ts_start"]).astimezone(timezone.utc) == ts:
                return f"evt_{row['id']}"
        raise LookupError(f"fixture turn {turn_id} was not ingested")
