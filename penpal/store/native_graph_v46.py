"""Unregistered typed graph persistence. Fixture-only; no read or migration route.

Host must supply reviewed source/root/generation and owned capture authority.
A Python data class is not a credential.
"""
from __future__ import annotations

from dataclasses import dataclass
import re
import secrets
import sqlite3

from penpal.store.native_relations import _current_material, digest

MAX_NODES=1024
MAX_EDGES=4096
HEX=re.compile(r"[a-f0-9]{64}")
LABEL=re.compile(r"[a-z][a-z0-9_]{0,63}")
RELATIONS=frozenset(("native_parent_reference","native_part_ownership"))


@dataclass(frozen=True)
class Scope:
    instance: str
    schema: str
    partition: str
    source_lifetime: str
    cursor_lifetime: str

    @property
    def key(self):
        return digest([self.instance,self.schema,self.partition,self.source_lifetime,self.cursor_lifetime])


@dataclass(frozen=True)
class RelationRule:
    kind: str
    child_kind: str
    parent_kind: str
    required: bool


@dataclass(frozen=True)
class Authority:
    scope: Scope
    generation: str
    policy: str
    manifest: str
    source_id: int
    cursor_source_id: int
    source_type: str
    bucket: str
    entity_kinds: tuple[str,...]
    relation_rules: tuple[RelationRule,...]


@dataclass(frozen=True)
class Node:
    key: str
    kind: str
    revision: str
    native_id: str
    projection: str | None=None


@dataclass(frozen=True)
class Edge:
    child: str
    parent: str
    kind: str


@dataclass(frozen=True)
class Binding:
    node: str
    event_id: int
    evidence_id: int
    material_proof: str


def node_key(scope,kind,native_id):
    return digest([scope.key,kind,native_id])


def _hex(v):
    return type(v) is str and HEX.fullmatch(v) is not None


def _text(v):
    return type(v) is str and 0<len(v.encode())<=256


def _require_write(c):
    if not c.in_transaction:
        raise RuntimeError("graph requires caller-owned transaction")


def _schema_digest(c):
    return digest([tuple(r) for r in c.execute(
        "SELECT type,name,tbl_name,sql FROM sqlite_master WHERE name GLOB 'native_graph_*' ORDER BY name")])


def schema_valid(c):
    """Accidental drift detection, not hostile-owner/restore attestation."""
    try:
        # Old explicitly installed fixtures used a lifetime-keyed location pin.
        # Its hashes cannot reconstruct stable locations after row churn. Reject
        # that incompatible schema even when its original DDL seal is valid;
        # this is fixture-only and no migration/re-adoption route is registered.
        pin_cols=tuple((x[1],x[3]) for x in c.execute("PRAGMA table_info(native_graph_fixture_instance_pin)"))
        if pin_cols!=(("instance_key",0),("fingerprint",1),("generation",1),("registration_binding",1),("container_binding",1)):
            return False
        row=c.execute("SELECT definition_digest FROM native_graph_schema_seal WHERE singleton=1").fetchone()
        return bool(row and row[0]==_schema_digest(c))
    except sqlite3.Error:
        return False


def create_graph_tables(c):
    """Explicit fixture installation only; no registered migration/backfill."""
    _require_write(c)
    for sql in (
        "CREATE TABLE native_graph_authority_clock(singleton INTEGER PRIMARY KEY CHECK(singleton=1),epoch INTEGER NOT NULL CHECK(typeof(epoch)='integer' AND epoch>0))",
        "INSERT INTO native_graph_authority_clock VALUES(1,1)",
        "CREATE TABLE native_graph_schema_seal(singleton INTEGER PRIMARY KEY CHECK(singleton=1),definition_digest TEXT NOT NULL)",
        "CREATE TABLE native_graph_source_lifetime(source_id INTEGER PRIMARY KEY,lifetime TEXT NOT NULL UNIQUE)",
        "INSERT INTO native_graph_source_lifetime SELECT id,lower(hex(randomblob(16))) FROM sources",
        """CREATE TABLE native_graph_fixture_instance_pin(instance_key TEXT PRIMARY KEY,
        fingerprint TEXT NOT NULL,generation TEXT NOT NULL,registration_binding TEXT NOT NULL,container_binding TEXT NOT NULL)""",
        """CREATE TABLE native_graph_partition(id TEXT PRIMARY KEY,source_id INTEGER NOT NULL,cursor_source_id INTEGER NOT NULL,
        source_type TEXT NOT NULL,bucket TEXT NOT NULL,generation TEXT NOT NULL,policy TEXT NOT NULL,manifest TEXT NOT NULL,
        iteration INTEGER NOT NULL,coverage TEXT NOT NULL CHECK(coverage IN ('complete','unknown')),revision TEXT NOT NULL,attempt TEXT NOT NULL)""",
        """CREATE TABLE native_graph_node(partition_id TEXT NOT NULL,node TEXT NOT NULL,kind TEXT NOT NULL,rev TEXT NOT NULL,
        projection TEXT,PRIMARY KEY(partition_id,node))""",
        """CREATE TABLE native_graph_edge(partition_id TEXT NOT NULL,child TEXT NOT NULL,parent TEXT NOT NULL,
        relation TEXT NOT NULL CHECK(relation IN ('native_parent_reference','native_part_ownership')),CHECK(child!=parent),
        PRIMARY KEY(partition_id,child,parent,relation))""",
        """CREATE TABLE native_graph_binding(partition_id TEXT NOT NULL,node TEXT NOT NULL,event_id INTEGER NOT NULL,
        evidence_id INTEGER NOT NULL,proof TEXT NOT NULL,PRIMARY KEY(partition_id,node),UNIQUE(partition_id,event_id),UNIQUE(partition_id,evidence_id))""",
        "CREATE INDEX native_graph_binding_event ON native_graph_binding(event_id,partition_id)",
        "CREATE INDEX native_graph_binding_evidence ON native_graph_binding(evidence_id,partition_id)",
        "CREATE INDEX native_graph_partition_source ON native_graph_partition(source_id)",
        "CREATE INDEX native_graph_partition_cursor_source ON native_graph_partition(cursor_source_id)",
    ):
        c.execute(sql)
    clock="UPDATE native_graph_authority_clock SET epoch=epoch+1 WHERE singleton=1;"
    c.execute(f"""CREATE TRIGGER native_graph_clean BEFORE DELETE ON native_graph_partition BEGIN {clock}
        DELETE FROM native_graph_binding WHERE partition_id=OLD.id;
        DELETE FROM native_graph_edge WHERE partition_id=OLD.id;
        DELETE FROM native_graph_node WHERE partition_id=OLD.id; END""")
    for table,name,field,fields in (
        ("raw_events","raw","event_id",("id","source_id","source","external_id","bucket","content_text","content_hash","metadata_json","event_type","ts_start","session_id","kind","provenance_observation_json")),
        ("evidence","evidence","evidence_id",("id","event_id","locator","offset_or_line","content_hash","available")),
    ):
        def remove(ref,field=field):
            return f"DELETE FROM native_graph_partition WHERE id IN (SELECT partition_id FROM native_graph_binding WHERE {field}={ref}.id);"
        changed=" OR ".join(f"NEW.{f} IS NOT OLD.{f}" for f in fields)
        c.execute(f"CREATE TRIGGER native_graph_{name}_delete BEFORE DELETE ON {table} BEGIN {remove('OLD')} END")
        c.execute(f"CREATE TRIGGER native_graph_{name}_update AFTER UPDATE OF {','.join(fields)} ON {table} WHEN {changed} BEGIN {remove('OLD')} END")
        c.execute(f"CREATE TRIGGER native_graph_{name}_insert AFTER INSERT ON {table} BEGIN {remove('NEW')} END")
    c.execute(f"""CREATE TRIGGER native_graph_source_delete BEFORE DELETE ON sources BEGIN {clock}
        DELETE FROM native_graph_partition WHERE source_id=OLD.id OR cursor_source_id=OLD.id;
        DELETE FROM native_graph_source_lifetime WHERE source_id=OLD.id; END""")
    c.execute(f"""CREATE TRIGGER native_graph_source_insert AFTER INSERT ON sources BEGIN {clock}
        DELETE FROM native_graph_partition WHERE source_id=NEW.id OR cursor_source_id=NEW.id;
        INSERT OR REPLACE INTO native_graph_source_lifetime VALUES(NEW.id,lower(hex(randomblob(16)))); END""")
    identity="NEW.id IS NOT OLD.id OR NEW.type IS NOT OLD.type OR NEW.locator IS NOT OLD.locator OR NEW.created_at IS NOT OLD.created_at"
    c.execute(f"""CREATE TRIGGER native_graph_source_update AFTER UPDATE OF id,type,locator,created_at,enabled ON sources
        WHEN {identity} OR NEW.enabled IS NOT OLD.enabled BEGIN {clock}
        DELETE FROM native_graph_partition WHERE source_id=OLD.id OR cursor_source_id=OLD.id;
        DELETE FROM native_graph_partition WHERE source_id=NEW.id OR cursor_source_id=NEW.id;
        DELETE FROM native_graph_source_lifetime WHERE source_id=OLD.id AND ({identity});
        INSERT OR IGNORE INTO native_graph_source_lifetime VALUES(NEW.id,lower(hex(randomblob(16)))); END""")
    keys="('status','disabled_sources','sources_onboarded')"
    for event,cond in (
        ("INSERT",f"NEW.key IN {keys}"),("DELETE",f"OLD.key IN {keys}"),
        ("UPDATE",f"(OLD.key IN {keys} OR NEW.key IN {keys}) AND (NEW.key IS NOT OLD.key OR NEW.value IS NOT OLD.value OR NEW.updated_at IS NOT OLD.updated_at)"),
    ):
        c.execute(f"CREATE TRIGGER native_graph_policy_{event.lower()} AFTER {event} ON app_state WHEN {cond} BEGIN {clock} DELETE FROM native_graph_partition; END")
    for event in ("INSERT","UPDATE","DELETE"):
        c.execute(f"CREATE TRIGGER native_graph_bucket_policy_{event.lower()} AFTER {event} ON policies BEGIN {clock} DELETE FROM native_graph_partition; END")
    c.execute("INSERT INTO native_graph_schema_seal VALUES(1,?)",(_schema_digest(c),))


def authority_epoch(c):
    return c.execute("SELECT epoch FROM native_graph_authority_clock WHERE singleton=1").fetchone()[0]


def source_lifetime(c,sid):
    r=c.execute("SELECT lifetime FROM native_graph_source_lifetime WHERE source_id=?",(sid,)).fetchone()
    return r[0] if r else None


def _header(c,scope):
    return c.execute("SELECT source_id,cursor_source_id,source_type,bucket,generation,policy,manifest,iteration,coverage,revision,attempt FROM native_graph_partition WHERE id=?",(scope.key,)).fetchone()


def _authority_tuple(a):
    contract=digest([a.manifest,a.entity_kinds,[(r.kind,r.child_kind,r.parent_kind,r.required) for r in a.relation_rules]])
    return (a.source_id,a.cursor_source_id,a.source_type,a.bucket,a.generation,a.policy,contract)


def _valid_authority(c,a):
    if (not all(_text(v) for v in (a.scope.instance,a.scope.schema,a.scope.partition,a.scope.source_lifetime,
                                  a.scope.cursor_lifetime,a.generation,a.source_type,a.bucket))
        or not all(_hex(v) for v in (a.policy,a.manifest))
        or type(a.source_id) is not int or type(a.cursor_source_id) is not int
        or min(a.source_id,a.cursor_source_id)<=0 or a.source_id==a.cursor_source_id
        or source_lifetime(c,a.source_id)!=a.scope.source_lifetime
        or source_lifetime(c,a.cursor_source_id)!=a.scope.cursor_lifetime):
        return False
    if (not 1<=len(a.entity_kinds)<=8 or not 1<=len(a.relation_rules)<=8
        or len(set(a.entity_kinds))!=len(a.entity_kinds)
        or any(type(k) is not str or not LABEL.fullmatch(k) for k in a.entity_kinds)
        or any(r.kind not in RELATIONS or r.child_kind not in a.entity_kinds or r.parent_kind not in a.entity_kinds or type(r.required) is not bool for r in a.relation_rules)
        or len({(r.kind,r.child_kind) for r in a.relation_rules})!=len(a.relation_rules)):
        return False
    rows=c.execute("SELECT id,type,enabled FROM sources WHERE id IN (?,?)",(a.source_id,a.cursor_source_id)).fetchall()
    return len(rows)==2 and all(r[1]==a.source_type and r[2] for r in rows)


def prior_binding(c,scope,node):
    r=c.execute("""SELECT n.rev,n.projection,b.event_id,b.evidence_id,b.proof,p.bucket FROM native_graph_binding b
        JOIN native_graph_node n USING(partition_id,node) JOIN native_graph_partition p ON p.id=b.partition_id
        WHERE b.partition_id=? AND b.node=?""",(scope.key,node)).fetchone()
    if r is None:
        return None
    m=_current_material(c,r[3],r[5])
    return (r[0],r[1],m[0],r[4]) if m and m[0].event_id==r[2] and m[1]==r[4] else None


def _validate(c,a,nodes,edges,bindings):
    if len(nodes)>MAX_NODES or len(edges)>MAX_EDGES or len(bindings)>MAX_NODES:
        raise ValueError("over cap")
    nd={n.key:n for n in nodes}
    if len(nd)!=len(nodes) or any(not _hex(n.key) or not _hex(n.revision) or n.kind not in a.entity_kinds
        or type(n.native_id) is not str or not 0<len(n.native_id.encode())<=4096
        or n.key!=node_key(a.scope,n.kind,n.native_id)
        or (n.projection is not None and not _hex(n.projection)) for n in nodes):
        raise ValueError("invalid node")
    typed={(e.child,e.parent,e.kind) for e in edges}
    if len(typed)!=len(edges) or any(e.child not in nd or e.parent not in nd or e.child==e.parent or e.kind not in RELATIONS for e in edges):
        raise ValueError("invalid edge")
    rules={(r.kind,r.child_kind):r for r in a.relation_rules}
    counts={}
    incoming={k:0 for k in nd};adj={k:[] for k in nd}
    for e in edges:
        rule=rules.get((e.kind,nd[e.child].kind))
        pair=(e.kind,e.child);counts[pair]=counts.get(pair,0)+1
        if rule is None or rule.parent_kind!=nd[e.parent].kind or counts[pair]>1:
            raise ValueError("edge type/cardinality mismatch")
        incoming[e.parent]+=1;adj[e.child].append(e.parent)
    if any(r.required and r.child_kind==n.kind and counts.get((r.kind,n.key),0)!=1 for n in nodes for r in a.relation_rules):
        raise ValueError("missing required relationship")
    q=[k for k,v in incoming.items() if v==0];visited=0
    while q:
        k=q.pop();visited+=1
        for p in adj[k]:
            incoming[p]-=1
            if incoming[p]==0:q.append(p)
    if visited!=len(nd):
        raise ValueError("cycle")
    expected={n.key for n in nodes if n.projection is not None}
    if ({b.node for b in bindings}!=expected or len(bindings)!=len(expected)
        or any(len({getattr(b,f) for b in bindings})!=len(bindings) for f in ("event_id","evidence_id"))):
        raise ValueError("incomplete material coverage")
    for b in bindings:
        m=_current_material(c,b.evidence_id,a.bucket)
        if not m or m[0].event_id!=b.event_id or m[0].source_id!=a.source_id or m[1]!=b.material_proof:
            raise ValueError("unverified material binding")


def publish(c,a,*,expected_iteration,expected_attempt,expected_epoch,nodes,edges,bindings):
    """Owned transaction; host supplied positive root and exact new/prior receipts."""
    _require_write(c)
    old=_header(c,a.scope);prior=old[7] if old else 0
    if (not schema_valid(c) or not _valid_authority(c,a) or expected_epoch!=authority_epoch(c) or expected_iteration!=prior
        or expected_attempt!=(old[10] if old else None) or (old and tuple(old[:7])!=_authority_tuple(a))):
        raise ValueError("authority or iteration mismatch")
    _validate(c,a,nodes,edges,bindings)
    pid=a.scope.key
    rev=digest([sorted((n.key,n.kind,n.revision,n.projection) for n in nodes),sorted((e.child,e.parent,e.kind) for e in edges),
                sorted((b.node,b.event_id,b.evidence_id,b.material_proof) for b in bindings)])
    c.execute("SAVEPOINT native_graph_publish")
    try:
        c.execute("DELETE FROM native_graph_partition WHERE id=?",(pid,))
        c.execute("INSERT INTO native_graph_partition VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",(pid,*_authority_tuple(a),prior+1,"complete",rev,secrets.token_hex(16)))
        c.executemany("INSERT INTO native_graph_node VALUES(?,?,?,?,?)",[(pid,n.key,n.kind,n.revision,n.projection) for n in nodes])
        c.executemany("INSERT INTO native_graph_edge VALUES(?,?,?,?)",[(pid,e.child,e.parent,e.kind) for e in edges])
        c.executemany("INSERT INTO native_graph_binding VALUES(?,?,?,?,?)",[(pid,b.node,b.event_id,b.evidence_id,b.material_proof) for b in bindings])
        c.execute("RELEASE native_graph_publish")
        return rev
    except BaseException:
        c.execute("ROLLBACK TO native_graph_publish");c.execute("RELEASE native_graph_publish")
        raise


def mark_unknown(c,a,*,expected_iteration,expected_attempt,expected_epoch):
    _require_write(c)
    old=_header(c,a.scope)
    if (not old or not schema_valid(c) or not _valid_authority(c,a) or expected_epoch!=authority_epoch(c)
        or tuple(old[:7])!=_authority_tuple(a) or old[7]!=expected_iteration or old[10]!=expected_attempt):
        return False
    c.execute("UPDATE native_graph_partition SET coverage='unknown',iteration=iteration+1,attempt=? WHERE id=?",(secrets.token_hex(16),a.scope.key))
    return True
