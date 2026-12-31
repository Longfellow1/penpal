"""Explicit isolated new-partition cohort over an already captured source.

Same packaged source declaration and ledger as the fresh recorder. The census
excludes previously observed native material; ordinary timestamp cursor alone
never attests new identity. No automatic scheduler/production activation.
"""
from __future__ import annotations

from contextlib import closing
from dataclasses import asdict, dataclass
import hashlib
import json
from pathlib import Path
import sqlite3
from time import monotonic
from uuid import uuid4

from penpal.capture.capture_control import source_writes_allowed
from penpal.config import Config
from penpal.sources.cleaning.config import load_cleaning_config
from penpal.sources.cleaning.dedup import dedup_events
from penpal.sources.recipes.engine import RecipeEngine
from penpal.sources.recipes.native_sql_fixture import _file_stamp
from penpal.sources.recipes.native_sql_observation import Scope,ident,scan
from penpal.sources.recorded_relation_recorder import Recorder,_policy,_registration,_schema,_preflight,MAX_NODES
from penpal.sources.registry import accept_event
from penpal.sources.sink import verify_existing_semantic_material,persist_semantic_event_material_receipt
from penpal.store.native_relations import digest,RelationMaterial,material_digest,_current_material
from penpal.store.recorded_relation_owner import namespace,RecordingRefused,RecordingTicket
from penpal.store.recorded_stage import require_private_connection
from penpal.store.sync_repo import _save_cursor_rows,_now
from penpal.sources import recorded_entity_projection as projection


def _cursor_row(conn,sid):
    row=conn.execute("SELECT cursor,last_success,last_error FROM sync_cursors WHERE source_id=?",(sid,)).fetchone()
    return tuple(row) if row else None


def _watermark(row):
    if not row or not row[0] or row[2] is not None:
        raise RecordingRefused("unverified ordinary cursor")
    cursor=json.loads(row[0])
    value=cursor.get("watermark") if isinstance(cursor,dict) else None
    if type(value) is not int:
        raise RecordingRefused("unsupported ordinary watermark")
    return value


def _cursor_value(prior,stamp,watermark,path):
    # Match ordinary RecipeEngine's actual stat float projection exactly;
    # nanosecond division may differ by one ULP from stat.st_mtime.
    main=path.stat()
    wal_path=path.with_name(path.name+"-wal")
    wal=wal_path.stat() if wal_path.is_file() else None
    if _file_stamp(path)!=stamp:
        raise RecordingRefused("cursor source stat changed")
    return dict(json.loads(prior[0]),watermark=watermark,db_size=main.st_size,db_mtime=main.st_mtime,
                wal_size=wal.st_size if wal else 0,wal_mtime=wal.st_mtime if wal else 0)


def _key(partition,entity,native):
    return digest([partition,entity,native])


def _node_key(k):
    # Existing per-enrollment ledger key remains the same as fresh recorder.
    return digest([k.entity,k.native_id])


@dataclass(frozen=True)
class CohortCapture:
    receipt: str | None
    events: int
    cursor: dict
    material_events: tuple = ()
    projection_jobs: tuple = ()


def _read_source(path,schema,enrollment):
    manifest,projection,pin,tool,history=schema
    before=_file_stamp(path)
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True,timeout=.1)) as src:
        src.row_factory=sqlite3.Row
        src.execute("PRAGMA query_only=ON")
        version=src.execute("PRAGMA data_version").fetchone()[0]
        src.execute("BEGIN")
        deadline,remaining=monotonic()+.75,500000
        def progress():
            nonlocal remaining
            remaining-=1000
            return int(remaining<=0 or monotonic()>=deadline)
        src.set_progress_handler(progress,1000)
        try:
            root=projection["partition_root"]
            table,key=ident(root["table"]),ident(root["key"])
            t=src.execute("SELECT type FROM sqlite_master WHERE name=?",(root["table"],)).fetchone()
            if not t or t[0]!="table":
                raise RecordingRefused("unqualified source root")
            partitions=tuple(r[0] for r in src.execute(
                f"SELECT CASE WHEN length(CAST({key} AS BLOB))<=4096 THEN {key} END FROM {table} LIMIT 9"))
            if not 1<=len(partitions)<=8 or any(type(p) is not str or not p for p in partitions):
                raise RecordingRefused("bounded partition census unavailable")
            _preflight(src,manifest,projection,partitions)
            raw_sql=history.query.strip().rstrip(";")
            rows=[dict(r) for r in src.execute(f"SELECT * FROM ({raw_sql}) q ORDER BY q.created_at LIMIT ?",(MAX_NODES+1,))]
            if len(rows)>MAX_NODES or any(type(r.get("created_at")) is not int for r in rows):
                raise RecordingRefused("ordinary material coverage unavailable")
            snapshots={};total=0
            for partition in partitions:
                scope=Scope(digest([str(path),before[0][:2],pin]),manifest.schema_id,partition,enrollment)
                snap=scan(src,manifest,scope,max_rows=MAX_NODES-total,seconds=max(.001,deadline-monotonic()))
                if snap is None or monotonic()>=deadline:
                    raise RecordingRefused("bounded native census unavailable")
                snapshots[partition]=snap;total+=len(snap.rows)
        finally:
            src.set_progress_handler(None,0);src.rollback()
        if src.execute("PRAGMA data_version").fetchone()[0]!=version or _file_stamp(path)!=before:
            raise RecordingRefused("source observation changed")
    nodes={_key(p,n.key.entity,n.key.native_id):[n.version_digest,n.projection_sha256]
           for p,s in snapshots.items() for n in s.rows}
    material={(p,n.key.native_id):n for p,s in snapshots.items() for n in s.rows
              if n.key.entity==projection["text_entity"] and n.projection_sha256 is not None}
    if len(material)!=len(rows):
        raise RecordingRefused("incomplete ordinary material projection")
    materials={}
    for row in rows:
        key=(row.get("conversation_id"),row.get("message_id"))
        if key not in material or _key(key[0],"material",key[1]) in materials:
            raise RecordingRefused("ambiguous ordinary identity")
        materials[_key(key[0],"material",key[1])]=digest(row)
    return snapshots,rows,material,{"partitions":sorted(digest(p) for p in partitions),"nodes":nodes,"material":materials},before


def _normalize(rows,material,snapshots,schema,path,ordinals):
    _,projection,_,tool,history=schema
    events=[]
    cleaning=load_cleaning_config();deny=Config.load().privacy.url_deny_hosts
    for row,ordinal in zip(rows,ordinals,strict=True):
        key=(row["conversation_id"],row["message_id"]);node=material[key]
        edges=[edge.parent for edge in snapshots[key[0]].edges if edge.child==node.key and edge.relation_type==projection["owner_relation"]]
        owner=next((n for n in snapshots[key[0]].rows if len(edges)==1 and n.key==edges[0]),None)
        event,recognized,failed,content=RecipeEngine()._evaluate_record(tool,history,row,path.name,path.parent,path,ordinal)
        if (event is None or not recognized or failed or not content or owner is None
                or event.native_partition_ref is None or event.native_partition_ref.partition!=key[0]
                or event.native_partition_ref.native_id!=key[1]
                or event.actor!=dict(owner.fields).get(projection["role_field"])
                or event.external_id!=f"{key[0]}:{key[1]}"
                or hashlib.sha256(event.intent.encode()).hexdigest()!=node.projection_sha256
                or not accept_event("ai_tools",event,cleaning,deny)):
            raise RecordingRefused("ordinary coverage filtered or incomplete")
        events.append((node.key,event))
    if len({e.external_id for _,e in events})!=len(events):
        raise RecordingRefused("ordinary material key collision")
    if len(dedup_events([e for _,e in events],time_window_minutes=cleaning.dedup_time_window_minutes))!=len(events):
        raise RecordingRefused("ordinary L4 coverage merged")
    return events


class CohortRecorder(Recorder):
    """Existing owner/ledger, with pending census and explicit new partition."""
    def _cohort_owner(self,conn,enrollment):
        require_private_connection(conn,self.lineage)
        row=conn.execute("SELECT * FROM recorded_owner WHERE enrollment=?",(enrollment,)).fetchone()
        if not row or not row["active"] or row["mode"] not in ("pending","cohort"):
            raise RecordingRefused("cohort unavailable")
        a=dict(row)
        m,c=(_registration(conn,a[k]) for k in ("material_id","cursor_id"))
        potential={r[0] for r in conn.execute("SELECT id FROM sources WHERE type=? LIMIT 3",(a["source"],))}
        if (not m or not c or m[3]!=a["material_life"] or c[3]!=a["cursor_life"]
                or potential!={a["material_id"],a["cursor_id"]} or _policy(conn)!=a["policy"]
                or not source_writes_allowed(a["source"],conn=conn) or self.lineage.read()!=a["epoch"]):
            raise RecordingRefused("cohort authority changed")
        coverage=conn.execute("SELECT * FROM recorded_cohort_state WHERE enrollment=?",(enrollment,)).fetchone()
        prior=_cursor_row(conn,a["cursor_id"])
        if not coverage or json.loads(coverage["cursor_row"])!=list(prior or ()) or _watermark(prior)!=coverage["watermark"]:
            raise RecordingRefused("ordinary cursor coverage changed")
        return a,dict(coverage),prior

    def enroll(self,material_id,cursor_id,schema_id):
        """Pending census, ordinary capture continues until explicit selected handoff."""
        with self.lineage.locked(),closing(self._connect()) as conn,conn:
            conn.execute("BEGIN IMMEDIATE")
            require_private_connection(conn,self.lineage)
            m,c=_registration(conn,material_id),_registration(conn,cursor_id)
            epoch=self.lineage.read();policy=_policy(conn)
            schema=_schema(schema_id);projection=schema[1]
            prefix=f"{projection['tool_id']}#{projection['history_index']}@"
            if (not m or not c or m[1]!="ai_tools" or c[1]!="ai_tools" or not c[2].startswith(prefix)
                    or material_id==cursor_id or not epoch or not source_writes_allowed("ai_tools",conn=conn)):
                raise RecordingRefused("cohort registration unavailable")
            if {r[0] for r in conn.execute("SELECT id FROM sources WHERE type='ai_tools' LIMIT 3")}!={material_id,cursor_id}:
                raise RecordingRefused("ambiguous source domain")
            path=Path(c[2][len(prefix):])
            if not path.is_file() or path.resolve()!=path or str(path.parent)!=m[2]:
                raise RecordingRefused("ambiguous source descriptor")
            prior=_cursor_row(conn,cursor_id);w=_watermark(prior)
            enrollment=uuid4().hex
            snapshots,rows,material,census,stamp=_read_source(path,schema,enrollment)
            if json.loads(prior[0])!=_cursor_value(prior,stamp,w,path) or not rows or max(r["created_at"] for r in rows)!=w:
                raise RecordingRefused("ordinary baseline watermark not coherent")
            existing=conn.execute("SELECT id,external_id,source_id,length(CAST(content_text AS BLOB)) AS body_size,length(CAST(metadata_json AS BLOB)) AS metadata_size FROM raw_events WHERE source='ai_tools' LIMIT ?",(MAX_NODES+1,)).fetchall()
            if len(existing)!=len(rows) or any(r["source_id"]!=material_id or (r["body_size"] or 0)>65536 or (r["metadata_size"] or 0)>65536 for r in existing):
                raise RecordingRefused("legacy material coverage not exact")
            ids={r["external_id"]:r["id"] for r in existing}
            ordinals=[]
            for r in rows:
                eid=ids.get(f"{r['conversation_id']}:{r['message_id']}")
                evidence=conn.execute("SELECT offset_or_line FROM evidence WHERE event_id=? AND locator=? LIMIT 2",(eid,str(path))).fetchall()
                if len(evidence)!=1 or type(evidence[0][0]) is not int:
                    raise RecordingRefused("legacy ordinary locator not exact")
                # Respect stored historical incremental ordinal; never infer
                # old ordinal from current full source ordering.
                ordinals.append(evidence[0][0])
            events=_normalize(rows,material,snapshots,schema,path,ordinals)
            if not all(verify_existing_semantic_material(e,conn) for _,e in events):
                raise RecordingRefused("legacy ordinary material not comparable")
            if _cursor_row(conn,cursor_id)!=prior or _file_stamp(path)!=stamp or _policy(conn)!=policy:
                raise RecordingRefused("baseline authority changed")
            descriptor=json.dumps([str(path),*stamp[0][:2],schema_id])
            conn.execute("""INSERT INTO recorded_owner VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,1,0,?,?, 'pending','',?,0)""",
                         (enrollment,"ai_tools",m[2],c[2],material_id,cursor_id,m[3],c[3],
                          descriptor,schema[2],"",policy,epoch,namespace("ai_tools",m[2]),namespace("ai_tools",c[2]),digest(["native-evidence-file",str(path)])))
            conn.execute("INSERT INTO recorded_cohort_state VALUES(?,?,?,?)",(enrollment,json.dumps(census),json.dumps(prior),w))
            return enrollment

    def capture_selected(self,enrollment,partition,expected_prior=None,*,instance_locator):
        """Complete ordinary + selected delta and exact global cursor in one commit."""
        with self.lineage.locked(),closing(self._connect()) as conn:
            a,state,prior=self._cohort_owner(conn,enrollment)
            if a["cursor_locator"]!=instance_locator:
                raise RecordingRefused("wrong ordinary source instance")
            rawpath,dev,ino,schema_id=json.loads(a["descriptor"]);path=Path(rawpath)
            schema=_schema(schema_id)
            if schema[2]!=a["manifest"] or path.resolve()!=path or _file_stamp(path)[0][:2]!=(dev,ino):
                raise RecordingRefused("cohort descriptor changed")
            snapshots,rows,material,census,stamp=_read_source(path,schema,enrollment)
            old=json.loads(state["census"]);w=state["watermark"]
            if (not set(old["partitions"])<=set(census["partitions"])
                    or any(census["nodes"].get(k)!=v for k,v in old["nodes"].items())
                    or any(census["material"].get(k)!=v for k,v in old["material"].items())):
                raise RecordingRefused("native census revised or deleted")
            if partition not in snapshots:
                raise RecordingRefused("selected partition unavailable")
            if a["mode"]=="pending" and digest(partition) in old["partitions"]:
                raise RecordingRefused("legacy partition not admissible")
            if a["mode"]=="cohort" and a["partition"]!=partition:
                raise RecordingRefused("selected partition changed")
            delta=[r for r in rows if _key(r["conversation_id"],"material",r["message_id"]) not in old["material"]]
            if any(r["created_at"]<=w for r in delta) or any(x["created_at"]>=y["created_at"] for x,y in zip(delta,delta[1:])):
                raise RecordingRefused("late or ambiguous ordinary watermark")
            if len(delta)!=len([r for r in rows if r["created_at"]>w]):
                raise RecordingRefused("ordinary delta coverage not exact")
            if not delta:
                if census!=old:
                    raise RecordingRefused("structural-only observation unsupported")
                receipt=conn.execute("SELECT receipt_id FROM recorded_receipt WHERE enrollment=? AND seq=?",(enrollment,a["head"])).fetchone()
                prior_receipt=receipt[0] if receipt else None
                if prior_receipt!=expected_prior or a["mode"]=="pending":
                    raise RecordingRefused("new cohort material required")
                if self._cohort_owner(conn,enrollment)!=(a,state,prior) or _file_stamp(path)!=stamp:
                    raise RecordingRefused("no-delta observation changed")
                return CohortCapture(prior_receipt,0,json.loads(prior[0]))
            events=_normalize(delta,material,snapshots,schema,path,range(1,len(delta)+1))
            selected=[(k,e) for k,e in events if k.scope.partition==partition]
            if a["mode"]=="pending" and not selected:
                raise RecordingRefused("new cohort material required")
            # Graph is only the selected partition, never other or old cohorts.
            snap=snapshots[partition]
            nodes={_node_key(n.key):(n.key.entity,n.version_digest,n.projection_sha256) for n in snap.rows}
            edges={(_node_key(e.child),_node_key(e.parent),e.relation_type) for e in snap.edges}
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                if self._cohort_owner(conn,enrollment)!=(a,state,prior) or _file_stamp(path)!=stamp:
                    raise RecordingRefused("cursor or source changed before union")
                previous=conn.execute("SELECT receipt_id FROM recorded_receipt WHERE enrollment=? AND seq=?",(enrollment,a["head"])).fetchone()
                previous=previous[0] if previous else None
                if previous!=expected_prior:
                    raise RecordingRefused("cohort receipt changed")
                if a["mode"]=="pending":
                    conn.execute("UPDATE recorded_owner SET mode='cohort',partition=?,partition_namespace=? WHERE enrollment=?",
                                 (partition,digest(["native-partition",partition]),enrollment))
                old_nodes={r[0]:tuple(r)[1:] for r in conn.execute("SELECT node,entity,revision,projection FROM recorded_node WHERE enrollment=? LIMIT 257",(enrollment,))}
                old_edges={tuple(r) for r in conn.execute("SELECT child,parent,kind FROM recorded_edge WHERE enrollment=? LIMIT 1025",(enrollment,))}
                if any(nodes.get(k)!=v for k,v in old_nodes.items()) or not old_edges<=edges:
                    raise RecordingRefused("cohort revision changed")
                for b in conn.execute("SELECT * FROM recorded_binding WHERE enrollment=? LIMIT 257",(enrollment,)):
                    current=_current_material(conn,b["evidence_id"],b["bucket"])
                    if not current or current[1]!=b["proof"] or b["node"] not in old_nodes:
                        raise RecordingRefused("old cohort material changed")
                ticket=RecordingTicket(enrollment,a["material_id"],a["cursor_id"])
                seq=a["head"]+1;added=[];jobs=[]
                for k,event in events:
                    owned=k.scope.partition==partition
                    result=persist_semantic_event_material_receipt(event,conn=conn,recording_ticket=ticket if owned else None)
                    if result.status=="new_exact":
                        job=projection.plan(conn,enrollment,a["route_generation"],result)
                        if job is not None:jobs.append(job)
                    if not owned:
                        if result.status not in ("new_exact","existing_exact"):
                            raise RecordingRefused("ordinary unowned coverage not exact")
                        continue
                    node=_node_key(k)
                    if node in old_nodes or result.status!="new_exact" or result.identity is None:
                        raise RecordingRefused("owned material not new exact")
                    m=RelationMaterial(**asdict(result.identity))
                    bucket=conn.execute("SELECT bucket FROM raw_events WHERE id=?",(m.event_id,)).fetchone()[0]
                    proof=material_digest(conn,m,bucket)
                    if not proof or m.source_id!=a["material_id"]:
                        raise RecordingRefused("cohort exact material unavailable")
                    added.append((enrollment,node,m.event_id,m.evidence_id,bucket,proof,event.evidence_line,seq))
                # Every selected material node in snapshot is accounted either
                # by an immutable prior binding or new exact ordinary material.
                bound={r[0] for r in conn.execute("SELECT node FROM recorded_binding WHERE enrollment=?",(enrollment,))}
                if bound|{r[1] for r in added}!={k for k,v in nodes.items() if v[2] is not None}:
                    raise RecordingRefused("cohort material coverage not bijective")
                receipt=previous
                if added:
                    snapshot=digest([sorted(nodes.items()),sorted(edges)])
                    receipt=digest([enrollment,seq,previous,snapshot,a["policy"],a["epoch"],added])
                    def stamped(kind,values):
                        return (*values,digest([receipt,kind,values]))
                    conn.executemany("INSERT INTO recorded_node VALUES(?,?,?,?,?,?,?)",
                        [stamped("node",(enrollment,k,*v,seq)) for k,v in nodes.items() if k not in old_nodes])
                    conn.executemany("INSERT INTO recorded_edge VALUES(?,?,?,?,?,?)",
                        [stamped("edge",(enrollment,*edge,seq)) for edge in sorted(edges-old_edges)])
                    conn.executemany("INSERT INTO recorded_binding VALUES(?,?,?,?,?,?,?,?,?)",[stamped("binding",r) for r in added])
                    conn.execute("INSERT INTO recorded_receipt VALUES(?,?,?,?,?)",(enrollment,seq,previous,receipt,snapshot))
                    conn.execute("UPDATE recorded_owner SET head=? WHERE enrollment=?",(seq,enrollment))
                elif old_nodes!=nodes or old_edges!=edges:
                    raise RecordingRefused("structural-only cohort delta")
                # The cursor is a CAS inside the SAME transaction as whole
                # ordinary union material and selected graph receipt. Strict
                # complete accepted one-to-one coverage is required above.
                current_owner=conn.execute("SELECT * FROM recorded_owner WHERE enrollment=?",(enrollment,)).fetchone()
                m,c=(_registration(conn,a[k]) for k in ("material_id","cursor_id"))
                if (_cursor_row(conn,a["cursor_id"])!=prior or _file_stamp(path)!=stamp or _policy(conn)!=a["policy"]
                        or not m or not c or m[3]!=a["material_life"] or c[3]!=a["cursor_life"]
                        or not current_owner or current_owner["active"]!=1 or current_owner["mode"]!="cohort"
                        or current_owner["partition"]!=partition or not source_writes_allowed(a["source"],conn=conn)):
                    raise RecordingRefused("cursor coverage changed before CAS")
                require_private_connection(conn,self.lineage)
                candidate=_cursor_value(prior,stamp,delta[-1]["created_at"],path)
                _save_cursor_rows(conn,a["cursor_id"],candidate,_now())
                current=_cursor_row(conn,a["cursor_id"])
                conn.execute("UPDATE recorded_cohort_state SET census=?,cursor_row=?,watermark=? WHERE enrollment=?",
                             (json.dumps(census),json.dumps(current),candidate["watermark"],enrollment))
                if _file_stamp(path)!=stamp or self.lineage.read()!=a["epoch"] or _policy(conn)!=a["policy"]:
                    raise RecordingRefused("coverage changed after cursor CAS")
                return CohortCapture(receipt,len(events),candidate,tuple(e for _,e in events),tuple(jobs))
