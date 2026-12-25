"""Private owner-qualified additive recorder candidate; never invoked by normal capture.

The injected restore-lineage owner is currently available only in disposable
isolated execution. An installed-source enrollment service and managed restore
integration do not exist yet. Recorded declarations are historical navigation,
not native identity, author, event membership, current state, or task outcome.
"""
from __future__ import annotations

from contextlib import closing
from dataclasses import asdict
import hashlib
import json
import os
from pathlib import Path
import sqlite3
from time import monotonic
from uuid import uuid4

from penpal.capture.capture_control import source_writes_allowed
from penpal.config import Config
from penpal.sources.cleaning.config import load_cleaning_config
from penpal.sources.cleaning.dedup import dedup_events
from penpal.sources.recipes.catalog import load_catalog
from penpal.sources.recipes.engine import RecipeEngine
from penpal.sources.recipes.native_sql_fixture import _package, _projection_fingerprint, _file_stamp
from penpal.sources.recipes.native_sql_observation import Scope, ident, scan
from penpal.sources.registry import accept_event
from penpal.sources.sink import persist_semantic_event_material_receipt
from penpal.store.db import database_authority_stamp
from penpal.store.native_relations import RelationMaterial, _current_material, material_digest, digest
from penpal.store.recorded_relation_owner import RecordingRefused, RecordingTicket, namespace
from penpal.store.recorded_stage import require_private_connection

MAX_NODES = 256
MAX_RAW_BYTES = 2 * 1024 * 1024
MAX_FIELD_BYTES = 65536


def _policy(conn,*,read_only=False):
    if read_only:
        from penpal.utils.paths import read_only_data_dir_resolution
        with read_only_data_dir_resolution():
            config=Config.load(rewrite_legacy=False)
    else:
        config=Config.load()
    # Bounded policy payload; no admission if a policy cannot be represented.
    fields=("scope_type","scope_value","mode","config_json","created_at","updated_at")
    if conn.execute("SELECT count(*) FROM (SELECT 1 FROM policies LIMIT 129)").fetchone()[0]>128:
        raise RecordingRefused("policy count bound exceeded")
    if conn.execute("SELECT 1 FROM policies WHERE "+" OR ".join(f"length(CAST({f} AS BLOB))>65536" for f in fields)+" LIMIT 1").fetchone():
        raise RecordingRefused("policy field bound exceeded")
    rows = conn.execute("SELECT * FROM policies ORDER BY id LIMIT 129").fetchall()
    if len(rows)>128:
        raise RecordingRefused("policy bound exceeded")
    if read_only:
        with read_only_data_dir_resolution():cleaning=load_cleaning_config()
    else:cleaning=load_cleaning_config()
    return digest([config.privacy.model_dump(mode="json"), config.buckets.model_dump(mode="json"),
                   asdict(cleaning), [tuple(r) for r in rows]])


def _registration(conn, sid):
    row = conn.execute("""SELECT s.id,s.type,s.locator,l.nonce FROM sources s
        JOIN recorded_lifetime l ON l.id=s.id WHERE s.id=? AND s.enabled=1""",(sid,)).fetchone()
    return tuple(row) if row else None


def _cursor_empty(conn, sid):
    return conn.execute("SELECT 1 FROM sync_cursors WHERE source_id=?",(sid,)).fetchone() is None


def _schema(schema_id):
    manifest, projection, pin = _package(schema_id)
    index = projection["history_index"]
    tool = next((t for t in load_catalog() if t.id == projection["tool_id"]), None)
    if (tool is None or tool.user_recipe or not tool.enabled or not tool.readable
            or not 0 <= index < len(tool.history)):
        raise RecordingRefused("manifest not qualified")
    history = tool.history[index]
    if history.format != "sqlite" or _projection_fingerprint(history) != projection["query_fingerprint"]:
        raise RecordingRefused("manifest projection changed")
    return manifest, projection, pin, tool, history


def _preflight(conn, manifest, projection, partition):
    # This first slice admits one entire tiny source container: the bounded
    # global row existence count is only to prove no unobserved other partition.
    root = projection["partition_root"]
    table, key = ident(root["table"]), ident(root["key"])
    root_type=conn.execute("SELECT type FROM sqlite_master WHERE name=?",(root["table"],)).fetchone()
    root_cols=conn.execute("SELECT name,pk FROM pragma_table_info(?) LIMIT 33",(root["table"],)).fetchall()
    if not root_type or root_type[0]!="table" or not 1<=len(root_cols)<=32 or [r[0] for r in root_cols if r[1]]!=[root["key"]]:
        raise RecordingRefused("unqualified partition root")
    partitions=(partition,) if isinstance(partition,str) else tuple(partition)
    if not 1<=len(partitions)<=8:
        raise RecordingRefused("partition bound exceeded")
    roots = conn.execute(f"SELECT CASE WHEN length(CAST({key} AS BLOB))<=4096 THEN {key} END FROM {table} LIMIT ?",(len(partitions)+1,)).fetchall()
    if len(roots)!=len(partitions) or {r[0] for r in roots}!=set(partitions):
        raise RecordingRefused("not exclusive bounded partition")
    root_rows=conn.execute("SELECT "+",".join(f"length(CAST({ident(c[0])} AS BLOB))" for c in root_cols)+f" FROM {table} LIMIT ?",(len(partitions)+1,)).fetchall()
    root_sizes=[n for row in root_rows for n in row]
    if any(n is not None and n>MAX_FIELD_BYTES for n in root_sizes):
        raise RecordingRefused("root field bound")
    if any(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(t,)).fetchone()
           for t in projection["exclusive_absent_tables"]):
        raise RecordingRefused("competing native schema")
    remaining, byte_budget = MAX_NODES, MAX_RAW_BYTES-sum(n or 0 for n in root_sizes)
    # Bound all source record bytes BEFORE JSON extraction or sorting. The
    # manifest's exact SQL index must have the declared partition leading key.
    for entity in manifest.entities:
        table, index, part = ident(entity.table), ident(entity.partition_index), ident(entity.partition)
        native_type=conn.execute("SELECT type FROM sqlite_master WHERE name=?",(entity.table,)).fetchone()
        columns=conn.execute("SELECT name,pk FROM pragma_table_info(?) LIMIT 33",(entity.table,)).fetchall()
        if (not native_type or native_type[0]!="table" or not 1<=len(columns)<=32
                or [r[0] for r in columns if r[1]]!=[entity.key]):
            raise RecordingRefused("unqualified native entity")
        cols = conn.execute(f"PRAGMA index_info({index})").fetchall()
        if not cols or cols[0][2] != entity.partition:
            raise RecordingRefused("missing partition index")
        total = conn.execute(f"SELECT count(*) FROM (SELECT 1 FROM {table} LIMIT ?)",(remaining+1,)).fetchone()[0]
        fields = {entity.key, entity.partition, entity.revision, *(f.column for f in entity.fields)}
        if entity.text_column:
            fields.add(entity.text_column)
        if not fields<={r[0] for r in columns}:
            raise RecordingRefused("native fields unavailable")
        # Include all native scalar columns, including ordinary projection's
        # ordering fields, without fetching any unprojected body into Python.
        projection_sql = ",".join(f"length(CAST({ident(f)} AS BLOB))" for f,_ in columns)
        q = f"SELECT {projection_sql} FROM {table} INDEXED BY {index} WHERE {part}=? LIMIT ?"
        sizes=[]
        for native_partition in partitions:
            args=(native_partition,remaining-len(sizes)+1)
            if args[1]<=0 or not any("SEARCH" in r[3] and entity.partition_index in r[3]
                   for r in conn.execute("EXPLAIN QUERY PLAN "+q,args)):
                raise RecordingRefused("nonindexed or oversized partition")
            sizes.extend(conn.execute(q,args).fetchall())
        if total != len(sizes) or total > remaining:
            raise RecordingRefused("partial or oversized partition")
        remaining -= total
        for row in sizes:
            if any(n is not None and n > MAX_FIELD_BYTES for n in row):
                raise RecordingRefused("oversized record")
            byte_budget -= sum(n or 0 for n in row)
        if byte_budget < 0:
            raise RecordingRefused("source byte cap")


def _observe(path, schema, partition, enrollment):
    manifest, projection, pin, tool, history = schema
    before = _file_stamp(path)
    scope = Scope(digest([str(path),before[0][:2],pin]),manifest.schema_id,partition,enrollment)
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True,timeout=.1)) as src:
        src.row_factory = sqlite3.Row
        src.execute("PRAGMA query_only=ON")
        version = src.execute("PRAGMA data_version").fetchone()[0]
        src.execute("BEGIN")
        deadline, remaining = monotonic()+.5, 300000
        def progress():
            nonlocal remaining
            remaining -= 1000
            return int(remaining<=0 or monotonic()>=deadline)
        src.set_progress_handler(progress,1000)
        try:
            _preflight(src,manifest,projection,partition)
            # Qualified tiny entire source; ordinary query is safe only after
            # all structural rows and raw JSON columns have been bounded.
            sql = history.query.strip().rstrip(";")
            rows = [dict(r) for r in src.execute(f"SELECT * FROM ({sql}) q ORDER BY q.created_at LIMIT ?",(MAX_NODES+1,))]
            if len(rows)>MAX_NODES or any(
                    len(v.encode())>MAX_FIELD_BYTES for r in rows for v in r.values() if isinstance(v,str)):
                raise RecordingRefused("material bound exceeded")
            # Strictly increasing watermark: no ties or interposed ordinals
            # admitted in this first append contract.
            times = [r["created_at"] for r in rows]
            if any(type(t) is not int for t in times) or any(a>=b for a,b in zip(times,times[1:])):
                raise RecordingRefused("ambiguous ordinary material order")
            if monotonic()>=deadline:
                raise RecordingRefused("observation deadline")
            snap = scan(src,manifest,scope,max_rows=MAX_NODES,seconds=max(.001,deadline-monotonic()))
            if snap is None:
                raise RecordingRefused("structural observation unavailable")
        finally:
            src.set_progress_handler(None,0)
            src.rollback()
        if src.execute("PRAGMA data_version").fetchone()[0]!=version or _file_stamp(path)!=before:
            raise RecordingRefused("source observation changed")
    allowed = {n.key.native_id:n for n in snap.rows if n.key.entity==projection["text_entity"] and n.projection_sha256}
    events = []
    cleaning = load_cleaning_config()
    deny = Config.load().privacy.url_deny_hosts
    for ordinal,row in enumerate(rows,1):
        node = allowed.pop(row["message_id"],None)
        if node is None:
            raise RecordingRefused("unbound ordinary material")
        owners = [edge.parent for edge in snap.edges if edge.child==node.key and edge.relation_type==projection["owner_relation"]]
        owner = next((n for n in snap.rows if len(owners)==1 and n.key==owners[0]),None)
        event, recognized, failed, content = RecipeEngine()._evaluate_record(tool,history,row,path.name,path.parent,path,ordinal)
        if (event is None or not recognized or failed or not content or owner is None
                or event.actor!=dict(owner.fields).get(projection["role_field"])
                or event.external_id!=f"{partition}:{node.key.native_id}"
                or hashlib.sha256(event.intent.encode()).hexdigest()!=node.projection_sha256
                or not accept_event("ai_tools",event,cleaning,deny)):
            raise RecordingRefused("ordinary normalization mismatch")
        events.append((node.key,event))
    if allowed or not events:
        raise RecordingRefused("incomplete material")
    if len(dedup_events([e for _,e in events],time_window_minutes=cleaning.dedup_time_window_minutes))!=len(events):
        raise RecordingRefused("ordinary L4 material merged")
    return snap, events, before


class Recorder:
    """Private mechanism. Real owner acquisition is deliberately not reachable."""
    def __init__(self, lineage):
        if os.environ.get("PENPAL_ISOLATED")!="1":
            raise RecordingRefused("installed admission not implemented")
        self.lineage = lineage
        self.destination = database_authority_stamp()

    def _connect(self):
        conn=sqlite3.connect(self.destination[0].as_uri()+"?mode=rw",uri=True,timeout=.1)
        conn.row_factory=sqlite3.Row
        database_authority_stamp(conn,expected=self.destination)
        try:
            require_private_connection(conn,self.lineage)
        except BaseException:
            conn.close()
            raise
        return conn

    def adopt(self, material_id, cursor_id, schema_id, partition):
        """Explicit caller chooses both real registrations; no automatic enrollment."""
        with self.lineage.locked(), closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            require_private_connection(conn,self.lineage)
            epoch=self.lineage.read()
            material,cursor=_registration(conn,material_id),_registration(conn,cursor_id)
            if not epoch or not material or not cursor or material_id==cursor_id:
                raise RecordingRefused("missing dual registration or lineage")
            schema=_schema(schema_id)
            _, projection, pin, _, _=schema
            prefix=f"{projection['tool_id']}#{projection['history_index']}@"
            if material[1]!="ai_tools" or cursor[1]!="ai_tools" or not cursor[2].startswith(prefix):
                raise RecordingRefused("incompatible registration")
            path=Path(cursor[2][len(prefix):])
            if not path.is_file() or path.resolve()!=path or str(path.parent)!=material[2]:
                raise RecordingRefused("ambiguous source descriptor")
            # Narrow fresh container: conservative exact-type prefix lookup
            # (unique(type,locator)), max three rows. No mixed-container parity.
            potential=conn.execute("SELECT id FROM sources WHERE type=? LIMIT 3",("ai_tools",)).fetchall()
            if {r[0] for r in potential}!={material_id,cursor_id}:
                raise RecordingRefused("ambiguous capture domain")
            if (not source_writes_allowed("ai_tools",conn=conn) or not _cursor_empty(conn,cursor_id)
                    or conn.execute("SELECT 1 FROM raw_events WHERE source=? LIMIT 1",("ai_tools",)).fetchone()):
                raise RecordingRefused("existing ordinary material or cursor")
            policy=_policy(conn)
            enrollment=uuid4().hex
            _, _, stamp=_observe(path,schema,partition,enrollment)
            if _policy(conn)!=policy or self.lineage.read()!=epoch or _file_stamp(path)!=stamp:
                raise RecordingRefused("admission observation changed")
            descriptor=json.dumps([str(path),*stamp[0][:2],schema_id])
            conn.execute("""INSERT INTO recorded_owner VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,1,0,?, ?,'whole','',?,0)""",
                (enrollment,"ai_tools",material[2],cursor[2],material_id,cursor_id,material[3],cursor[3],
                 descriptor,pin,partition,policy,epoch,namespace("ai_tools",material[2]),namespace("ai_tools",cursor[2]),digest(["native-evidence-file",str(path)])))
            return enrollment

    def _owner(self,conn,enrollment):
        require_private_connection(conn,self.lineage)
        row=conn.execute("SELECT * FROM recorded_owner WHERE enrollment=?",(enrollment,)).fetchone()
        if row is None or not row["active"]:
            raise RecordingRefused("inactive enrollment")
        a=dict(row)
        material,cursor=_registration(conn,a["material_id"]),_registration(conn,a["cursor_id"])
        potential=conn.execute("SELECT id FROM sources WHERE type=? LIMIT 3",(a["source"],)).fetchall()
        if {r[0] for r in potential}!={a["material_id"],a["cursor_id"]}:
            raise RecordingRefused("ambiguous capture domain")
        if (not material or not cursor or material[3]!=a["material_life"] or cursor[3]!=a["cursor_life"]
                or not source_writes_allowed(a["source"],conn=conn) or _policy(conn)!=a["policy"]
                or self.lineage.read()!=a["epoch"] or not _cursor_empty(conn,a["cursor_id"])):
            raise RecordingRefused("capture authority changed")
        return a

    def capture_append(self,enrollment,expected_prior=None):
        with self.lineage.locked(), closing(self._connect()) as conn:
            a=self._owner(conn,enrollment)
            rawpath,dev,ino,schema_id=json.loads(a["descriptor"])
            path=Path(rawpath)
            schema=_schema(schema_id)
            if schema[2]!=a["manifest"] or path.resolve()!=path or _file_stamp(path)[0][:2]!=(dev,ino):
                raise RecordingRefused("source descriptor changed")
            snap, events, stamp=_observe(path,schema,a["partition"],enrollment)
            node_key=lambda k:digest([k.entity,k.native_id])
            nodes={node_key(n.key):(n.key.entity,n.version_digest,n.projection_sha256) for n in snap.rows}
            edges={(node_key(e.child),node_key(e.parent),e.relation_type) for e in snap.edges}
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                if self._owner(conn,enrollment)!=a or _file_stamp(path)!=stamp:
                    raise RecordingRefused("authority changed before write")
                seq=a["head"]+1
                prior=conn.execute("SELECT receipt_id FROM recorded_receipt WHERE enrollment=? AND seq=?",
                                   (enrollment,a["head"])).fetchone()
                prior=prior[0] if prior else None
                if prior!=expected_prior:
                    raise RecordingRefused("prior receipt changed")
                old={r[0]:tuple(r)[1:] for r in conn.execute(
                    "SELECT node,entity,revision,projection FROM recorded_node WHERE enrollment=? LIMIT 257",(enrollment,))}
                old_edges={tuple(r) for r in conn.execute(
                    "SELECT child,parent,kind FROM recorded_edge WHERE enrollment=? LIMIT 1025",(enrollment,))}
                if any(nodes.get(k)!=v for k,v in old.items()) or not old_edges<=edges:
                    raise RecordingRefused("nonadditive declaration")
                # Never merge two incoming observation classes by content.
                ticket=RecordingTicket(enrollment,a["material_id"],a["cursor_id"])
                prior_bindings={r["node"]:r for r in conn.execute("SELECT * FROM recorded_binding WHERE enrollment=? LIMIT 257",(enrollment,))}
                added=[]
                for key,event in events:
                    node=node_key(key)
                    existing=prior_bindings.pop(node,None)
                    result=persist_semantic_event_material_receipt(event,conn=conn,recording_ticket=ticket)
                    if existing is not None:
                        current=_current_material(conn,existing["evidence_id"],existing["bucket"])
                        if (result.status!="existing_exact" or result.row_id!=existing["event_id"]
                                or not current or current[1]!=existing["proof"]
                                or event.evidence_line!=existing["ordinal"]):
                            raise RecordingRefused("old material changed")
                    else:
                        if result.status!="new_exact" or result.identity is None or node in old:
                            raise RecordingRefused("new material not exact")
                        m=RelationMaterial(**asdict(result.identity))
                        bucket=conn.execute("SELECT bucket FROM raw_events WHERE id=?",(m.event_id,)).fetchone()[0]
                        proof=material_digest(conn,m,bucket)
                        if not proof or m.source_id!=a["material_id"]:
                            raise RecordingRefused("material identity changed")
                        added.append((enrollment,node,m.event_id,m.evidence_id,bucket,proof,event.evidence_line,seq))
                if prior_bindings:
                    raise RecordingRefused("old material missing")
                if self._owner(conn,enrollment)!=a or _file_stamp(path)!=stamp:
                    raise RecordingRefused("authority changed at commit")
                if not added and (old!=nodes or old_edges!=edges):
                    raise RecordingRefused("append requires new exact material")
                if old==nodes and old_edges==edges and not added:
                    if prior is None: raise RecordingRefused("empty observation")
                    return prior
                snapshot=digest([sorted(nodes.items()),sorted(edges)])
                receipt=digest([enrollment,seq,prior,snapshot,a["policy"],a["epoch"],added])
                def stamped(kind,values):
                    return (*values,digest([receipt,kind,values]))
                conn.executemany("INSERT INTO recorded_node VALUES(?,?,?,?,?,?,?)",
                    [stamped("node",(enrollment,k,*v,seq)) for k,v in nodes.items() if k not in old])
                conn.executemany("INSERT INTO recorded_edge VALUES(?,?,?,?,?,?)",
                    [stamped("edge",(enrollment,*edge,seq)) for edge in sorted(edges-old_edges)])
                conn.executemany("INSERT INTO recorded_binding VALUES(?,?,?,?,?,?,?,?,?)",
                    [stamped("binding",row) for row in added])
                conn.execute("INSERT INTO recorded_receipt VALUES(?,?,?,?,?)",(enrollment,seq,prior,receipt,snapshot))
                if self._owner(conn,enrollment)!=a or _file_stamp(path)!=stamp:
                    raise RecordingRefused("authority changed after receipt")
                conn.execute("UPDATE recorded_owner SET head=? WHERE enrollment=?",(seq,enrollment))
                return receipt
