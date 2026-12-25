"""Owner-local isolated eligibility of one selected native partition.

No owner enrollment, registration, cursor advance, migration, public tool or
capture. This is a bounded *as-of technical observation*, not producer identity,
historical material bonding, ordinary cursor coverage or write admission.
Counts describe the explicitly selected owner's source partition only; never
publish them through a client's scoped evidence API.
"""
from __future__ import annotations

from contextlib import closing
import fcntl
from fnmatch import fnmatchcase
import json
import os
import pwd
from pathlib import Path
import sqlite3
from time import monotonic

from penpal.capture.capture_control import source_writes_allowed
from penpal.foundation.sqlite_rules import is_blocked_sqlite
from penpal.sources.recipes.catalog import expand_vars_and_tilde
from penpal.sources.recipes.native_sql_fixture import _file_stamp
from penpal.sources.recipes.native_sql_observation import Scope, digest, ident, scan
from penpal.sources.recorded_relation_recorder import MAX_FIELD_BYTES, MAX_NODES, MAX_RAW_BYTES, _schema
from penpal.sources.verify_evidence import _connect, _db_stamp, _load_tool, _policy, Unsupported
from penpal.store.recorded_relation_owner import RecordingRefused
from penpal.utils.paths import db_lock_path, resolve_database_path

SOURCE_SECONDS = .5
PREFLIGHT_VM_OPS = 100_000
OBSERVATION_VM_OPS = 200_000


class _Refused(Exception):
    def __init__(self, status, reason):
        self.status = status
        self.reason = reason


def _deny(status, reason):
    raise _Refused(status, reason)


def _result(status="unknown", reason="selection_unavailable", counts=None):
    return {"status": status, "reason": reason, "selected_partition_counts": counts,
            "scope": "selected_owner_partition_as_of", "writer_admission": "not_proven",
            "producer_identity": "unknown", "producer_generation": "unknown",
            "ordinary_coverage": "unknown", "historical_linkage": "not_evaluated"}


def _columns(conn, table, key):
    t=conn.execute("SELECT type FROM sqlite_master WHERE name=?",(table,)).fetchone()
    cols=conn.execute("SELECT name,pk FROM pragma_table_info(?) LIMIT 33",(table,)).fetchall()
    if not t or t[0]!="table" or not 1<=len(cols)<=32 or [r[0] for r in cols if r[1]]!=[key]:
        _deny("unsupported","native_schema")
    return tuple(r[0] for r in cols)


def _indexed_lengths(conn, sql, params, index=None):
    # Exact selected native key or partition predicate is a required SEARCH.
    plan=conn.execute("EXPLAIN QUERY PLAN "+sql,params).fetchall()
    if not any("SEARCH" in r[3] and (index is None or index in r[3]) for r in plan):
        _deny("unsupported","native_index")
    return conn.execute(sql,params).fetchall()


def _partition_preflight(conn,manifest,projection,partition):
    """Before JSON parsing: bounded native scalar byte lengths, key-only seek.

    Unlike the existing full-container recorder's preflight, no global table
    count, census, source discovery, ORDER BY or unselected body inspection.
    """
    root=projection["partition_root"]
    root_columns=_columns(conn,root["table"],root["key"])
    if any(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(t,)).fetchone()
           for t in projection["exclusive_absent_tables"]):
        _deny("unsupported","competing_native_schema")
    fields=",".join(f"length(CAST({ident(c)} AS BLOB))" for c in root_columns)
    roots=_indexed_lengths(conn,f"SELECT {fields} FROM {ident(root['table'])} WHERE {ident(root['key'])}=? LIMIT 2",(partition,))
    if len(roots)!=1:
        _deny("unknown","partition_unavailable")
    remaining=MAX_NODES
    byte_budget=MAX_RAW_BYTES
    def account(sizes):
        nonlocal byte_budget
        for row in sizes:
            if any(n is not None and n>MAX_FIELD_BYTES for n in row):
                _deny("overbound","field_bytes")
            byte_budget-=sum(n or 0 for n in row)
            if byte_budget<0:
                _deny("overbound","partition_bytes")
    account(roots)
    for entity in manifest.entities:
        cols=_columns(conn,entity.table,entity.key)
        required={entity.key,entity.partition,entity.revision,*(f.column for f in entity.fields)}
        if entity.text_column:
            required.add(entity.text_column)
        if not required<=set(cols):
            _deny("unsupported","native_schema")
        index=ident(entity.partition_index)
        leading=conn.execute(f"PRAGMA index_info({index})").fetchall()
        if not leading or leading[0][2]!=entity.partition:
            _deny("unsupported","native_index")
        fields=",".join(f"length(CAST({ident(c)} AS BLOB))" for c in cols)
        sql=f"SELECT {fields} FROM {ident(entity.table)} INDEXED BY {index} WHERE {ident(entity.partition)}=? LIMIT ?"
        sizes=_indexed_lengths(conn,sql,(partition,remaining+1),entity.partition_index)
        if len(sizes)>remaining:
            _deny("overbound","partition_nodes")
        account(sizes)
        remaining-=len(sizes)
    return MAX_NODES-remaining


def _observe_source(path,operation):
    if not path.is_file() or path.resolve()!=path or is_blocked_sqlite(path)[0]:
        _deny("unknown","source_unavailable")
    wal=path.with_name(path.name+"-wal")
    if wal.exists() and not path.with_name(path.name+"-shm").is_file():
        _deny("unknown","source_unavailable")
    before=_file_stamp(path)
    deadline=monotonic()+SOURCE_SECONDS
    remaining=PREFLIGHT_VM_OPS
    def progress():
        nonlocal remaining
        remaining-=1000
        return int(remaining<=0 or monotonic()>=deadline)
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True,timeout=.05)) as conn:
        conn.row_factory=sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        version=conn.execute("PRAGMA data_version").fetchone()[0]
        conn.execute("BEGIN")
        technical=None
        try:
            conn.set_progress_handler(progress,1000)
            result=operation(conn,deadline,before)
            if monotonic()>=deadline:
                _deny("unknown","observation_budget")
        except _Refused as refusal:
            technical=refusal
        finally:
            conn.set_progress_handler(None,0)
            conn.rollback()
        if (conn.execute("PRAGMA data_version").fetchone()[0]!=version
                or _file_stamp(path)!=before or path.resolve()!=path):
            _deny("unknown","source_changed")
        if technical is not None:
            raise technical
    return result,before



def _read_partition(path,schema,partition):
    manifest,projection,pin,_,_=schema
    def observe(conn,deadline,before):
        count=_partition_preflight(conn,manifest,projection,partition)
        conn.set_progress_handler(None,0)
        left=deadline-monotonic()
        if left<=0:
            _deny("unknown","observation_budget")
        scope=Scope(digest(["eligibility-only",str(path),before[0][:2],pin]),
                    manifest.schema_id,partition,"eligibility-only")
        snapshot=scan(conn,manifest,scope,max_rows=MAX_NODES,vm_ops=OBSERVATION_VM_OPS,seconds=left)
        if snapshot is None or len(snapshot.rows)!=count or monotonic()>=deadline:
            _deny("unknown","declaration_unavailable")
        return {"native_nodes":count,"declared_edges":len(snapshot.edges),
                "material_projections":sum(r.projection_sha256 is not None for r in snapshot.rows)}
    return _observe_source(path,observe)


def _selected_registration(conn,material_id,cursor_id):
    sql="""SELECT id,type,locator,created_at,enabled FROM sources
           WHERE id=? AND length(CAST(locator AS BLOB))<=4096
           AND length(CAST(created_at AS BLOB))<=4096"""
    m,c=(conn.execute(sql,(key,)).fetchone() for key in (material_id,cursor_id))
    if not m or not c or m[0]==c[0] or m[1]!="ai_tools" or c[1]!=m[1] or m[4]!=1 or c[4]!=1:
        _deny("unknown","selection_unavailable")
    if conn.execute("""SELECT 1 FROM app_state WHERE key IN ('status','disabled_sources','sources_onboarded')
      AND (length(CAST(value AS BLOB))>65536 OR length(CAST(updated_at AS BLOB))>4096) LIMIT 1""").fetchone():
        _deny("unknown","selection_unavailable")
    state=conn.execute("""SELECT key,value,updated_at FROM app_state
      WHERE key IN ('status','disabled_sources','sources_onboarded')
      AND length(CAST(value AS BLOB))<=65536 AND length(CAST(updated_at AS BLOB))<=4096 ORDER BY key""").fetchall()
    values={r[0]:r[1] for r in state}
    disabled=json.loads(values.get("disabled_sources") or "[]")
    onboard=json.loads(values.get("sources_onboarded") or "{}")
    if (values.get("status")!="running" or type(disabled) is not list or any(type(v) is not str for v in disabled)
            or type(onboard) is not dict or not onboard.get("via") or not source_writes_allowed(m[1],conn=conn)):
        _deny("unknown","selection_unavailable")
    prior=conn.execute("""SELECT cursor,last_success,last_error FROM sync_cursors WHERE source_id=?
        AND length(CAST(cursor AS BLOB))<=65536 AND last_error IS NULL""",(cursor_id,)).fetchone()
    if not prior or not prior[0] or not prior[1]:
        _deny("unknown","selection_unavailable")
    return tuple(m),tuple(c),tuple(prior),tuple(tuple(r) for r in state)


def _descriptor(home,registration,schema):
    material,cursor,*_=registration
    return _descriptor_shape(home,material[2],cursor[2],schema)


def _descriptor_shape(home,material_locator,cursor_locator,schema):
    _,projection,_,tool,history=schema
    # A locally overridden or disabled packaged recipe is not this capability.
    _load_tool(home,tool.id)
    prefix=f"{projection['tool_id']}#{projection['history_index']}@"
    if not cursor_locator.startswith(prefix):
        _deny("unsupported","native_descriptor")
    path=Path(cursor_locator[len(prefix):])
    pattern=Path(expand_vars_and_tilde(history.glob,{"HOME":str(home)}))
    if (not history.glob.startswith("~/") or "**" in history.glob or not path.is_absolute()
            or str(path.parent)!=material_locator or not path.is_relative_to(home)
            or len(pattern.parts)!=len(path.parts)
            or not all(fnmatchcase(p,g) for p,g in zip(path.parts,pattern.parts,strict=True))):
        _deny("unsupported","native_descriptor")
    return path


def inspect_selected_partition(home,material_id,cursor_id,schema_id,partition):
    """Private owner-selected isolated API; no command/host registration.

    IDs are caller-selected internal registrations, not discover/enumerate
    results. This interface does not take an MCP grant, and its native counts
    must not be repurposed for grant-facing publication.
    """
    if (os.environ.get("PENPAL_ISOLATED")!="1" or not isinstance(home,Path)
            or home!=Path.home().resolve() or type(material_id) is not int or type(cursor_id) is not int
            or not 1<=material_id<=2**63-1 or not 1<=cursor_id<=2**63-1
            or type(partition) is not str or not 1<=len(partition.encode("utf-8",errors="surrogatepass"))<=4096
            or any(0xD800<=ord(c)<=0xDFFF for c in partition)):
        return _result()
    try:
        # This is an isolated proof interface, not a real installed-owner
        # action. Refuse account-home descendants before even reading config.
        real_home=Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()
        if home.is_relative_to(real_home):
            return _result()
        cfg,_,policy=_policy(home)
        db=resolve_database_path(Path(cfg.app.db_path).expanduser()).resolve()
        stamp=_db_stamp(db)
        lock=db_lock_path(db)
        if lock.is_symlink() or not lock.is_file():
            return _result()
        with lock.open("rb") as guard:
            fcntl.flock(guard,fcntl.LOCK_SH|fcntl.LOCK_NB)
            with closing(_connect(db)) as conn:
                selected=_selected_registration(conn,material_id,cursor_id)
                try:
                    schema=_schema(schema_id)
                except (ValueError,OSError,RecordingRefused):
                    _deny("unsupported","native_capability")
                path=_descriptor(home,selected,schema)
            try:
                counts,source_stamp=_read_partition(path,schema,partition)
            except _Refused as refusal:
                # Negative technical outcomes may still reflect an obsolete
                # selection. Revalidate before returning status, never counts.
                counts=None;source_stamp=None
                technical=refusal
            else:
                technical=None
            with closing(_connect(db)) as conn:
                if _selected_registration(conn,material_id,cursor_id)!=selected:
                    return _result()
            # A catalog override or disable marker can change independently
            # of config/cleaning bytes during source observation.
            if _descriptor(home,selected,schema)!=path:
                return _result()
            fresh_cfg,_,fresh_policy=_policy(home)
            if (fresh_policy!=policy or _db_stamp(db)!=stamp
                    or resolve_database_path(Path(fresh_cfg.app.db_path).expanduser()).resolve()!=db):
                return _result()
            if technical is not None:
                return _result(technical.status,technical.reason)
            if _file_stamp(path)!=source_stamp or path.resolve()!=path:
                return _result("unknown","source_changed")
            return _result("eligible","bounded_declaration_as_of",counts)
    except _Refused as refusal:
        return _result(refusal.status,refusal.reason)
    except Unsupported:
        return _result()
    except (KeyError,OSError,sqlite3.Error,RuntimeError,ValueError,TypeError):
        return _result()
