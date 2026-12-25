"""Explicit read-only retained JSONL locator congruence, not producer identity."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import fcntl
from fnmatch import fnmatchcase
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
from time import monotonic
import tomllib

import click

from penpal.capture.capture_control import source_writes_allowed
from penpal.config import config_from_mapping
from penpal.foundation.project import project_from_metadata_json
from penpal.mcp.auth import check_access
from penpal.search.engine import scoped_evidence
from penpal.sources.cleaning.config import cleaning_config_from_mapping
from penpal.sources.cleaning.dedup import dedup_events
from penpal.sources.recipes.catalog import load_catalog, expand_vars_and_tilde, has_bundled_role_schema
from penpal.sources.recipes.engine import RecipeEngine, _RoleObservedRecord, _parse_observed_json, get_base_dir_from_glob
from penpal.sources.registry import accept_event
from penpal.sources.sink import (
    _exact_replay_material, _verify_source_and_evidence, canonical_material_projection, redact_event,
)
from penpal.store.buckets import load_bucket_rules, normalize_bucket, resolve_bucket
from penpal.store.native_relations import RelationMaterial, material_digest
from penpal.utils.paths import db_lock_path, resolve_database_path

MAX_BYTES = 65536
MAX_LINE_BYTES = 16384
MAX_LINES = 1024
MAX_RECIPE_HISTORIES = 16
DEADLINE_SECONDS = .5


class Unsupported(ValueError):
    pass


def _stamp(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _read_policy_file(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        return None
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or before.st_size > MAX_BYTES:
            raise Unsupported
        data = bytearray()
        while len(data) <= MAX_BYTES:
            chunk = os.read(fd, min(4096, MAX_BYTES + 1 - len(data)))
            if not chunk:
                break
            data.extend(chunk)
        if (len(data) > MAX_BYTES or _stamp(before) != _stamp(os.fstat(fd))
                or _stamp(before) != _stamp(path.stat()) or path.is_symlink()):
            raise Unsupported
        return bytes(data)
    finally:
        os.close(fd)


def _policy(home):
    base = home / ".penpal"
    if not base.is_dir() or base.resolve() != base or os.environ.get("PENPAL_DEV") == "1":
        raise Unsupported
    config_path, cleaning_path = base / "config.toml", base / "cleaning.toml"
    before = (_read_policy_file(config_path), _read_policy_file(cleaning_path))
    cfg = config_from_mapping(tomllib.loads(before[0].decode("utf-8")) if before[0] is not None else {})
    cleaning = cleaning_config_from_mapping(tomllib.loads(before[1].decode("utf-8")) if before[1] is not None else {})
    return cfg, cleaning, before


def _db_stamp(path):
    if path.is_symlink() or not path.is_file():
        raise Unsupported
    info = path.stat()
    return info.st_dev, info.st_ino


def _connect(db):
    # Never initialize or migrate. Live WAL uses normal SQLite read locking/SHM,
    # not immutable or copied reads. Missing detectable sidecar -> abstain.
    if db.with_name(db.name + "-wal").exists() and not db.with_name(db.name + "-shm").is_file():
        raise Unsupported
    conn = sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=.05)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        deadline = monotonic() + DEADLINE_SECONDS
        conn.set_progress_handler(lambda: int(monotonic() >= deadline), 1000)
        conn.execute("BEGIN")
        schema = conn.execute("SELECT MAX(version) FROM _schema_version").fetchone()
        if schema is None or schema[0] != 45:
            raise Unsupported
        return conn
    except BaseException:
        conn.close()
        raise


def _retained_selection(conn, token, client, evidence_id):
    grant = check_access(token, client, "read", conn=conn).grant
    if grant is None:
        return None
    row = scoped_evidence(evidence_id, sources=list(grant.sources) if grant.sources is not None else None,
                          buckets=list(grant.buckets), conn=conn, preview=True)
    if row is None or row.get("oversized"):
        return None
    if row["source"] != "ai_tools" or not source_writes_allowed(row["source"], conn=conn):
        raise Unsupported
    stored = conn.execute(
        "SELECT * FROM raw_events WHERE id=? AND length(CAST(metadata_json AS BLOB))<=65536 "
        "AND length(CAST(content_text AS BLOB))<=65536", (row["event_id"],),
    ).fetchone()
    source = conn.execute("SELECT id,type,locator,created_at,enabled FROM sources WHERE id=? AND length(locator)<=4096",
                          (row["source_id"],)).fetchone()
    if stored is None or source is None:
        raise Unsupported
    if source["type"] != row["source"] or not row["external_id"] or source["enabled"] != 1:
        raise Unsupported
    ref = RelationMaterial(row["event_id"], evidence_id, row["source_id"], row["source"],
                           source["locator"], row["external_id"], stored["content_hash"], row["locator"],
                           row["line"], row["evidence_hash"])
    proof = material_digest(conn, ref, row["bucket"])
    if not proof:
        raise Unsupported
    # Reconstructed retained reference, not a new native or capture receipt.
    return grant, row, dict(stored), dict(source), None, proof


def _load_tool(home, name):
    """Select one packaged recipe, never discover live source instances."""
    if type(name) is not str or not re.fullmatch(r"[a-z0-9_-]{1,64}", name):
        raise Unsupported
    if any(os.path.lexists(home / ".penpal/catalog" / (name + suffix)) for suffix in (".toml", ".disabled")):
        raise Unsupported
    tool = next((t for t in load_catalog() if t.id == name), None)
    if tool is None or tool.adapter or not tool.readable or not tool.enabled:
        raise Unsupported
    return tool


def _lexical_history(home, row, source, history):
    """Lexical compatibility only; no glob expansion to files or source stat."""
    if not history.glob.startswith("~/") or "**" in history.glob:
        raise Unsupported
    env = {"HOME": str(home)}
    root = get_base_dir_from_glob(history.glob, env)
    path = Path(row["locator"] or "")
    pattern = Path(expand_vars_and_tilde(history.glob, env))
    if (str(root) != source["locator"] or not root.is_relative_to(home)
            or not path.is_relative_to(root) or len(pattern.parts) != len(path.parts)
            or not all(fnmatchcase(p, g) for p, g in zip(path.parts, pattern.parts, strict=True))):
        return None
    return root, path


def _resolve_cursor(conn, home, retained, instance_id):
    """Resolve one exact enabled registration, with no registry enumeration.

    Ordinary material stores its tool label/root but not history ordinal. Where
    two packaged histories could describe this locator, do not choose by which
    registration happens to be enabled today; an owner may select explicitly.
    """
    _, row, stored, source, _, _ = retained
    if instance_id is None:
        name = json.loads(stored["metadata_json"]).get("tool")
        tool = _load_tool(home, name)
        if len(tool.history) > MAX_RECIPE_HISTORIES:
            raise Unsupported
        # Even unqualified overlapping histories are ambiguity, not evidence of
        # a unique prior interpretation. Only a single literal match qualifies.
        matches = [(i, pair) for i, history in enumerate(tool.history)
                   if (pair := _lexical_history(home, row, source, history)) is not None]
        if len(matches) != 1:
            raise Unsupported
        index, (root, _) = matches[0]
        locator = f"{name}#{index}@{root}"
        cursor = conn.execute(
            "SELECT s.id,s.type,s.locator,s.created_at,s.enabled FROM sources s JOIN sync_cursors c ON c.source_id=s.id "
            "WHERE s.type=? AND s.locator=? AND length(s.locator)<=4096",
            (row["source"], locator),
        ).fetchone()
    else:
        cursor = conn.execute(
            "SELECT s.id,s.type,s.locator,s.created_at,s.enabled FROM sources s JOIN sync_cursors c ON c.source_id=s.id "
            "WHERE s.id=? AND length(s.locator)<=4096", (instance_id,),
        ).fetchone()
    if (cursor is None or source["id"] == cursor["id"]
            or cursor["type"] != row["source"] or cursor["enabled"] != 1):
        raise Unsupported
    return dict(cursor)


def _selection(conn, cfg, home, token, client, evidence_id, instance_id):
    retained = _retained_selection(conn, token, client, evidence_id)
    if retained is None or not _bucket_permitted(conn, cfg, retained):
        return None
    cursor = _resolve_cursor(conn, home, retained, instance_id)
    return (*retained[:4], cursor, retained[5])


def _descriptor(home, row, source, cursor):
    m = re.fullmatch(r"([a-z0-9_-]{1,64})#([0-9]{1,3})@(.+)", cursor["locator"])
    if not m:
        raise Unsupported
    name, index, root_text = m.group(1), int(m.group(2)), m.group(3)
    tool = _load_tool(home, name)
    if not 0 <= index < len(tool.history):
        raise Unsupported
    history = tool.history[index]
    if not history.retained_line_read or history.format != "jsonl" or history.timestamp == "file_mtime":
        raise Unsupported
    pair = _lexical_history(home, row, source, history)
    if pair is None:
        raise Unsupported
    root, path = pair
    if root.resolve() != root or str(root) != root_text or path.suffix != ".jsonl" or path.resolve() != path:
        raise Unsupported
    line = row["line"]
    if type(line) is not int or not 1 <= line <= MAX_LINES:
        raise Unsupported
    return tool, history, root, path, line


def _bounded_line(path, line):
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0))
    try:
        before = os.fstat(fd)
        if (not stat.S_ISREG(before.st_mode) or _stamp(before) != _stamp(path.stat())
                or path.resolve() != path):
            raise Unsupported
        data = bytearray()
        start = monotonic()
        found = False
        while len(data) < MAX_BYTES:
            if monotonic() - start > DEADLINE_SECONDS:
                raise Unsupported
            chunk = os.read(fd, min(4096, MAX_BYTES - len(data)))
            if not chunk:
                break
            data.extend(chunk)
            if data.count(b"\n") >= line:
                found = True
                break
        if (not found or monotonic() - start > DEADLINE_SECONDS
                or _stamp(before) != _stamp(os.fstat(fd)) or _stamp(before) != _stamp(path.stat())
                or path.resolve() != path):
            raise Unsupported
        raw_line = bytes(data).split(b"\n", line)[line - 1]
        if not raw_line or len(raw_line) > MAX_LINE_BYTES:
            raise Unsupported
        return raw_line, len(data), _stamp(before)
    finally:
        os.close(fd)


def _current_bucket(conn, cfg, source, app, process, metadata):
    overrides = {}
    for key, val in cfg.buckets.source_defaults.items():
        try:
            overrides[key] = normalize_bucket(val)
        except ValueError:
            continue
    return resolve_bucket(source, app, process, rules=load_bucket_rules(conn),
                          project=project_from_metadata_json(metadata), overrides=overrides)


def _bucket_permitted(conn, cfg, selected):
    grant, row, stored, *_ = selected
    effective = _current_bucket(conn, cfg, row["source"], stored["app_name"],
                                stored["process_name"], stored["metadata_json"])
    return effective == row["bucket"] and effective in grant.buckets


def _compare(conn, cfg, cleaning, selected, event):
    grant, row, stored, source, _, _ = selected
    if not accept_event("ai_tools", event, cleaning, cfg.privacy.url_deny_hosts):
        raise Unsupported
    event = dedup_events([event], time_window_minutes=cleaning.dedup_time_window_minutes)[0]
    flags = {name: bool(getattr(cfg.privacy, name)) for name in ("redact_emails", "redact_phones", "redact_tokens")}
    event = redact_event(event, privacy_flags=flags)
    raw = canonical_material_projection(event, source_id=source["id"], privacy_flags=flags)
    raw.bucket = _current_bucket(conn, cfg, raw.source, raw.app_name, raw.process_name, raw.metadata_json)
    if raw.bucket not in grant.buckets or raw.bucket != row["bucket"]:
        raise Unsupported
    if event.source_locator != source["locator"] or not _exact_replay_material(stored, raw, event):
        return False
    evidence_hash = hashlib.sha256(event.intent.encode()).hexdigest()
    return _verify_source_and_evidence(conn, raw, event, row["event_id"], evidence_hash) == row["evidence_id"]


def verify(home, evidence_id, instance_id, token, client):
    """Output only bounded status, no source text, locator or native authority."""
    result = {"status": "unknown", "producer_identity": "unknown", "native_revision": "unknown",
              "producer_generation": "unknown", "bytes_read": None}
    try:
        cfg, cleaning, policy = _policy(home)
        db = resolve_database_path(Path(cfg.app.db_path).expanduser()).resolve()
        stamp = _db_stamp(db)
        lock = db_lock_path(db)
        if lock.is_symlink() or not lock.is_file():
            return result
        with lock.open("rb") as guard:
            fcntl.flock(guard, fcntl.LOCK_SH | fcntl.LOCK_NB)
            with closing(_connect(db)) as conn:
                selection = _selection(conn, cfg, home, token, client, evidence_id, instance_id)
                if selection is None:
                    return result
                tool, history, root, path, line = _descriptor(home, selection[1], selection[3], selection[4])
                # Cross-check stored tool identity as recorded by the ordinary adapter.
                if json.loads(selection[2]["metadata_json"]).get("tool") != tool.id:
                    return result
                event = None
                unavailable = False
                try:
                    raw, n, source_stamp = _bounded_line(path, line)
                except (FileNotFoundError, PermissionError):
                    unavailable = True
                    n = 0
                if not unavailable:
                    record, unambiguous = _parse_observed_json(raw.decode("utf-8"), True)
                    if not isinstance(record, dict) or not unambiguous:
                        return result
                    record = _RoleObservedRecord(record, True) if has_bundled_role_schema(tool, history) else record
                    event, *_ = RecipeEngine()._evaluate_record(tool, history, record,
                                                                path.relative_to(root).as_posix(), root, path, line)
                matches = event is not None and _compare(conn, cfg, cleaning, selection, event)
            # Recheck fresh scope, exact retained projection, registrations, policy and source stamp.
            with closing(_connect(db)) as fresh:
                if (resolve_database_path(Path(cfg.app.db_path).expanduser()).resolve() != db
                        or _db_stamp(db) != stamp or selection != _selection(fresh, cfg, home, token, client, evidence_id, instance_id)
                        or _policy(home)[2] != policy
                        or _descriptor(home, selection[1], selection[3], selection[4]) != (tool, history, root, path, line)):
                    return result
                if unavailable:
                    result["status"] = "source_unavailable"
                else:
                    if (_stamp(path.stat()) != source_stamp or path.resolve() != path
                            or matches != (event is not None and _compare(fresh, cfg, cleaning, selection, event))):
                        return result
                    result["status"] = "observed_match_as_of" if matches else "retained_only"
                    result["observed_at"] = datetime.now(timezone.utc).isoformat()
                    result["bytes_read"] = n
    except (OSError, sqlite3.Error, ValueError, RuntimeError, TypeError, KeyError, RecursionError, AttributeError, OverflowError):
        pass
    return result


@click.command()
@click.argument("evidence")
@click.option("--source-instance", type=click.IntRange(min=1),
              help="Optional existing cursor registration ID. Omit to match one unambiguous registered source.")
@click.option("--client", required=True, help="Existing scoped client ID; token from PENPAL_TOKEN.")
@click.option("--confirm-owner", is_flag=True, help="Explicitly authorize one selected original locator read.")
def main(evidence, source_instance, client, confirm_owner):
    """Compare a retained evidence handle with one bounded original JSONL locator."""
    if not confirm_owner:
        raise click.ClickException("Explicit owner selection required (--confirm-owner).")
    if not re.fullmatch(r"evd_[1-9][0-9]{0,17}", evidence):
        raise click.ClickException("Expected a retained evidence handle, e.g. evd_123.")
    result = verify(Path.home().resolve(), int(evidence[4:]), source_instance, os.environ.get("PENPAL_TOKEN"), client)
    click.echo(json.dumps(result, separators=(",", ":")))
