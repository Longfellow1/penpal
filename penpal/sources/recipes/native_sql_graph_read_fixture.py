"""Explicit synthetic host freshness and independent visibility witness adapter.

The host fixture, not capture bucket, attests structural nodes and edges.
No actual installed producer or external restore authority is established.
"""
from __future__ import annotations

from contextlib import closing
import hashlib
import os
import sqlite3

from penpal.sources.native_graph_capture import Validation,fixture_pin_matches,qualify_material_event,check_no_legacy_material,MaterialIdentityProbeBudget
from penpal.sources.recipes.native_sql_graph_capture import SqlGraphFixtureSession,_root_coverage
from penpal.sources.recipes.native_sql_fixture import _file_stamp
from penpal.sources.sink import redact_event,semantic_event_to_raw_event
from penpal.store.buckets import resolve_for_event
from penpal.store.db import database_authority_stamp
from penpal.store.native_graph_read_types import FixtureReadOracle,MaterialStamp,SourceReadProof,VisibilityWitness
from penpal.store.native_graph_v46 import Node,Edge,node_key


class FixtureSourceReadOracle(FixtureReadOracle):
    """Trusted in-process synthetic oracle, never registered with MCP."""
    def __init__(self,session,visibility):
        if type(session) is not SqlGraphFixtureSession:
            raise ValueError("explicit isolated source session required")
        self.session=session
        self.visibility=visibility

    def __call__(self,dest,grant):
        if os.environ.get("PENPAL_ISOLATED")!="1" or not dest.in_transaction:
            return None
        s=self.session
        try:
            database_authority_stamp(dest,expected=s.destination)
            if (s._source_path_state() is not Validation.VALID or not s._generation_valid() or not s._recipe_valid()):
                return None
            current=s.probe._authority(dest)
            if current is None or s._authority(dest,current)!=s.authority:
                return None
            a=s.authority
            if not fixture_pin_matches(dest,s.instance_pin):return None
            if a.bucket not in grant.buckets or (grant.sources is not None and a.source_type not in grant.sources):
                return None
            uri=s.probe.path.resolve().as_uri()+"?mode=ro"
            with closing(sqlite3.connect(uri,uri=True,timeout=.1)) as src:
                src.row_factory=sqlite3.Row
                src.execute("PRAGMA query_only=ON")
                before=src.execute("PRAGMA data_version").fetchone()[0]
                src.execute("BEGIN")
                try:
                    packet=(s.probe._acquire_material(src,current,raise_sqlite_errors=True)
                            if _root_coverage(src,current[0],current[1],s.request.partition,
                                              whole_cursor_scope=s.request.cursor_scope=="whole_source") else None)
                finally:
                    src.rollback()
                if (packet is None or s._source_path_state() is not Validation.VALID
                    or _file_stamp(s.probe.path)!=current[-1]
                    or src.execute("PRAGMA data_version").fetchone()[0]!=before
                    or s.probe._authority(dest)!=current or not s._generation_valid() or not s._recipe_valid()):
                    return None
                obs,material,_=packet
                if (obs.snapshot.scope!=current[3] or obs.policy_revision!=a.policy
                    or obs.material_source_id!=a.source_id or obs.cursor_source_id!=a.cursor_source_id):
                    return None
                nodes=tuple(Node(node_key(a.scope,r.key.entity,r.key.native_id),r.key.entity,r.version_digest,
                                 r.key.native_id,r.projection_sha256) for r in obs.snapshot.rows)
                edges=tuple(Edge(node_key(a.scope,e.child.entity,e.child.native_id),
                                 node_key(a.scope,e.parent.entity,e.parent.native_id),e.relation_type)
                            for e in obs.snapshot.edges)
                stamps=[]
                probe=MaterialIdentityProbeBudget()
                for key,event in material:
                    qualified=qualify_material_event(a,node_key(a.scope,key.entity,key.native_id),event,s.request.material_identity)
                    if s.request.material_identity=="partition_v1":check_no_legacy_material(dest,a,event,qualified,probe)
                    event=redact_event(qualified)
                    raw=semantic_event_to_raw_event(event,source_id=a.source_id,include_named_entities=False)
                    bucket=resolve_for_event(dest,raw.source,raw.app_name,raw.process_name,metadata_json=raw.metadata_json,
                                             ts_start=raw.ts_start,window_title=raw.window_title)
                    stamps.append(MaterialStamp(node_key(a.scope,key.entity,key.native_id),event.source,event.source_locator,
                                  event.external_id,event.evidence_locator,event.evidence_line,raw.content_hash,
                                  hashlib.sha256((event.intent or "").encode()).hexdigest(),bucket))
                # Independent explicit fixture visibility; caller must supply
                # authorized nodes/edges for this grant. No fallback inference.
                witness=self.visibility(grant,a,obs.snapshot)
                if type(witness) is not VisibilityWitness:
                    return None
                # The visibility oracle can perform work; recheck afterwards.
                if (s._source_path_state() is not Validation.VALID or _file_stamp(s.probe.path)!=current[-1]
                    or src.execute("PRAGMA data_version").fetchone()[0]!=before
                    or not s._generation_valid() or not s._recipe_valid() or s.probe._authority(dest)!=current):
                    return None
                return SourceReadProof(a,nodes,edges,tuple(stamps),witness)
        except (sqlite3.Error,ValueError,RuntimeError,OSError,TypeError):
            return None
