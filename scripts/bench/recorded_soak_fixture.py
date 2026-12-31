"""Prospective 4h hosted synthetic B/C soak; never a live-data or release gate.

Native full run has no configurable clock/corpus/schedule. Linux rehearsal is
a distinct short scenario coverage run and can never certify the native gate.
"""
from __future__ import annotations

import argparse
import asyncio
from contextlib import AsyncExitStack, nullcontext
from datetime import datetime, timezone
import ctypes
import hashlib
import json
import math
import os
from pathlib import Path
import platform
import pwd
import select
import signal
import socket
import sqlite3
import statistics
import subprocess
import sys
import time

from recorded_native_fixture import isolated_workspace
from recorded_scale_fixture import (
    MIB, T, SCHEMA, seed, paths, setup_env, source_message, signature,
    registered_identity, verify_registered_exit, workspace_bytes, group_pids,
    write, usage,
)

MINUTES = 240
WINDOW = 60
DURATION = MINUTES * WINDOW
REQUEST_TIMEOUT = 5
MEMORY_CAP = 1536 * MIB
HARD_PHYSICAL = 2048 * MIB
RSS_CAP = 1024 * MIB
DISK_CAP = 2048 * MIB
IO_CAP = 4096 * MIB
EVIDENCE_CAP = 24 * MIB  # raw < compressed 32 MiB, including bounded logs
REHEARSAL_MINUTES = (0, 64, 66, 120, 150, 175, 179, 180, 210, 235)
REHEARSAL_WINDOW = 15
CLIENT = "soak-reader"
SEED = 128000
PARTITIONS = 1024


def schedule(minute):
    if 0 <= minute < 60 or 120 <= minute < 180 or 210 <= minute < 235:
        unrelated = 16
    elif 60 <= minute < 120 and minute % 4 == 0:
        unrelated = 64
    else:
        unrelated = 0
    active = minute < 180 or 210 <= minute < 235
    pair = active and minute % 5 == 0
    rounds = 3 if active else int(minute % 5 == 0)
    return unrelated, pair, rounds, active


def planned(minutes):
    totals = dict(unrelated=0, pairs=0, common=0, preview=0, active=0)
    for minute in minutes:
        unrelated, pair, rounds, active = schedule(minute)
        totals["unrelated"] += unrelated
        totals["pairs"] += pair
        totals["common"] += rounds * 4
        totals["preview"] += rounds
        totals["active"] += active
    return totals


assert planned(range(MINUTES)) == dict(unrelated=3280, pairs=41, common=2488, preview=622, active=205)


def stamp(records, minute, offset=0):
    return T + records + (minute + 1) * 60_000 + offset


def iso(ms):
    return datetime.fromtimestamp(ms / 1000, timezone.utc).isoformat()


def append(source, records, minute, unrelated, pair, partitions):
    with sqlite3.connect(source) as db:
        if pair:
            req = f"req-{minute:03}"
            source_message(db, "chosen", req, stamp(records, minute), "user",
                           f"soaknew soakneedle{minute:03} planned request")
            source_message(db, "chosen", f"reply-{minute:03}", stamp(records, minute, 1), "assistant",
                           f"soaknew response seal{minute:03}", req)
        for i in range(unrelated):
            source_message(db, f"other-{i % partitions:05}", f"delta-{minute:03}-{i:02}",
                           stamp(records, minute, i + 2), "user",
                           f"soaknew distinct unrelated {minute:03} item{i:02}")


def handle(conn, ref):
    result = conn.execute(
        "SELECT e.id,v.id,e.ts_start FROM raw_events e JOIN evidence v ON v.event_id=e.id WHERE e.external_id=?",
        (ref,),
    ).fetchall()
    assert len(result) == 1, ("oracle cardinality", ref, len(result))
    eid, vid, ts = result[0]
    return f"evt_{eid}", f"evd_{vid}", ts


def canonical(conn):
    # The short fixture's digest includes all canonical rows/evidence/seed FTS.
    # Add complete new FTS external identities without copying full bodies.
    data = signature(conn)
    rows = conn.execute(
        "SELECT r.external_id FROM raw_events_fts f JOIN raw_events r ON r.id=f.rowid "
        "WHERE raw_events_fts MATCH 'soaknew' ORDER BY r.external_id"
    )
    h = hashlib.sha256()
    n = 0
    for row in rows:
        h.update(str(row[0]).encode() + b"\n")
        n += 1
    # Per-arm workspace path is deliberately different. Keep exact row IDs,
    # hashes/content and logical locators while normalizing only the known
    # private fixture HOME string in evidence.locator for cross-run comparison.
    logical = hashlib.sha256()
    for query in (
        "SELECT id,external_id,source_id,source,bucket,speaker,ts_start,content_hash,content_text FROM raw_events ORDER BY id",
        "SELECT id,event_id,replace(locator,?, '$FIXTURE_HOME'),offset_or_line,content_hash FROM evidence ORDER BY id",
    ):
        for row in conn.execute(query, (os.environ["HOME"],) if "replace(" in query else ()):
            logical.update(json.dumps(tuple(row),ensure_ascii=True,separators=(",",":")).encode()+b"\n")
    return {**data, "soak_fts": n, "soak_fts_sha": h.hexdigest(), "logical_sha":logical.hexdigest()}


def leaves(value):
    if isinstance(value, dict):
        for key, child in value.items():
            yield key
            yield from leaves(child)
    elif isinstance(value, list):
        for child in value:
            yield from leaves(child)
    elif isinstance(value, str):
        yield value


def safe_root(work):
    real = Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()
    root = work.parent
    assert (work == work.resolve() and root == root.resolve()
            and work.name == "work" and root.name.startswith("penpal-native-")
            and not root.is_relative_to(real) and root.stat().st_uid == os.getuid()
            and not root.stat().st_mode & 0o077 and work.stat().st_uid == os.getuid())


class Channel:
    def __init__(self, fd):
        self.sock = socket.socket(fileno=fd)
        self.sock.settimeout(15)
        self.reader = self.sock.makefile("rb")
    def request(self, event, **fields):
        self.sock.sendall(json.dumps({"event": event, **fields}).encode() + b"\n")
        raw = self.reader.readline(8192)
        assert raw and len(raw) < 8192, "monitor ack missing"
        answer = json.loads(raw)
        assert answer.get("ok"), ("monitor refused", answer.get("reason"))
        return answer
    def close(self):
        self.reader.close()
        self.sock.close()


def serve(args):
    safe_root(args.work)
    setup_env(args.work)
    from penpal.store.db import init_db
    _, _, db = paths(args.work)
    from penpal.mcp.transport import serve_stdio
    from penpal.mcp.server import build_server
    if args.arm == "C":
        from penpal.store.recorded_stage import ManagedLineage, prepared_scope
        lineage = ManagedLineage(args.work / "epoch")
        with prepared_scope(db, lineage):
            init_db(db)
            serve_stdio(build_server(experimental_event_preview=True, recorded_lineage=lineage))
    else:
        init_db(db)
        serve_stdio(build_server())


class Wire:
    """Actual SDK stdio session, retained across windows; no in-memory transport."""
    def __init__(self, work, arm, channel, conn, denied, log):
        self.work, self.arm, self.channel, self.conn, self.denied, self.log = work, arm, channel, conn, denied, log
        self.generation = -1
        self.common = self.preview = self.controls = self.positive = self.unknown = 0
        self.preview_latencies = []

    async def open(self, token):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
        from penpal.foundation.mcp_census import sample_registered_mcp
        self.generation += 1
        self.stack = AsyncExitStack()
        await self.stack.__aenter__()
        try:
            params = StdioServerParameters(
                command=sys.executable,
                args=[str(Path(__file__).resolve()), "--serve", "--arm", self.arm, "--work", str(self.work)],
                env={**os.environ, "PENPAL_TOKEN": token, "PENPAL_CLIENT": CLIENT},
            )
            # SDK launches a separately registered leaf. The supervisor validates
            # actual parent+birth+boot and the private census, not a process name.
            read, write_stream = await self.stack.enter_async_context(stdio_client(params))
            self.client = await self.stack.enter_async_context(ClientSession(read, write_stream))
            await asyncio.wait_for(self.client.initialize(), REQUEST_TIMEOUT)
            c = sample_registered_mcp(self.work / "home/.penpal")
            assert c["inventory_complete"] and c["registered_identity_count"] == 1
            row = c["observations"][0]
            assert row["state"] in ("footprint", "rss") and row["generation"] == 0
            self.channel.request("registered", row={k: row[k] for k in ("pid", "identity", "generation")},
                                 generation=self.generation)
            tools = sorted(t.name for t in (await asyncio.wait_for(self.client.list_tools(), REQUEST_TIMEOUT)).tools)
            expected = {"search_context", "get_evidence", "get_timeline"}
            assert expected <= set(tools)
            assert ("get_event_evidence_preview" in tools) == (self.arm == "C")
            if self.generation:
                assert tools == self.tools
            self.tools = tools
        except BaseException:
            await self.stack.aclose()
            raise

    async def close(self):
        self.channel.request("before_close", generation=self.generation)
        await self.stack.aclose()
        self.channel.request("after_close", generation=self.generation)

    async def call(self, name, args, minute, kind, expected=None, validator=None):
        started = time.monotonic()
        outcome = False
        status = "exception"
        size = 0
        cited = []
        proof_state = None
        relation_ids = []
        try:
            result = await asyncio.wait_for(self.client.call_tool(name, args), REQUEST_TIMEOUT)
            body = result.structuredContent
            assert body and json.loads(result.content[0].text) == body
            status = body.get("status")
            # Penpal's SDK marks domain permission_denied as isError=True.
            # Only the explicit revoke control may consume that expected denial.
            assert bool(result.isError) == (status == "permission_denied") and (
                status != "permission_denied" or kind == "control")
            assert not self.denied.intersection(leaves(body))
            assert not any("hiddenfixture invented private material" in x for x in leaves(body))
            size = len(result.content[0].text.encode("utf-8"))
            cited = sorted({x for x in leaves(body) if x.startswith(("evd_","evt_")) and x[4:].isdigit()})
            proof_state = body.get("proof_state")
            relation_ids = [r["evidence_id"] for r in body.get("context_candidates",[])]
            if validator:
                validator(body)
            outcome = True
            return body
        except TimeoutError:
            status = "timeout"
            raise
        finally:
            elapsed = time.monotonic() - started
            if kind == "common":
                self.common += 1
            elif kind == "preview":
                self.preview += 1
                self.preview_latencies.append(elapsed)
            else:
                self.controls += 1
            self.log.write(json.dumps(dict(minute=minute, generation=self.generation, kind=kind, tool=name,
                                           monotonic=started, seconds=elapsed, status=status, bytes=size,
                                           expected=expected, cited=cited, proof_state=proof_state,
                                           relation_ids=relation_ids, ok=outcome)) + "\n")
            self.log.flush()

    @staticmethod
    def check_evidence(body, evd, context=False):
        assert body["status"] in ("ok", "not_resolvable", "source_unavailable")
        assert body["evidence"]["id"] == evd
        if context:
            assert isinstance(body["evidence"]["context"], list)

    async def round(self, minute, pair_minute, records, known):
        base = pair_minute is None
        ref = "chosen:seed-00000000-part" if base else f"chosen:req-{pair_minute:03}-part"
        expected_evt, expected_evd, _ = handle(self.conn, ref)
        mark = "00000000" if base else f"soakneedle{pair_minute:03}"
        when = T if base else stamp(records, pair_minute)
        start, end = iso(when), iso(when + 1)
        def search_check(body):
            assert body["status"] == "ok"
            assert [r["evidence_id"] for r in body["results"] if mark in r.get("snippet", "")] == [expected_evd]
        found = await self.call("search_context",
                                {"keywords": [mark], "sources": ["ai_tools"], "limit": 10,
                                 "time_range": {"start": start, "end": end}},
                                minute, "common", expected_evd, search_check)
        anchor = next(r["evidence_id"] for r in found["results"] if mark in r.get("snippet", ""))
        await self.call("get_evidence", {"evidence_id": anchor}, minute, "common", expected_evd,
                        lambda b: self.check_evidence(b, expected_evd))
        def context_check(body):
            self.check_evidence(body, expected_evd, True)
            reply_ref = "chosen:seed-00000001-part" if base else f"chosen:reply-{pair_minute:03}-part"
            reply_evt = handle(self.conn, reply_ref)[0]
            assert reply_evt in {r["id"] for r in body["evidence"]["context"]}
        await self.call("get_evidence", {"evidence_id": anchor, "context_turns": 4}, minute, "common",
                        expected_evd, context_check)
        def timeline_check(body):
            assert body["status"] == "ok" and expected_evd in {r["evidence_id"] for r in body["results"]}
        await self.call("get_timeline", {"start": start, "end": end, "sources": ["ai_tools"], "limit": 10},
                        minute, "common", expected_evd, timeline_check)
        if self.arm == "C":
            await self.preview_check(minute, anchor, pair_minute, known, "preview")

    async def preview_check(self, minute, anchor, pair_minute, known, kind):
        reply = handle(self.conn, f"chosen:reply-{pair_minute:03}-part")[1] if known else None
        def check(body):
            if known:
                assert body["proof_state"] == "recorded_source_declaration"
                assert [(r["evidence_id"], r["relation"], r["excerpt"]) for r in body["context_candidates"]] == [
                    (reply, "declared_child_owner", f"soaknew response seal{pair_minute:03}")]
                if kind == "preview":
                    self.positive += 1
            else:
                assert body["proof_state"] == "unknown" and not body["context_candidates"]
                if kind == "preview":
                    self.unknown += 1
        await self.call("get_event_evidence_preview", {"evidence_id": anchor}, minute, kind, reply, check)


async def run_workload(args, conn, adapter, importer, lineage, enrollment, channel, log, window_log):
    from penpal.mcp.auth import create_grant, revoke_token
    from penpal.services.purge import preview_purge, commit_purge, PurgeSelector
    from penpal.sources.sink import flush_named_entity_backfill
    home, source, db = paths(args.work)
    denied = {item for e, v in conn.execute("SELECT e.id,v.id FROM raw_events e JOIN evidence v ON v.event_id=e.id WHERE e.bucket='Private'")
              for item in (f"evt_{e}", f"evd_{v}")}
    assert len(denied) == 2
    grant = lambda: create_grant(CLIENT, buckets=["Work"], sources=["ai_tools"], operations=["read"])
    token = grant()
    wire = Wire(args.work, args.arm, channel, conn, denied, log)
    minutes = REHEARSAL_MINUTES if args.rehearsal else tuple(range(MINUTES))
    interval = REHEARSAL_WINDOW if args.rehearsal else WINDOW
    counts = planned(minutes)
    await wire.open(token)
    first_evd = handle(conn, "chosen:seed-00000000-part")[1]
    await wire.call("get_evidence", {"evidence_id": first_evd}, -1, "control", first_evd,
                    lambda b: wire.check_evidence(b, first_evd))
    if args.arm == "C":
        await wire.preview_check(-1, first_evd, None, False, "control")
    initial = canonical(conn)
    assert initial["counts"]["material"] == initial["counts"]["evidence"] == args.records
    t0 = channel.request("start", duration=interval * len(minutes), windows=len(minutes), interval=interval)["origin"]
    submitted = accepted = forgotten = 0
    latest_pair = None
    old_forget_anchor = None
    expected_receipts = 0
    post_forget_bindings = None
    expected_positive = 0
    expected_unknown = 0
    controls = {}
    try:
        for index, minute in enumerate(minutes):
            nominal = t0 + index * interval
            deadline = nominal + interval
            await asyncio.sleep(max(0, nominal - time.monotonic()))
            channel.request("minute", minute=minute, index=index, nominal=nominal, deadline=deadline)
            phase_start = time.monotonic()
            assert phase_start < deadline, "minute window already elapsed"
            unrelated, pair, rounds, active = schedule(minute)
            channel.request("active", active=bool(active or rounds or minute == 180), minute=minute, index=index, edge="start")
            if minute == 120:
                await wire.close()
                await wire.open(token)
                await wire.call("get_evidence", {"evidence_id": first_evd}, minute, "control", first_evd,
                                lambda b: wire.check_evidence(b, first_evd))
                controls["reconnect"] = True
            if minute == 150:
                channel.request("boundary", reason="before_revoke")
                assert revoke_token(token) == 1
                await wire.call("get_evidence", {"evidence_id": first_evd}, minute, "control", first_evd,
                                lambda b: (assert_denied(b)))
                next_token = grant()
                assert next_token != token
                await wire.close()
                token = next_token
                await wire.open(token)
                await wire.call("get_evidence", {"evidence_id": first_evd}, minute, "control", first_evd,
                                lambda b: wire.check_evidence(b, first_evd))
                channel.request("boundary", reason="after_regrant")
                controls["revoke_regrant"] = True
            if active:
                channel.request("boundary", reason="before_capture")
                append(source, args.records, minute, unrelated, pair, args.partitions)
                result = importer.import_source("ai_tools", since=datetime(2000, 1, 1, tzinfo=timezone.utc),
                                                until=datetime(2100, 1, 1, tzinfo=timezone.utc))
                expected = unrelated + (2 if pair else 0)
                submitted += expected
                assert result.status == "done" and result.events == expected, ("capture count", minute, expected, result.status, result.events)
                accepted += result.events
                if pair:
                    latest_pair = minute
                    if minute < 180 and args.arm == "C":
                        expected_receipts += 2
                channel.request("boundary", reason="after_capture")
                if minute == 0:
                    old_forget_anchor = handle(conn, "chosen:req-000-part")[1]
                if args.arm == "C" and minute < 180:
                    assert conn.execute("SELECT count(*) FROM recorded_binding").fetchone()[0] == expected_receipts
            if minute == 180:
                channel.request("boundary", reason="before_forget")
                ref = "chosen:req-000-part"
                _, forget_evd, observed_stamp = handle(conn, ref)
                assert forget_evd == old_forget_anchor and observed_stamp == iso(stamp(args.records, 0))
                prior_cursor = conn.execute("SELECT cursor FROM sync_cursors").fetchall()
                plan = preview_purge(PurgeSelector(source="ai_tools", since=observed_stamp, until=observed_stamp))
                plan_counts = dict(plan.counts)
                assert all(plan_counts[k] == 1 for k in ("raw_events", "evidence", "raw_events_fts"))
                assert args.arm != "C" or plan_counts["recorded_receipt"] >= 1
                result = commit_purge(plan)
                assert result.backup_cleanup_complete and result.backups_remaining == 0
                assert all(dict(result.counts)[k] == 1 for k in ("raw_events", "evidence", "raw_events_fts"))
                assert conn.execute("SELECT cursor FROM sync_cursors").fetchall() == prior_cursor
                assert not conn.execute("SELECT 1 FROM raw_events WHERE external_id=?", (ref,)).fetchone()
                forgotten = 1
                assert conn.execute("SELECT count(*) FROM raw_events").fetchone()[0] == args.records+submitted-1
                assert conn.execute("SELECT count(*) FROM evidence").fetchone()[0] == args.records+submitted-1
                await wire.call("get_evidence", {"evidence_id": forget_evd}, minute, "control", forget_evd, assert_missing)
                if args.arm == "C":
                    await wire.call("get_event_evidence_preview", {"evidence_id": forget_evd}, minute, "control",
                                    forget_evd, assert_missing)
                old_reply = handle(conn, "chosen:reply-000-part")[1]
                await wire.call("get_evidence", {"evidence_id":old_reply}, minute, "control", old_reply,
                                lambda b:wire.check_evidence(b, old_reply))
                with sqlite3.connect(source) as src:
                    assert src.execute("SELECT count(*) FROM part WHERE id='req-000-part'").fetchone()[0] == 1
                if args.arm == "C":
                    post_forget_bindings = conn.execute("SELECT count(*) FROM recorded_binding").fetchone()[0]
                controls["forget"] = {"preview": plan_counts, "actual": dict(result.counts),
                                      "backup_cleanup_complete": result.backup_cleanup_complete}
                channel.request("boundary", reason="after_forget")
            # Idle rounds use the old seed anchor, so they cannot accidentally
            # turn a forgotten evidence ID into a passing expected-positive read.
            anchor_min = latest_pair if active else None
            known = args.arm == "C" and active and minute < 180
            if args.arm == "C":
                expected_positive += rounds if known else 0
                expected_unknown += rounds if not known else 0
            for _ in range(rounds):
                await wire.round(minute, anchor_min, args.records, known)
            if minute == 179:
                expected_prefix = planned(m for m in minutes if m < 180)
                expected_previous = args.records + expected_prefix["unrelated"] + 2 * expected_prefix["pairs"]
                assert conn.execute("SELECT count(*) FROM raw_events").fetchone()[0] == expected_previous
                assert conn.execute("SELECT count(*) FROM evidence").fetchone()[0] == expected_previous
                with sqlite3.connect(source) as src:
                    assert src.execute("SELECT count(*) FROM part").fetchone()[0] == expected_previous
                controls["prefix_179"] = expected_previous
            if minute == 179 and args.arm == "C":
                from penpal.sources.recorded_control import preview_release, commit_release
                from penpal.sources.recorded_relation_recorder import Recorder
                channel.request("boundary", reason="before_release")
                prior_cursor = conn.execute("SELECT cursor FROM sync_cursors").fetchall()
                rec = Recorder(lineage)
                commit_release(rec, preview_release(rec, enrollment))
                assert conn.execute("SELECT cursor FROM sync_cursors").fetchall() == prior_cursor
                _, prior_anchor, _ = handle(conn, f"chosen:req-{latest_pair:03}-part")
                await wire.preview_check(minute, prior_anchor, latest_pair, True, "control")
                controls["release"] = True
                channel.request("boundary", reason="after_release")
            if minute >= 210:
                assert not conn.execute("SELECT 1 FROM raw_events WHERE external_id='chosen:req-000-part'").fetchone()
                if args.arm == "C":
                    # No new graph enrollments or new proof after release.
                    assert conn.execute("SELECT count(*) FROM recorded_binding").fetchone()[0] == post_forget_bindings
            if active:
                # Match only after five *real* seconds idle inside this window;
                # never force collection, cache reset or backfill per minute.
                idle_start = time.monotonic()
                if deadline - idle_start > 5.3:
                    await asyncio.sleep(5)
                idle_waited = time.monotonic() - idle_start
                if deadline - time.monotonic() > .25:
                    channel.request("quiescent", minute=minute, matched=idle_waited >= 5)
            channel.request("active", active=False, minute=minute, index=index, edge="end")
            finished = time.monotonic()
            window_log.write(json.dumps(dict(index=index, minute=minute, nominal=nominal, started=phase_start,
                                             finished=finished, deadline=deadline, unrelated=unrelated, pair=pair,
                                             rounds=rounds, submitted=submitted, accepted=accepted,
                                             forgotten=forgotten)) + "\n")
            window_log.flush()
            assert finished < deadline, ("minute deadline exceeded", minute, finished - deadline)
            await asyncio.sleep(max(0, deadline - time.monotonic()))
        elapsed = time.monotonic() - t0
        assert elapsed >= interval * len(minutes)
        channel.request("finish", elapsed=elapsed)
        # End sample and 4h clock already observed; bounded final enrichment
        # and cleanup are separately timed, not moved into the nominal workload.
        drain_begin = time.monotonic()
        flush_named_entity_backfill()
        drain_seconds = time.monotonic() - drain_begin
        final = canonical(conn)
        total = counts["unrelated"] + 2 * counts["pairs"]
        assert submitted == accepted == total and forgotten == 1
        assert final["counts"]["material"] == final["counts"]["evidence"] == args.records + total - 1
        assert final["soak_fts"] == total - 1
        with sqlite3.connect(source) as src:
            assert src.execute("SELECT count(*) FROM part").fetchone()[0] == args.records + total
            max_stamp = src.execute("SELECT max(time_created) FROM part").fetchone()[0]
        assert final["cursor"] == [max_stamp], (final["cursor"], max_stamp)
        assert wire.common == counts["common"]
        assert wire.preview == (counts["preview"] if args.arm == "C" else 0)
        assert wire.positive == expected_positive and wire.unknown == expected_unknown
        assert conn.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        assert set(controls) == ({"reconnect", "revoke_regrant", "forget", "release", "prefix_179"} if args.arm == "C"
                                 else {"reconnect", "revoke_regrant", "forget", "prefix_179"})
        p95 = sorted(wire.preview_latencies)[math.ceil(.95 * len(wire.preview_latencies)) - 1] if wire.preview_latencies else None
        assert p95 is None or p95 <= 2
        return dict(arm=args.arm, initial=initial, final=final, source_records=args.records + total,
                    submitted=submitted, accepted=accepted, forgotten=forgotten, elapsed=elapsed,
                    planned=counts, common=wire.common, preview=wire.preview, control_calls=wire.controls,
                    preview_positive=wire.positive, preview_unknown=wire.unknown, preview_p95_seconds=p95,
                    controls=controls, tools=wire.tools, final_drain_seconds=drain_seconds, **usage())
    finally:
        await wire.close()


def assert_denied(body):
    assert body["status"] == "permission_denied" and not body.get("evidence") and not body.get("results")


def assert_missing(body):
    assert body["status"] == "not_found" and not body.get("evidence") and not body.get("context_candidates")


def worker(args):
    safe_root(args.work)
    setup_env(args.work)
    import penpal
    assert "site-packages" in penpal.__file__
    channel = Channel(args.fd)
    channel.request("worker_hello", pid=os.getpid())
    from penpal.sources import importer
    from penpal.sources.plugins.ai_tools import AiToolsSource
    from penpal.store.db import init_db, get_conn, close
    home, source, db = paths(args.work)
    init_db(db)
    conn = get_conn()
    adapter = AiToolsSource(use_cursor=True, env={"HOME": str(home)})
    inst = next(i for i in adapter.discover() if i.metadata["tool_id"] == "opencode" and i.metadata["history_idx"] == 0)
    adapter.discover = lambda: [inst]
    importer.get_source = lambda n: adapter if n == "ai_tools" else None
    scope, lineage, enrollment = nullcontext(), None, None
    if args.arm == "C":
        from penpal.store.recorded_stage import ManagedLineage, prepare, prepared_scope
        from penpal.sources.recorded_relation_recorder import Recorder
        from penpal.sources.recorded_observer import enroll_observer
        mid = conn.execute("SELECT id FROM sources WHERE type='ai_tools' AND locator=?", (str(source.parent),)).fetchone()[0]
        cid = conn.execute("SELECT id FROM sources WHERE type='ai_tools' AND locator=?", (inst.locator,)).fetchone()[0]
        lineage = ManagedLineage(args.work / "epoch", create=True)
        backup = prepare(lineage)
        scope = prepared_scope(backup.database, lineage)
    with scope:
        if args.arm == "C":
            init_db(db)
            conn = get_conn()
            enrollment = enroll_observer(Recorder(lineage), home, mid, cid, SCHEMA, "chosen")
        assert conn.execute("SELECT MAX(version) FROM _schema_version").fetchone()[0] == (46 if lineage else 45)
        with (args.out / "calls.jsonl").open("w") as log, (args.out / "windows.jsonl").open("w") as windows:
            result = asyncio.run(run_workload(args, conn, adapter, importer, lineage, enrollment, channel, log, windows))
        close()
    write(args.out / "worker.json", result)
    channel.close()


def native_metrics(pid):
    """No RSS fallback for physical memory and no fake zero for missing I/O."""
    from penpal.foundation.mcp_census import native_sample, _rusage
    a, b = native_sample(pid), native_sample(pid)
    read = written = None
    if sys.platform == "darwin":
        from penpal.foundation.process_memory import _RusageInfoV2, _RUSAGE_INFO_V2
        info = _RusageInfoV2()
        call = _rusage()
        if call and call(pid, _RUSAGE_INFO_V2, ctypes.byref(info)) == 0 and str(info.ri_proc_start_abstime) == b.birth:
            read, written = int(info.ri_diskio_bytesread), int(info.ri_diskio_byteswritten)
    c = native_sample(pid)
    stable = a.state == b.state == c.state == "ok" and bool(b.birth) and a.birth == b.birth == c.birth
    return dict(pid=pid, birth=b.birth if stable else None, rss=b.rss if stable else None,
                physical=b.footprint if stable else None, disk_read=read if stable else None,
                disk_write=written if stable else None, stable=stable,
                states=[a.state, b.state, c.state])


def parent_pid(pid):
    try:
        raw = subprocess.check_output(["ps", "-p", str(pid), "-o", "ppid="], timeout=1, text=True)
        return int(raw.strip())
    except (ValueError, OSError, subprocess.SubprocessError):
        return None


def trend(rows, native):
    key = "physical" if native else "rss"
    values = {row["minute"]: row[key] for row in rows if row.get("matched") and row.get("complete") and row.get(key) is not None}
    output = []
    for early, late, slope_range, generation in ((range(10, 20), range(50, 60), range(10, 60), 0),
                                                  (range(155, 165), range(165, 175), range(155, 180), 2)):
        relevant = {r["minute"]: r for r in rows if r.get("matched") and r.get("complete") and r.get(key) is not None and r["generation"] == generation}
        a, b = [values[i] for i in early if i in relevant], [values[i] for i in late if i in relevant]
        slopes = [(relevant[j][key] - relevant[i][key]) / (j - i) for i in slope_range for j in slope_range
                  if i < j and i in relevant and j in relevant]
        n = sum(i in relevant for i in slope_range)
        median_a = statistics.median(a) if a else None
        median_b = statistics.median(b) if b else None
        limit = median_a + max(128 * MIB, .2 * median_a) if median_a is not None else None
        slope = statistics.median(slopes) if n >= 30 else None
        output.append(dict(generation=generation, early_count=len(a), late_count=len(b), early=median_a,
                           late=median_b, median_limit=limit, slope_bytes_per_minute=slope, slope_points=n,
                           ok=len(a)==len(b)==10 and median_b <= limit and (slope is None or slope <= MIB),
                           slope_status="measured" if slope is not None else "insufficient_matched_generation"))
    return output


class Monitor:
    """One independent supervisor, one owned importer group and one SDK leaf.

    Atomic simultaneous sampling is impossible with OS per-PID probes. Each
    bounded point requires the same positive identities / registration before
    and after, and records its measured span; no sum of unrelated peaks.
    """
    def __init__(self, process, work, out, native):
        from penpal.foundation.mcp_census import boot_token, native_sample
        self.worker, self.work, self.out, self.native = process, work, out, native
        self.boot = boot_token()
        self.worker_birth = native_sample(process.pid).birth
        assert self.boot and self.worker_birth
        self.server = None
        self.known = []
        self.generation = -1
        self.origin = self.duration = self.interval = None
        self.active = self.transition = False
        self.next_burst = None
        self.samples = []
        self.quiet = []
        self.minutes = 0
        self.bursts = 0
        self.full_misses = []
        self.failures = []
        self.sustained = 0
        self.peak_physical = self.peak_rss = self.peak_registered = None
        self.peak_disk = 0
        self.disk_previous = {}
        self.disk_deltas = []
        self.disk_read = self.disk_write = 0
        self.finished = False
        self.stream = (out / "samples.jsonl").open("w")
        self.events = (out / "lifecycle.jsonl").open("w")

    def journal(self, event, **fields):
        self.events.write(json.dumps(dict(event=event, monotonic=time.monotonic(), **fields))+"\n")
        self.events.flush()

    def census(self):
        from penpal.foundation.mcp_census import sample_registered_mcp
        return sample_registered_mcp(self.work / "home/.penpal")

    def validate_server(self):
        row = self.server
        if row is None:
            return None
        c = self.census()
        observations = c["observations"]
        matches = [r for r in observations if r.get("identity") == row["identity"] and r.get("pid") == row["pid"]
                   and r.get("generation") == row["generation"] and r.get("state") in ("footprint", "rss")]
        return bool(c["inventory_complete"] and c["registered_identity_count"] == 1 and len(matches) == 1)

    def sample(self, kind, *, deadline=None, **fields):
        start = time.monotonic()
        valid = self.validate_server() if self.server else False
        # During planned transitions, no automatic complete measurement is
        # invented. An actually missing scheduled burst remains a failure.
        pids = group_pids(self.worker.pid, timeout=1)
        if self.server:
            pids = sorted(set(pids) | {self.server["pid"]})
        rows = [native_metrics(pid) for pid in pids]
        final_pids = group_pids(self.worker.pid, timeout=1)
        if self.server:
            final_pids = sorted(set(final_pids) | {self.server["pid"]})
        same = pids == final_pids
        after = self.validate_server() if self.server else False
        # Recheck every observed PID's positive native birth at the end of
        # the bounded point, not merely its earlier local triple.
        from penpal.foundation.mcp_census import native_sample
        for r in rows:
            observed = native_sample(r["pid"])
            r["birth_after"] = observed.birth if observed.state == "ok" else None
            r["state_after"] = observed.state
        final_recheck=group_pids(self.worker.pid,timeout=1)
        if self.server:
            final_recheck=sorted(set(final_recheck)|{self.server["pid"]})
        same = same and final_recheck==pids
        worker = next((r for r in rows if r["pid"] == self.worker.pid), {})
        server = next((r for r in rows if self.server and r["pid"] == self.server["pid"]), {})
        server_identity = bool(server.get("birth") and registered_identity(
            self.boot, server["pid"], server["birth"]) == self.server["identity"]) if self.server else False
        complete = (not self.transition and bool(valid and after and same and server_identity)
                    and worker.get("birth") == self.worker_birth
                    and all(r["stable"] and r["birth_after"] == r["birth"] and r["rss"] and (not self.native or (
                        r["physical"] and r["disk_read"] is not None and r["disk_write"] is not None)) for r in rows))
        ended = time.monotonic()
        if deadline is not None and ended > deadline:
            complete = False
        if ended - start > 5:
            complete = False
        # Keep positive values independently for redline even if membership
        # changed; only a coherent complete point gets aggregate credit.
        rsum = sum(r["rss"] for r in rows if r["rss"] is not None)
        psum = sum(r["physical"] for r in rows if r["physical"] is not None) if any(r["physical"] is not None for r in rows) else None
        from penpal.store.backups import list_backups
        home, source, db = paths(self.work)
        def size(path):
            try:
                return path.stat().st_size
            except FileNotFoundError:
                return 0
        components = {"source":size(source), "source_wal":size(source.with_name(source.name+"-wal")),
                      "db":size(db), "db_wal":size(db.with_name(db.name+"-wal")),
                      "backups":sum(size(p) for p in list_backups(db)),
                      "work_tmp":workspace_bytes(self.work/"tmp"),
                      "artifact":workspace_bytes(self.out)}
        disk = workspace_bytes(self.work.parent) + components["artifact"]
        self.peak_disk = max(self.peak_disk, disk)
        if rsum:
            self.peak_rss = max(self.peak_rss or 0, rsum)
        if psum is not None:
            self.peak_physical = max(self.peak_physical or 0, psum)
        if server.get("physical") is not None:
            self.peak_registered = max(self.peak_registered or 0, server["physical"])
        row = dict(kind=kind, start=start, ended=ended, complete=bool(complete), generation=self.generation,
                   rss=rsum if complete else None, physical=psum if complete else None,
                   positive_rss=rsum, positive_physical=psum, process_rows=rows, group_pre=pids,
                   group_post=final_pids, group_recheck=final_recheck, boot=self.boot,
                   registry_before=valid, registry_after=after,
                   bytes_workspace=disk, disk_components=components, deadline=deadline, **fields)
        self.samples.append(row)
        self.stream.write(json.dumps(row)+"\n"); self.stream.flush()
        if not complete:
            self.full_misses.append((kind, fields.get("minute"), fields.get("index"), "identity_or_deadline"))
        if self.origin is not None and not self.finished and complete and self.native:
            delta_r = delta_w = 0
            for r in rows:
                identity = (self.boot, r["pid"], r["birth"])
                now = (r["disk_read"], r["disk_write"])
                old = self.disk_previous.get(identity)
                if old is not None:
                    dr, dw = now[0]-old[0], now[1]-old[1]
                    if dr < 0 or dw < 0:
                        self.failures.append("io_counter_regression")
                    else:
                        delta_r += dr; delta_w += dw
                elif r["pid"] == self.worker.pid and kind != "minute":
                    self.failures.append("worker_io_baseline_missing")
                self.disk_previous[identity] = now
            self.disk_read += delta_r; self.disk_write += delta_w
            self.disk_deltas.append((ended, delta_r, delta_w))
        # A new registered generation gets an explicit fresh baseline. No
        # delta is stitched across PID/birth; start/end boundary overhead is
        # separately disclosed, not asserted full process-lifetime accounting.
        if psum is not None and psum > MEMORY_CAP:
            self.failures.append("sampled_physical_redline")
        if kind in ("burst","minute"):
            self.sustained = self.sustained+1 if psum is not None and psum>MEMORY_CAP else 0
        if (psum is not None and psum > HARD_PHYSICAL) or any((r["rss"] or 0)>RSS_CAP for r in rows) or self.sustained >= 2:
            raise RuntimeError("owned process hard resource stop")
        if disk > DISK_CAP or workspace_bytes(self.out) > EVIDENCE_CAP or self.disk_write > IO_CAP:
            raise RuntimeError("disk/evidence hard stop")
        if self.native and self.disk_deltas:
            recent = sum(w for ts, _, w in self.disk_deltas if ended-900 < ts <= ended)
            if self.origin is not None and ended-self.origin >= 900 and recent > 900*MIB:
                self.failures.append("rolling_write_budget")
        return row

    def on(self, request):
        event = request["event"]
        if event == "worker_hello":
            assert request["pid"] == self.worker.pid and self.server is None and self.origin is None
            self.journal(event, pid=self.worker.pid, birth=self.worker_birth, boot=self.boot)
        elif event == "registered":
            row = request["row"]
            assert request["generation"] == self.generation + 1
            assert self.server is None and parent_pid(row["pid"]) == self.worker.pid
            current = native_metrics(row["pid"])
            assert current["stable"] and registered_identity(self.boot,row["pid"],current["birth"]) == row["identity"]
            self.server = row
            self.generation = request["generation"]
            self.transition = False
            self.known.append({**row, "boot":self.boot,"birth":current["birth"],"parent":self.worker.pid,
                               "point_status":"measured","registered_identity":row["identity"]})
            self.journal(event, generation=self.generation, identity=row["identity"], pid=row["pid"], birth=current["birth"], boot=self.boot)
            self.sample("registered_boundary")
        elif event == "before_close":
            assert request["generation"] == self.generation and self.server
            self.sample("before_close")
            self.transition = True
            self.journal(event, generation=self.generation)
        elif event == "after_close":
            assert request["generation"] == self.generation and self.transition
            evidence = verify_registered_exit(self.known[-1])
            self.journal(event, generation=self.generation, **evidence)
            assert evidence["status"] == "gone_or_replaced"
            self.server = None
            # Verify registered metadata is absent or only stale, never
            # interpret a context-manager exit alone as process cleanup.
            c = self.census()
            assert c["inventory_complete"] and c["verified_alive_count"] == 0 and c["unknown_count"] == 0
        elif event == "start":
            assert self.origin is None and self.server and not self.transition
            self.origin = time.monotonic() + .5
            self.duration, self.interval = request["duration"], request["interval"]
            assert self.duration == (MINUTES*WINDOW if self.native else REHEARSAL_WINDOW*len(REHEARSAL_MINUTES))
            assert self.interval == (WINDOW if self.native else REHEARSAL_WINDOW)
            assert request["windows"] == self.duration//self.interval
            self.next_burst = self.origin + 5
            self.journal(event, origin=self.origin, duration=self.duration, interval=self.interval)
            return {"origin": self.origin}
        elif event == "minute":
            index, nominal = request["index"], request["nominal"]
            assert index == self.minutes and abs(nominal - (self.origin+index*self.interval)) < .0001
            assert request["minute"] == (index if self.native else REHEARSAL_MINUTES[index])
            assert abs(request["deadline"]-nominal-self.interval) < .0001
            assert time.monotonic() >= nominal
            self.minutes += 1
            self.sample("minute", deadline=nominal+5, minute=request["minute"], index=index, nominal=nominal)
        elif event == "active":
            self.active = bool(request["active"])
            changed_at = time.monotonic()
            assert request["index"]==self.minutes-1 and request["edge"] in ("start","end")
            assert request["minute"]==(request["index"] if self.native else REHEARSAL_MINUTES[request["index"]])
            self.journal("active", active=self.active, changed_at=changed_at,
                         minute=request["minute"], index=request["index"], edge=request["edge"])
        elif event == "boundary":
            self.sample("boundary", reason=request["reason"])
        elif event == "quiescent":
            row = self.sample("quiescent", minute=request["minute"], matched=request["matched"])
            self.quiet.append(row)
        elif event == "finish":
            actual = time.monotonic() - self.origin
            assert actual >= self.duration and request["elapsed"] >= self.duration
            assert self.minutes == self.duration // self.interval and not self.active
            self.sample("final", deadline=self.origin+self.duration+5)
            self.finished = True
            self.journal(event, actual=actual)
        else:
            raise ValueError("unexpected monitor event")
        return {}

    def tick(self):
        now = time.monotonic()
        while self.next_burst is not None and self.next_burst < self.origin+self.duration and now >= self.next_burst:
            nominal = self.next_burst
            self.next_burst += 5
            if self.active:
                self.bursts += 1
                if self.transition:
                    self.full_misses.append(("burst", None, None, "planned_transition_at_scheduled_burst"))
                    self.journal("burst_missed", nominal=nominal, reason="transition")
                else:
                    self.sample("burst", deadline=nominal+5, nominal=nominal)
            now = time.monotonic()

    def close(self, cleanup):
        self.stream.close()
        self.events.close()
        rows = self.samples
        native_values = [r["physical"] for r in rows if r["complete"] and r["physical"] is not None]
        trends = trend(self.quiet, self.native)
        if self.native and any(not t["ok"] for t in trends):
            self.failures.append("matched_memory_growth_or_missing")
        if self.full_misses:
            self.failures.append("incomplete_sample_coverage")
        if not self.finished or self.minutes != (MINUTES if self.native else len(REHEARSAL_MINUTES)):
            self.failures.append("incomplete_clock_or_windows")
        if len(self.known) != 3 or self.server is not None or not cleanup:
            self.failures.append("lifecycle_or_cleanup")
        result = dict(native=self.native, minutes=self.minutes, bursts=self.bursts, known_generations=len(self.known),
                      sampled=len(rows), complete=sum(r["complete"] for r in rows), misses=self.full_misses,
                      first_physical=native_values[0] if native_values else None,
                      last_physical=native_values[-1] if native_values else None,
                      peak_sampled_physical=self.peak_physical if self.native else None,
                      peak_sampled_registered=self.peak_registered if self.native else None,
                      peak_observed_rss=self.peak_rss, peak_workspace=self.peak_disk,
                      observed_io_read=self.disk_read if self.native else None,
                      observed_io_write=self.disk_write if self.native else None,
                      io_scope="same verified identity deltas over first/last measured points; excludes unobserved startup/teardown and setup",
                      io_points=len(self.disk_deltas), trends=trends,
                      coverage_scope="same identity set rechecked within bounded sample span; no continuous peak or complete child lifetime claim",
                      failures=sorted(set(self.failures)), status="passed" if not self.failures else "failed")
        write(self.out / "monitor.json", result)
        return result


def run_supervisor(args, work):
    safe_root(work)
    parent, child = socket.socketpair()
    python = sys.executable
    command = [python, str(Path(__file__).resolve()), "--worker", "--fd", str(child.fileno()),
               "--arm", args.arm, "--work", str(work), "--out", str(args.out), "--records", str(args.records),
               "--partitions", str(args.partitions)]
    if args.rehearsal:
        command += ["--rehearsal"]
    process = subprocess.Popen(command, pass_fds=(child.fileno(),), start_new_session=True,
                               stdout=subprocess.DEVNULL, stderr=(args.out/"worker.log").open("wb"),
                               env={k:v for k,v in os.environ.items() if k != "PYTHONPATH"})
    child.close()
    try:
        monitor = Monitor(process, work, args.out, not args.rehearsal)
    except BaseException:
        # Child waits for worker_hello ack before opening any source/SDK leaf.
        parent.close()
        os.killpg(process.pid, signal.SIGTERM)
        process.wait(timeout=3)
        raise
    failure = None
    start = time.monotonic()
    pending = b""
    try:
        while process.poll() is None:
            monitor.tick()
            now = time.monotonic()
            budget = monitor.duration + 120 if monitor.duration else 900
            if now - (monitor.origin if monitor.origin else start) > budget:
                raise RuntimeError("worker elapsed budget exceeded")
            if workspace_bytes(args.out) > EVIDENCE_CAP:
                raise RuntimeError("evidence cap")
            ready, _, _ = select.select([parent], [], [], .25)
            if not ready:
                continue
            next_bytes = parent.recv(8192)
            if not next_bytes:
                break
            pending += next_bytes
            assert len(pending) < 32768
            while b"\n" in pending:
                line, pending = pending.split(b"\n", 1)
                try:
                    answer = monitor.on(json.loads(line))
                    parent.sendall(json.dumps({"ok": True, **answer}).encode()+b"\n")
                except BaseException as exc:
                    parent.sendall(json.dumps({"ok":False, "reason":type(exc).__name__}).encode()+b"\n")
                    raise
        assert process.wait(timeout=30) == 0, "product worker failed"
    except BaseException as exc:
        failure = f"{type(exc).__name__}: {exc}"
        monitor.failures.append("worker_or_supervisor_failure")
    finally:
        parent.close()
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGTERM)
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()
        # Terminate only verified, explicitly registered descendants of this
        # fixture if failed. A PID reused by another process is never killed.
        from penpal.foundation.mcp_census import native_sample, boot_token
        cleanup = group_pids(process.pid) == []
        for evidence in monitor.known:
            status = verify_registered_exit(evidence)
            if status["status"] != "gone_or_replaced":
                sampled = native_sample(evidence["pid"])
                if boot_token()==evidence["boot"] and sampled.state == "ok" and sampled.birth == evidence["birth"]:
                    try:
                        os.kill(evidence["pid"], signal.SIGTERM)
                    except ProcessLookupError:
                        pass
                    time.sleep(.3)
                    sampled = native_sample(evidence["pid"])
                    if boot_token()==evidence["boot"] and sampled.state == "ok" and sampled.birth == evidence["birth"]:
                        os.kill(evidence["pid"], signal.SIGKILL)
                status = verify_registered_exit(evidence)
            cleanup = cleanup and status["status"] == "gone_or_replaced"
        report = monitor.close(cleanup)
        if not cleanup:
            failure = failure or "unverified cleanup"
        if failure or report["status"] != "passed":
            write(args.out/"failure.json", {"reason":failure, "monitor":report})
            raise RuntimeError("soak failed; inspect bounded evidence")


def orchestration(args):
    assert args.out.resolve() == args.out and not args.out.exists()
    if not args.rehearsal:
        assert sys.platform == "darwin" and platform.machine()=="arm64"
        assert args.records == SEED and args.partitions == PARTITIONS
    else:
        assert sys.platform == "linux" and 3 <= args.records <= 8000 and 1 <= args.partitions <= PARTITIONS
    args.out.mkdir(mode=0o700)
    with isolated_workspace() as root:
        work = root/"work";work.mkdir()
        assert not args.out.is_relative_to(root)
        assert os.statvfs(root).f_bavail * os.statvfs(root).f_frsize > 3*1024*MIB
        # Seed through real prior-verified source acceptance and receipt path.
        # Run in its own process because setup changes HOME and global DB.
        begin = time.monotonic()
        cmd = [sys.executable, str(Path(__file__).resolve()), "--seed", "--arm",args.arm, "--work",str(work),
               "--records",str(args.records), "--partitions",str(args.partitions),"--out",str(args.out)]
        subprocess.run(cmd, check=True, timeout=900, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        write(args.out/"seed-timing.json", {"elapsed":time.monotonic()-begin, "workspace_bytes":workspace_bytes(root),
                                          "excluded_from_soak":True})
        run_supervisor(args,work)
    assert not root.exists()
    write(args.out/"result.json", {"status":"rehearsal_passed_not_native" if args.rehearsal else "native_arm_passed",
                                   "arm":args.arm,"isolated_workspace_removed":True,
                                   "duration":REHEARSAL_WINDOW*len(REHEARSAL_MINUTES) if args.rehearsal else DURATION,
                                   "scope":"synthetic hosted fixture; no real user Mac/data/release; D not run"})


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--arm", required=True, choices=["B","C"])
    parser.add_argument("--worker",action="store_true")
    parser.add_argument("--serve",action="store_true")
    parser.add_argument("--seed",action="store_true")
    parser.add_argument("--rehearsal",action="store_true")
    parser.add_argument("--work",type=Path)
    parser.add_argument("--out",type=Path)
    parser.add_argument("--fd",type=int)
    parser.add_argument("--records",type=int,default=SEED)
    parser.add_argument("--partitions",type=int,default=PARTITIONS)
    args=parser.parse_args()
    if args.serve:
        serve(args)
    elif args.worker:
        worker(args)
    elif args.seed:
        safe_root(args.work)
        result=seed(args.work,args.records,args.partitions)
        write(args.out/"seed.json",result)
    else:
        orchestration(args)


if __name__ == "__main__":
    main()
