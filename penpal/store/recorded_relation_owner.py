"""Unregistered recorded-declaration storage and ownership fence.

Private candidate only. No migration registry, scheduler or MCP activation.
An owner-local integration must supply a managed restore lineage before enabling
an actual installation. Python API privacy is not a sandbox.
"""
from __future__ import annotations

import os
import sqlite3
from dataclasses import dataclass
from penpal.store.native_relations import digest


class RecordingRefused(RuntimeError):
    """No admitted immutable capture or ordinary writer owns this scope."""


@dataclass(frozen=True)
class RecordingTicket:
    enrollment: str
    material_id: int
    cursor_id: int


@dataclass(frozen=True)
class OrdinaryRouteStamp:
    """Transient actual cursor admission at source read, not source identity."""
    enrollment: str
    generation: int
    cursor_id: int
    prior_cursor: tuple | None
    cursor_registration: tuple
    material_registration: tuple | None


def namespace(source: str, locator: str) -> str:
    """Local non-content refusal key; not a native producer identity."""
    return digest([source,locator])


def _schema_digest(conn):
    return digest([tuple(r) for r in conn.execute(
        "SELECT type,name,tbl_name,sql FROM sqlite_master WHERE name GLOB 'recorded_*' ORDER BY name")])


def installed(conn: sqlite3.Connection) -> bool:
    present=conn.execute("SELECT 1 FROM sqlite_master WHERE name GLOB 'recorded_*' LIMIT 1").fetchone()
    if not present:
        return False
    try:
        row=conn.execute("SELECT definition FROM recorded_schema_seal WHERE singleton=1").fetchone()
    except sqlite3.Error as exc:
        raise RecordingRefused("incomplete recorded schema") from exc
    if row is None or row[0]!=_schema_digest(conn):
        raise RecordingRefused("recorded schema seal mismatch")
    # Earlier private staged candidate versions were never published and
    # require managed rollback/reprepare, not an implicit schema upgrade.
    state_columns={r[1]:r[3] for r in conn.execute("PRAGMA table_info(recorded_cohort_state)")}
    if (not {"mode","partition_namespace","evidence_namespace","route_generation"}<={r[1] for r in conn.execute("PRAGMA table_info(recorded_owner)")}
            or not all(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(name,)).fetchone()
                       for name in ('recorded_cohort_state','recorded_named_entity'))
            or any(state_columns.get(name)!=0 for name in ("cursor_row","watermark"))):
        raise RecordingRefused("incompatible recorded candidate schema")
    return True


def install_candidate(conn: sqlite3.Connection) -> None:
    """Compatibility isolated proof installation, not schema-version migration."""
    if os.environ.get("PENPAL_ISOLATED") != "1" or conn.in_transaction or installed(conn):
        raise RecordingRefused("candidate schema unavailable")
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        create_candidate_schema(conn)


def create_candidate_schema(conn: sqlite3.Connection) -> None:
    """Migration body, caller owns the transaction and optional version stamp."""
    if os.environ.get("PENPAL_ISOLATED")!="1" or not conn.in_transaction or installed(conn):
        raise RecordingRefused("candidate schema unavailable")
    statements = (
        "CREATE TABLE recorded_lifetime(id INTEGER PRIMARY KEY, nonce TEXT NOT NULL UNIQUE)",
        """CREATE TABLE recorded_owner(
          enrollment TEXT PRIMARY KEY, source TEXT NOT NULL, material_locator TEXT NOT NULL,
          cursor_locator TEXT NOT NULL, material_id INTEGER NOT NULL, cursor_id INTEGER NOT NULL,
          material_life TEXT NOT NULL, cursor_life TEXT NOT NULL, descriptor TEXT NOT NULL,
          manifest TEXT NOT NULL, partition TEXT NOT NULL, policy TEXT NOT NULL,
          epoch TEXT NOT NULL, active INTEGER NOT NULL, head INTEGER NOT NULL DEFAULT 0,
          material_namespace TEXT NOT NULL UNIQUE, cursor_namespace TEXT NOT NULL UNIQUE,
          mode TEXT NOT NULL DEFAULT 'whole', partition_namespace TEXT NOT NULL DEFAULT '',
          evidence_namespace TEXT NOT NULL DEFAULT '',route_generation INTEGER NOT NULL DEFAULT 0)""",
        "CREATE INDEX recorded_owner_cursor_id ON recorded_owner(cursor_id)",
        "CREATE TABLE recorded_cohort_state(enrollment TEXT PRIMARY KEY,census TEXT NOT NULL,cursor_row TEXT,watermark INTEGER,CHECK((cursor_row IS NULL)=(watermark IS NULL)))",
        "CREATE TABLE recorded_schema_seal(singleton INTEGER PRIMARY KEY CHECK(singleton=1),definition TEXT NOT NULL)",
        "CREATE TABLE recorded_stage_authority(singleton INTEGER PRIMARY KEY CHECK(singleton=1),external_epoch TEXT NOT NULL,lineage_namespace TEXT NOT NULL)",
        """CREATE TABLE recorded_receipt(enrollment TEXT NOT NULL, seq INTEGER NOT NULL,
          prior TEXT, receipt_id TEXT NOT NULL UNIQUE, snapshot TEXT NOT NULL,
          PRIMARY KEY(enrollment,seq))""",
        """CREATE TABLE recorded_node(enrollment TEXT NOT NULL, node TEXT NOT NULL,
          entity TEXT NOT NULL, revision TEXT NOT NULL, projection TEXT, first_seq INTEGER NOT NULL, stamp TEXT NOT NULL,
          PRIMARY KEY(enrollment,node))""",
        """CREATE TABLE recorded_edge(enrollment TEXT NOT NULL, child TEXT NOT NULL,
          parent TEXT NOT NULL, kind TEXT NOT NULL, first_seq INTEGER NOT NULL, stamp TEXT NOT NULL,
          PRIMARY KEY(enrollment,child,parent,kind))""",
        "CREATE INDEX recorded_edge_parent ON recorded_edge(enrollment,parent,child,kind)",
        """CREATE TABLE recorded_binding(enrollment TEXT NOT NULL, node TEXT NOT NULL,
          event_id INTEGER NOT NULL, evidence_id INTEGER NOT NULL, bucket TEXT NOT NULL,
          proof TEXT NOT NULL, ordinal INTEGER NOT NULL, first_seq INTEGER NOT NULL, stamp TEXT NOT NULL,
          PRIMARY KEY(enrollment,node), UNIQUE(evidence_id), UNIQUE(event_id))""",
        """CREATE TABLE recorded_named_entity(enrollment TEXT NOT NULL,event_id INTEGER PRIMARY KEY,
          evidence_id INTEGER NOT NULL UNIQUE,bucket TEXT NOT NULL,proof TEXT NOT NULL,metadata_digest TEXT NOT NULL,
          generation INTEGER NOT NULL,payload TEXT CHECK(payload IS NULL OR length(CAST(payload AS BLOB))<=2048))""",
        "CREATE INDEX recorded_named_entity_owner ON recorded_named_entity(enrollment)",
        "INSERT INTO recorded_lifetime SELECT id,lower(hex(randomblob(16))) FROM sources",
    )
    for statement in statements:
        conn.execute(statement)
    # Registration churn invalidates authority, but does not silently
    # release the stable ordinary-writer refusal namespace.
    def retire(ref: str) -> str:
        return purge_sql(f"SELECT enrollment FROM recorded_owner WHERE material_id={ref}.id OR cursor_id={ref}.id")
    conn.execute(f"""CREATE TRIGGER recorded_source_delete BEFORE DELETE ON sources BEGIN
      {retire('OLD')} DELETE FROM recorded_lifetime WHERE id=OLD.id; END""")
    conn.execute(f"""CREATE TRIGGER recorded_source_insert AFTER INSERT ON sources BEGIN
      {retire('NEW')} INSERT OR REPLACE INTO recorded_lifetime VALUES(NEW.id,lower(hex(randomblob(16)))); END""")
    fields = ("id", "type", "locator", "created_at", "enabled")
    changed = " OR ".join(f"NEW.{f} IS NOT OLD.{f}" for f in fields)
    conn.execute(f"""CREATE TRIGGER recorded_source_change AFTER UPDATE OF {','.join(fields)} ON sources
        WHEN {changed} BEGIN {retire('OLD')} {retire('NEW')}
        DELETE FROM recorded_lifetime WHERE id=OLD.id;
        INSERT OR REPLACE INTO recorded_lifetime VALUES(NEW.id,lower(hex(randomblob(16)))); END""")
    # Scope-affecting changes withdraw captured graph eligibility. Original
    # availability and derived named-entity metadata are not authority.
    for table, key, fields in (
        ("raw_events", "event_id", ("id","source","source_id","bucket","external_id","content_hash",
                                    "content_text","metadata_json","provenance_observation_json","event_type","ts_start","kind")),
        ("evidence", "evidence_id", ("id","event_id","locator","content_hash","offset_or_line")),
    ):
        for op, ref in (("DELETE","OLD"), ("INSERT","NEW"), ("UPDATE","OLD")):
            when = ""
            update = ""
            if op == "UPDATE":
                update = " OF " + ",".join(fields)
                when = " WHEN " + " OR ".join(f"NEW.{f} IS NOT OLD.{f}" for f in fields)
            conn.execute(f"""CREATE TRIGGER recorded_{key}_{op.lower()} AFTER {op}{update} ON {table}{when}
                BEGIN {purge_sql(f"SELECT enrollment FROM recorded_binding WHERE {key}={ref}.id")}
                    DELETE FROM recorded_named_entity WHERE {key}={ref}.id; END""")
    for op in ("INSERT","UPDATE","DELETE"):
        conn.execute(f"""CREATE TRIGGER recorded_policy_{op.lower()} AFTER {op} ON policies
            BEGIN {purge_sql("SELECT enrollment FROM recorded_owner")} END""")
        condition = {"INSERT":"NEW.key='disabled_sources'", "DELETE":"OLD.key='disabled_sources'",
                     "UPDATE":"OLD.key='disabled_sources' OR NEW.key='disabled_sources'"}[op]
        conn.execute(f"""CREATE TRIGGER recorded_switch_{op.lower()} AFTER {op} ON app_state
            WHEN {condition} BEGIN {purge_sql("SELECT enrollment FROM recorded_owner")} END""")

    conn.execute("INSERT INTO recorded_schema_seal VALUES(1,?)",(_schema_digest(conn),))


def purge_sql(selection: str) -> str:
    """Trusted internal SQL selector; delete all graph details before bindings.
    Retain only local refusal hashes, registration ids/lifetimes, source type,
    non-content enrollment id and inactive state. No native partition/descriptor.
    """
    tables=("recorded_receipt","recorded_node","recorded_edge","recorded_cohort_state","recorded_named_entity")
    return "".join(f"DELETE FROM {t} WHERE enrollment IN ({selection});" for t in tables)+f"""
      UPDATE recorded_owner SET active=0,head=0,route_generation=route_generation+1,material_locator='',cursor_locator='',
        descriptor='',manifest='',partition='',policy='',epoch='' WHERE enrollment IN ({selection});
      DELETE FROM recorded_binding WHERE enrollment IN ({selection});"""


def _compatible_lifecycle(conn):
    # Unversioned isolated graph fixtures are not compatible-v2 profiles.
    from penpal.store.recorded_lifecycle import _actual_profile
    try:return _actual_profile(conn)
    except sqlite3.Error:return False


def retire_passive_observer(conn,enrollment):
    """Lifecycle tombstone: exact selected passive row, shared purge contract."""
    if not conn.in_transaction or not _compatible_lifecycle(conn):
        raise RecordingRefused("compatible lifecycle transaction required")
    owner=conn.execute("SELECT mode FROM recorded_owner WHERE enrollment=?",(enrollment,)).fetchone()
    if not owner or owner[0]!="observing":return
    # Same SQL body as existing source/forget/policy triggers, with one bound
    # enrollment per statement. No executescript (would commit caller txn).
    for statement in purge_sql("SELECT enrollment FROM recorded_owner WHERE enrollment=?").split(";"):
        if statement.strip():conn.execute(statement,(enrollment,))
    conn.execute("UPDATE recorded_owner SET mode='observer_released' WHERE enrollment=?",(enrollment,))


def guard_material(conn: sqlite3.Connection, source: str, locator: str,
                   ticket: RecordingTicket | None = None, partition_ref=None, evidence_locator=None, external_id=None, ordinary_stamp=None) -> None:
    """Called inside the actual owning material transaction before canonical writes."""
    if not conn.in_transaction:
        raise RecordingRefused("owner fence requires writer transaction")
    if not installed(conn):
        if ticket is not None:
            raise RecordingRefused("candidate schema unavailable")
        return
    if _compatible_lifecycle(conn):
        if ticket is not None:raise RecordingRefused("compatible lifecycle never owns material")
        return
    row = conn.execute("""SELECT enrollment,material_id,cursor_id,active,mode,partition_namespace,manifest,evidence_namespace,route_generation,cursor_namespace FROM recorded_owner
                          WHERE material_namespace=?""", (namespace(source,locator),)).fetchone()
    if row is None:
        if ticket is not None:
            raise RecordingRefused("recording not admitted")
        return
    enrollment,material_id,cursor_id,active,mode,part_namespace,manifest,evidence_namespace,generation,cursor_namespace=tuple(row)
    if mode in ("pending","cancelled","observing","observer_released"):
        if ticket is not None:
            raise RecordingRefused("cohort not selected")
        return
    if mode=="released":
        if ticket is not None:
            raise RecordingRefused("released recording ticket")
        if not evidence_locator:
            raise RecordingRefused("released source path ambiguous")
        if digest(["native-evidence-file",evidence_locator])==evidence_namespace:
            _check_ordinary_stamp(conn,ordinary_stamp,enrollment,generation,cursor_namespace,material_namespace=namespace(source,locator))
        return
    if mode=="cohort":
        if (partition_ref is None or partition_ref.material_locator!=locator
                or partition_ref.evidence_locator!=evidence_locator
                or digest(["native-evidence-file",evidence_locator])!=evidence_namespace
                or f"{partition_ref.partition}:{partition_ref.native_id}"!=external_id
                or (active and partition_ref.manifest!=manifest)):
            raise RecordingRefused("unqualified partition on owned source")
        selected=digest(["native-partition",partition_ref.partition])==part_namespace
        if not selected:
            if ticket is not None:
                raise RecordingRefused("not selected cohort")
            return
    if ticket is None or (enrollment,material_id,cursor_id,active)!=(ticket.enrollment,ticket.material_id,ticket.cursor_id,1):
        raise RecordingRefused("ordinary material owner unavailable")


def _cursor_tuple(conn,source_id):
    row=conn.execute("SELECT cursor,last_success,last_error FROM sync_cursors WHERE source_id=?",(source_id,)).fetchone()
    return tuple(row) if row else None


def _route_registration(conn,source_id):
    row=conn.execute("""SELECT s.id,s.type,s.locator,s.enabled,l.nonce FROM sources s
        JOIN recorded_lifetime l ON l.id=s.id WHERE s.id=?""",(source_id,)).fetchone()
    return tuple(row) if row else None


def ordinary_admission(conn,source_id,material_locator=None):
    """Read exact prior cursor, current dual lifetimes and released generation."""
    current=_route_registration(conn,source_id)
    prior=_cursor_tuple(conn,source_id)
    if current is None or not installed(conn):
        return prior,None
    if _compatible_lifecycle(conn):return prior,None
    row=conn.execute("SELECT enrollment,route_generation,mode,material_namespace FROM recorded_owner WHERE cursor_namespace=?",
                     (namespace(current[1],current[2]),)).fetchone()
    if row is None:
        return prior,None
    material=None
    if material_locator is not None:
        m=conn.execute("SELECT id FROM sources WHERE type=? AND locator=?",(current[1],material_locator)).fetchone()
        if m is not None:
            material=_route_registration(conn,m[0])
    if row[2]=="released" and (current[3]!=1 or material is None or material[3]!=1
            or namespace(material[1],material[2])!=row[3]):
        raise RecordingRefused("released material registration unavailable")
    return prior,OrdinaryRouteStamp(row[0],row[1],source_id,prior,current,material)


def _check_ordinary_stamp(conn,stamp,enrollment,generation,cursor_namespace,source_id=None,material_namespace=None):
    if stamp is None or stamp.enrollment!=enrollment or stamp.generation!=generation:
        raise RecordingRefused("released ordinary route stamp stale")
    if source_id is not None and stamp.cursor_id!=source_id:
        raise RecordingRefused("released cursor scope mismatch")
    registration=_route_registration(conn,stamp.cursor_id)
    if (not registration or registration!=stamp.cursor_registration or registration[3]!=1
            or namespace(registration[1],registration[2])!=cursor_namespace
            or _cursor_tuple(conn,stamp.cursor_id)!=stamp.prior_cursor):
        raise RecordingRefused("released ordinary cursor lifetime or state changed")
    m=stamp.material_registration
    if (m is None or _route_registration(conn,m[0])!=m or m[3]!=1
            or (material_namespace is not None and namespace(m[1],m[2])!=material_namespace)):
        raise RecordingRefused("released ordinary material lifetime changed")


def guard_cursor(conn: sqlite3.Connection, source_id: int, ordinary_stamp=None) -> None:
    """No ordinary cursor advance after takeover; released route needs generation+CAS."""
    if not conn.in_transaction:
        raise RecordingRefused("cursor fence requires writer transaction")
    if installed(conn):
        if _compatible_lifecycle(conn):return
        current=conn.execute("SELECT type,locator FROM sources WHERE id=?",(source_id,)).fetchone()
        row=conn.execute("SELECT enrollment,route_generation,mode,cursor_namespace,material_namespace FROM recorded_owner WHERE cursor_namespace=?",
                         (namespace(*current),)).fetchone() if current else None
        if row is None:
            row=conn.execute("SELECT enrollment,route_generation,mode,cursor_namespace,material_namespace FROM recorded_owner WHERE cursor_id=? LIMIT 1",(source_id,)).fetchone()
        if row is None or row[2] in ("pending","cancelled","observing","observer_released"):
            return
        if row[2]=="released":
            _check_ordinary_stamp(conn,ordinary_stamp,row[0],row[1],row[3],source_id,material_namespace=row[4])
            return
        raise RecordingRefused("ordinary cursor owner unavailable")
