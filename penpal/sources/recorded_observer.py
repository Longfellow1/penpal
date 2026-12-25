"""Private staged selected-partition observer over ordinary capture.

No ordinary route takeover or cursor writes. The same ordinary SQL snapshot
supplies bounded native declarations. A fresh ordinary exact material receipt
may bind a declaration in the owning transaction; anything else stays unknown.
"""
from __future__ import annotations

from contextlib import closing
from dataclasses import asdict, dataclass
import hashlib
import json
import os
import pwd
from pathlib import Path
import sqlite3
from time import monotonic
from uuid import uuid4

from penpal.sources import recorded_entity_projection as projection
from penpal.sources.recipes.native_sql_fixture import _file_stamp, _projection_fingerprint
from penpal.sources.recipes.native_sql_observation import Scope, Snapshot, digest, scan
from penpal.sources.recorded_eligibility import (
    _descriptor, _observe_source, _partition_preflight, _selected_registration,
    PREFLIGHT_VM_OPS, OBSERVATION_VM_OPS, SOURCE_SECONDS, _Refused,
)
from penpal.sources.recorded_relation_recorder import (
    Recorder, _policy, _registration, _schema, MAX_NODES,
)
from penpal.store.native_relations import RelationMaterial, _current_material, material_digest
from penpal.store.recorded_relation_owner import RecordingRefused, namespace
from penpal.store.recorded_stage import active_route_lineage, has_prepared_scope, require_private_connection,current_passive_capture


def _require(value):
    if not value:
        raise RecordingRefused("observer declaration unavailable")


def _node(key):
    return digest([key.entity,key.native_id])


def _snapshot(conn,schema,partition,enrollment,path,stamp,deadline):
    manifest,recipe,pin,_,_=schema
    count=_partition_preflight(conn,manifest,recipe,partition)
    left=deadline-monotonic()
    _require(left>0)
    scope=Scope(digest([str(path),stamp[0][:2],pin]),manifest.schema_id,partition,enrollment)
    result=scan(conn,manifest,scope,max_rows=MAX_NODES,vm_ops=OBSERVATION_VM_OPS,seconds=left)
    _require(result is not None and len(result.rows)==count and monotonic()<deadline)
    return result


def _baseline(path,schema,partition,enrollment):
    return _observe_source(path,lambda c,deadline,stamp:_snapshot(c,schema,partition,enrollment,path,stamp,deadline))


def enroll_observer(recorder:Recorder,home:Path,material_id:int,cursor_id:int,schema_id:str,partition:str):
    """Explicit isolated owner admission, no existing normal cursor changes."""
    _require(isinstance(home,Path) and home.resolve()==home
             and not home.is_relative_to(Path(pwd.getpwuid(os.getuid()).pw_dir).resolve())
             and type(partition) is str and bool(partition) and len(partition.encode())<=4096)
    with recorder.lineage.locked(),closing(recorder._connect()) as conn,conn:
        conn.execute("BEGIN IMMEDIATE")
        require_private_connection(conn,recorder.lineage)
        selected=_selected_registration(conn,material_id,cursor_id)
        m,c=(_registration(conn,key) for key in (material_id,cursor_id))
        _require(m is not None and c is not None)
        mat_namespace,cur_namespace=namespace(m[1],m[2]),namespace(c[1],c[2])
        # First slice one observer per exact material/cursor pair; no replacing
        # existing cohort or released/retired historical owner namespace.
        _require(not conn.execute("SELECT 1 FROM recorded_owner WHERE material_namespace=? OR cursor_namespace=? LIMIT 1",
                                  (mat_namespace,cur_namespace)).fetchone())
        schema=_schema(schema_id);path=_descriptor(home,selected,schema)
        enrollment=uuid4().hex
        epoch=recorder.lineage.read();policy=_policy(conn)
        _require(epoch)
        snapshot,stamp=_baseline(path,schema,partition,enrollment)
        _require(_selected_registration(conn,material_id,cursor_id)==selected
                 and (_registration(conn,material_id),_registration(conn,cursor_id))==(m,c)
                 and _policy(conn)==policy and recorder.lineage.read()==epoch and _file_stamp(path)==stamp
                 and _descriptor(home,selected,schema)==path)
        return _insert_observer(conn,home,m,c,schema,partition,enrollment,epoch,policy,snapshot,stamp,path)


def _insert_observer(conn,home,m,c,schema,partition,enrollment,epoch,policy,snapshot,stamp,path):
    """Caller owns verified selection and destination transaction."""
    material_id,cursor_id=m[0],c[0]
    schema_id=schema[0].schema_id
    mat_namespace,cur_namespace=namespace(m[1],m[2]),namespace(c[1],c[2])
    excluded=sorted(_node(n.key) for n in snapshot.rows if n.key.entity==schema[1]["text_entity"])
    descriptor=json.dumps([str(path),*stamp[0][:2],schema_id,str(home)])
    values=dict(enrollment=enrollment,source=m[1],material_locator=m[2],cursor_locator=c[2],
                material_id=material_id,cursor_id=cursor_id,material_life=m[3],cursor_life=c[3],
                descriptor=descriptor,manifest=schema[2],partition=partition,policy=policy,epoch=epoch,
                active=1,head=0,material_namespace=mat_namespace,cursor_namespace=cur_namespace,
                mode="observing",partition_namespace=digest(["native-partition",partition]),
                evidence_namespace=digest(["native-evidence-file",str(path)]),route_generation=0)
    conn.execute("INSERT INTO recorded_owner("+",".join(values)+") VALUES("+",".join("?" for _ in values)+")",tuple(values.values()))
    conn.execute("INSERT INTO recorded_cohort_state VALUES(?,?,NULL,NULL)",
                 (enrollment,json.dumps({"mode":"observer-v1","excluded":excluded})))
    return enrollment

@dataclass(frozen=True)
class Authority:
    enrollment:str
    material_id:int
    cursor_id:int
    material_life:str
    cursor_life:str
    descriptor:str
    manifest:str
    partition:str
    policy:str
    epoch:str
    generation:int


def _authority(conn,lineage,enrollment):
    require_private_connection(conn,lineage)
    return _owner_authority(conn,lineage,enrollment)


def _owner_authority(conn,lineage,enrollment):
    a=conn.execute("SELECT * FROM recorded_owner WHERE enrollment=?",(enrollment,)).fetchone()
    _require(a is not None and a["active"] and a["mode"]=="observing")
    m,c=(_registration(conn,a[key]) for key in ("material_id","cursor_id"))
    _require(m and c and m[3]==a["material_life"] and c[3]==a["cursor_life"]
             and m[2]==a["material_locator"] and c[2]==a["cursor_locator"]
             and lineage.read()==a["epoch"] and _policy(conn)==a["policy"])
    selected=_selected_registration(conn,a["material_id"],a["cursor_id"])
    path_text,dev,ino,schema_id,home_text=json.loads(a["descriptor"])
    path=Path(path_text);home=Path(home_text);schema=_schema(schema_id)
    _require(home.resolve()==home and not home.is_relative_to(Path(pwd.getpwuid(os.getuid()).pw_dir).resolve())
             and schema[2]==a["manifest"] and _descriptor(home,selected,schema)==path
             and path.resolve()==path and _file_stamp(path)[0][:2]==(dev,ino))
    return Authority(a["enrollment"],a["material_id"],a["cursor_id"],a["material_life"],a["cursor_life"],
                     a["descriptor"],a["manifest"],a["partition"],a["policy"],a["epoch"],a["route_generation"])


@dataclass(frozen=True,repr=False)
class Witness:
    authority:Authority
    snapshot:Snapshot
    native_id:str
    source_stamp:tuple
    lifecycle_nonce:str|None=None


def _verify_lifecycle_graph(conn,a):
    """Bounded exact prior receipt/row integrity; never a coverage assertion."""
    head=conn.execute("SELECT head FROM recorded_owner WHERE enrollment=?",(a.enrollment,)).fetchone()[0]
    _require(type(head) is int and 0<=head<=MAX_NODES)
    # Refuse oversized mutable payloads before fetching bounded row sets.
    for table,limit,fields in (
        ("recorded_receipt",MAX_NODES,("seq","prior","receipt_id","snapshot")),
        ("recorded_binding",MAX_NODES,("node","event_id","evidence_id","bucket","proof","ordinal","first_seq","stamp")),
        ("recorded_node",MAX_NODES,("node","entity","revision","projection","first_seq","stamp")),
        ("recorded_edge",MAX_NODES*4,("child","parent","kind","first_seq","stamp")),
    ):
        _require(conn.execute(f"SELECT count(*) FROM (SELECT 1 FROM {table} WHERE enrollment=? LIMIT ?)",
                              (a.enrollment,limit+1)).fetchone()[0]<=limit)
        _require(not conn.execute(f"SELECT 1 FROM {table} WHERE enrollment=? AND ("+
            " OR ".join(f"length(CAST({f} AS BLOB))>256" for f in fields)+") LIMIT 1",(a.enrollment,)).fetchone())
    receipts=conn.execute("SELECT * FROM recorded_receipt WHERE enrollment=? ORDER BY seq LIMIT ?",(a.enrollment,MAX_NODES+1)).fetchall()
    bindings=conn.execute("SELECT * FROM recorded_binding WHERE enrollment=? LIMIT ?",(a.enrollment,MAX_NODES+1)).fetchall()
    _require(len(receipts)==len(bindings)==head)
    by_seq={r["first_seq"]:tuple(r) for r in bindings}
    _require(len(by_seq)==head)
    stamps={};prior=None
    for seq,row in enumerate(receipts,1):
        b=by_seq.get(seq)
        _require(b and row["seq"]==seq and row["prior"]==prior)
        rid=digest([a.enrollment,seq,prior,row["snapshot"],a.policy,a.epoch,[b[:-1]]])
        _require(row["receipt_id"]==rid and b[-1]==digest([rid,"binding",b[:-1]]))
        stamps[seq]=rid;prior=rid
    node_ids=set()
    for table,kind,limit in (("recorded_node","node",MAX_NODES),("recorded_edge","edge",MAX_NODES*4)):
        rows=conn.execute(f"SELECT * FROM {table} WHERE enrollment=? LIMIT ?",(a.enrollment,limit+1)).fetchall()
        _require(len(rows)<=limit)
        for row in rows:
            rid=stamps.get(row["first_seq"]);body=tuple(row)[:-1]
            _require(rid and row["stamp"]==digest([rid,kind,body]))
            if kind=="node":node_ids.add(row["node"])
            else:_require(row["child"] in node_ids and row["parent"] in node_ids)
    _require(all(r["node"] in node_ids for r in bindings))
    census=conn.execute("SELECT census,cursor_row,watermark FROM recorded_cohort_state WHERE enrollment=? AND length(CAST(census AS BLOB))<=32768",(a.enrollment,)).fetchone()
    _require(census and census[1] is None and census[2] is None)
    body=json.loads(census[0]);excluded=body.get("excluded")
    _require(body.get("mode")=="observer-v1" and isinstance(excluded,list) and len(excluded)<=MAX_NODES
             and all(isinstance(v,str) and len(v)==64 for v in excluded)
             and body.get("lifecycle_baseline")==digest([a.enrollment,a.epoch,a.manifest,excluded]))


def _lifecycle_authority(conn,capture,enrollment):
    from penpal.sources.recorded_lifecycle_access import CaptureAccess
    _require(type(capture) is CaptureAccess and current_passive_capture() is capture and capture.enrollment==enrollment)
    capture.check(conn)
    a=_owner_authority(conn,capture.lineage,enrollment)
    _verify_lifecycle_graph(conn,a)
    return a


class ObserverProbe:
    """RecipeEngine probe hook, same ordinary SQLite query snapshot."""
    skip_unchanged=True

    def __init__(self,lineage,enrollment,tool,history,path,capture=None):
        self.lineage=lineage;self.enrollment=enrollment;self.tool=tool;self.history=history;self.path=path
        self.capture=capture
        self.observation=None

    def begin(self):
        self.observation=None
        try:
            from penpal.store.db import get_conn
            if self.capture is None:
                authority=_authority(get_conn(),self.lineage,self.enrollment)
            else:
                from penpal.store.db import database_authority_stamp
                from penpal.sources.recorded_lifecycle_access import _home
                _require(database_authority_stamp()[0].is_relative_to(_home()))
                destination=get_conn()
                _require(not destination.in_transaction)
                with self.lineage.locked(),destination:
                    destination.execute("BEGIN")
                    authority=_lifecycle_authority(destination,self.capture,self.enrollment)
            path,dev,ino,schema_id,_=json.loads(authority.descriptor)
            schema=_schema(schema_id);stamp=_file_stamp(self.path)
            _require(self.path.resolve()==self.path and str(self.path)==path and stamp[0][:2]==(dev,ino)
                     and schema[2]==authority.manifest and schema[3].id==self.tool.id and not self.tool.user_recipe
                     and _projection_fingerprint(self.history)==schema[1]["query_fingerprint"])
            return authority,schema,stamp
        except (RecordingRefused,_Refused,ValueError,OSError,sqlite3.Error,RuntimeError):
            return None

    def acquire(self,conn,acquisition):
        authority,schema,stamp=acquisition
        deadline=monotonic()+SOURCE_SECONDS
        remaining=PREFLIGHT_VM_OPS
        def progress():
            nonlocal remaining
            remaining-=1000
            return int(remaining<=0 or monotonic()>=deadline)
        conn.set_progress_handler(progress,1000)
        try:
            return _snapshot(conn,schema,authority.partition,authority.enrollment,self.path,stamp,deadline)
        finally:
            conn.set_progress_handler(None,0)

    def finish(self,acquisition,observation,unchanged):
        try:
            authority,schema,stamp=acquisition
            if unchanged and observation is not None and _file_stamp(self.path)==stamp and self.path.resolve()==self.path:
                self.observation=(authority,schema,stamp,observation)
        except (OSError,ValueError,TypeError):
            self.observation=None

    def annotate_event(self,event):
        if self.observation is None:
            return
        try:
            authority,schema,stamp,snapshot=self.observation
            ref=event.native_partition_ref
            _require(ref is not None and ref.manifest==authority.manifest and ref.partition==authority.partition
                     and ref.evidence_locator==str(self.path) and ref.material_locator==str(self.path.parent)
                     and event.external_id==f"{ref.partition}:{ref.native_id}")
            native,_,_=_material(snapshot,schema,ref.native_id,event)
            event.recorded_observation=Witness(authority,snapshot,native.key.native_id,stamp,
                                                self.capture.nonce if self.capture is not None else None)
        except (RecordingRefused,ValueError,TypeError,AttributeError):
            return


def resolve_observer(tool,history,instance,source_id,path):
    capture=current_passive_capture()
    if capture is not None:
        from penpal.sources.recorded_lifecycle_access import CaptureAccess
        if type(capture) is not CaptureAccess or not capture.live or source_id!=capture.selection.cursor_id:
            return None
        return ObserverProbe(capture.lineage,capture.enrollment,tool,history,path,capture=capture)
    if not has_prepared_scope():
        return None
    from penpal.store.db import get_conn
    try:
        conn=get_conn();lineage=active_route_lineage(conn)
        if lineage is None:
            return None
        row=conn.execute("SELECT enrollment,active,mode FROM recorded_owner WHERE cursor_namespace=? AND cursor_id=?",
                         (namespace("ai_tools",instance.locator),source_id)).fetchone()
        if row is None or row["mode"]!="observing" or not row["active"]:
            return None
        return ObserverProbe(lineage,row["enrollment"],tool,history,path)
    except (RecordingRefused,RuntimeError,sqlite3.Error,ValueError):
        return None


def _material(snapshot,schema,native_id,event):
    recipe=schema[1]
    material=[n for n in snapshot.rows if n.key.entity==recipe["text_entity"] and n.key.native_id==native_id]
    _require(len(material)==1 and material[0].projection_sha256==hashlib.sha256(event.intent.encode()).hexdigest())
    native=material[0]
    owners=[edge for edge in snapshot.edges if edge.child==native.key and edge.relation_type==recipe["owner_relation"]]
    _require(len(owners)==1)
    owner=next((n for n in snapshot.rows if n.key==owners[0].parent),None)
    _require(owner is not None and event.actor==dict(owner.fields).get(recipe["role_field"]))
    return native,owner,owners[0]


def record_observed(conn,recorder,event,receipt,*,capture=None):
    """Caller owns lineage lock + writer transaction/savepoint; no ordinary cursor."""
    witness=event.recorded_observation
    _require(isinstance(witness,Witness) and receipt.status=="new_exact" and receipt.identity is not None)
    a=witness.authority
    if capture is None:
        _require(witness.lifecycle_nonce is None)
        authority=lambda:_authority(conn,recorder.lineage,a.enrollment)
    else:
        _require(witness.lifecycle_nonce==capture.nonce and receipt.redacted_event.intent==event.intent)
        authority=lambda:_lifecycle_authority(conn,capture,a.enrollment)
    _require(authority()==a)
    path_text,_,_,schema_id,_=json.loads(a.descriptor);path=Path(path_text);schema=_schema(schema_id)
    _require(path.resolve()==path and _file_stamp(path)==witness.source_stamp and schema[2]==a.manifest)
    count=event.metadata.get("dedup_count",1)
    _require(type(count) is int and count==1)
    native,owner,part_edge=_material(witness.snapshot,schema,witness.native_id,event)
    ref=event.native_partition_ref
    _require(ref and ref.native_id==witness.native_id and ref.partition==a.partition and ref.manifest==a.manifest
             and receipt.identity.source_id==a.material_id and receipt.identity.evidence_locator==path_text
             and receipt.identity.external_id==f"{a.partition}:{witness.native_id}")
    state=conn.execute("SELECT census,cursor_row,watermark FROM recorded_cohort_state WHERE enrollment=?",(a.enrollment,)).fetchone()
    _require(state and state[1] is None and state[2] is None)
    census=json.loads(state[0])
    _require(census.get("mode")=="observer-v1" and _node(native.key) not in census["excluded"])
    snapshot=witness.snapshot
    nodes={_node(n.key):(n.key.entity,n.version_digest,n.projection_sha256) for n in snapshot.rows}
    edges={(_node(e.child),_node(e.parent),e.relation_type) for e in snapshot.edges}
    old_nodes={r[0]:tuple(r)[1:] for r in conn.execute("SELECT node,entity,revision,projection FROM recorded_node WHERE enrollment=? LIMIT 257",(a.enrollment,))}
    old_edges={tuple(r) for r in conn.execute("SELECT child,parent,kind FROM recorded_edge WHERE enrollment=? LIMIT 1025",(a.enrollment,))}
    _require(all(nodes.get(k)==v for k,v in old_nodes.items()) and old_edges<=edges and _node(native.key) not in old_nodes)
    for b in conn.execute("SELECT * FROM recorded_binding WHERE enrollment=? LIMIT 257",(a.enrollment,)):
        current=_current_material(conn,b["evidence_id"],b["bucket"])
        _require(current and current[1]==b["proof"] and b["node"] in old_nodes)
    material=RelationMaterial(**asdict(receipt.identity))
    bucket=conn.execute("SELECT bucket FROM raw_events WHERE id=?",(material.event_id,)).fetchone()[0]
    if capture is not None:_require(bucket==capture.selection.bucket)
    proof=material_digest(conn,material,bucket);_require(proof)
    chosen={_node(native.key),_node(owner.key)}
    chosen_edges={(_node(part_edge.child),_node(part_edge.parent),part_edge.relation_type)}
    for e in snapshot.edges:
        if e.child==owner.key and e.relation_type=="native_parent_reference":
            chosen.add(_node(e.parent));chosen_edges.add((_node(e.child),_node(e.parent),e.relation_type))
    head=conn.execute("SELECT head FROM recorded_owner WHERE enrollment=?",(a.enrollment,)).fetchone()[0]
    seq=head+1
    prior=conn.execute("SELECT receipt_id FROM recorded_receipt WHERE enrollment=? AND seq=?",(a.enrollment,head)).fetchone()
    _require(head==0 or prior is not None)
    prior=prior[0] if prior else None
    snap_digest=digest([sorted(nodes.items()),sorted(edges)])
    binding=(a.enrollment,_node(native.key),material.event_id,material.evidence_id,bucket,proof,event.evidence_line,seq)
    receipt_id=digest([a.enrollment,seq,prior,snap_digest,a.policy,a.epoch,[binding]])
    def stamped(kind,row):return (*row,digest([receipt_id,kind,row]))
    conn.executemany("INSERT INTO recorded_node VALUES(?,?,?,?,?,?,?)",
        [stamped("node",(a.enrollment,k,*nodes[k],seq)) for k in sorted(chosen-set(old_nodes))])
    conn.executemany("INSERT INTO recorded_edge VALUES(?,?,?,?,?,?)",
        [stamped("edge",(a.enrollment,*edge,seq)) for edge in sorted(chosen_edges-old_edges)])
    conn.execute("INSERT INTO recorded_binding VALUES(?,?,?,?,?,?,?,?,?)",stamped("binding",binding))
    conn.execute("INSERT INTO recorded_receipt VALUES(?,?,?,?,?)",(a.enrollment,seq,prior,receipt_id,snap_digest))
    conn.execute("UPDATE recorded_owner SET head=? WHERE enrollment=?",(seq,a.enrollment))
    job=projection.plan(conn,a.enrollment,a.generation,receipt) if capture is None else None
    _require(authority()==a and _file_stamp(path)==witness.source_stamp)
    return job
