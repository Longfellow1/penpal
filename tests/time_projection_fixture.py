"""TEST-ONLY read provider. No production import, registration or recovery authority.

The caller of this synthetic fixture explicitly attests its generation manifest
and controls every writer. A copied same-inode/hostile restore is not supported.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from time import monotonic

from penpal.mcp import auth, tools, trace_rollup as roll
from penpal.search.engine import _NOT_ECHO_SQL, _NOT_SUPERSEDED_SQL
from penpal.store import event_time as et
from penpal.store.db import database_authority_stamp, initialized_db_path
from penpal.store.provenance import view
from penpal.utils.paths import DatabasePathConflict

# Scope first, including the raw join. Stale projected IDs cannot materialize a
# raw row that has moved out of this lane. Unknown eligibility is not exclusion.
SEEK = f"""SELECT p.id, p.utc, p.quality, e.id AS raw_id,
    CASE WHEN typeof(e.ts_start)='text' AND length(CAST(e.ts_start AS BLOB))<=512
         THEN e.ts_start END AS ts_start,
    CASE WHEN COALESCE(length(CAST(e.metadata_json AS BLOB)),0)<=256000
         THEN CASE WHEN e.source_id IS NOT NULL AND e.session_id IS NOT NULL
              AND {_NOT_ECHO_SQL} AND {_NOT_SUPERSEDED_SQL} THEN 1 ELSE 0 END
         END AS eligible,
    CASE WHEN length(CAST(e.content_text AS BLOB))<=? THEN e.content_text END AS text,
    length(CAST(e.content_text AS BLOB)) AS bytes,
    CASE WHEN length(CAST(e.provenance_observation_json AS BLOB))<=256
         THEN e.provenance_observation_json END AS provenance
    FROM event_time_projection p INDEXED BY idx_event_time_scope_utc
    LEFT JOIN raw_events e ON e.id=p.id AND e.source=p.source AND e.bucket=p.bucket
      AND e.event_type=p.event_type
    WHERE p.source=? AND p.bucket=? AND p.generation=? AND p.event_type='semantic_event'
      AND p.utc BETWEEN ? AND ? ORDER BY p.utc,p.id LIMIT ?"""


class FixtureProjectionRead:
    """Use the actual rollup publisher, adding an internal same-call proof.

    Synthetic generation manifest is supplied by the test, not read from
    persisted readiness as self-attestation. Single sequential fixture calls;
    no production protocol, cursor or claim about external restore.
    """

    def __init__(self, generations):
        self.generations = dict(generations)
        self.last_deadline = None
        self.last_proof = None

    def __call__(self, token, client, grant, stamp, sources, since, until, roles, deadline):
        result, proof = self._read(token, client, grant, stamp, sources, since, until, roles, deadline)
        # get_rollup invokes the same provider before and after the tentative
        # audit with the same deadline; proof stays private, never wire fields.
        if result["status"] == "ok":
            if self.last_deadline == deadline and self.last_proof != proof:
                return roll.incomplete()
            self.last_deadline, self.last_proof = deadline, proof
        return result

    def _read(self, token, client, grant, stamp, sources, since, until, roles, deadline):
        path = initialized_db_path()
        if path is None:
            return tools.permission_denied(), None
        conn = sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True, timeout=0.1)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only=ON")
            conn.set_progress_handler(lambda: int(monotonic() >= deadline), 1000)
            conn.execute("BEGIN")
            database_authority_stamp(conn, expected=stamp)
            if auth.check_access(token, client, "read", conn=conn).grant != grant:
                return tools.permission_denied(), None
            cells, scanned, chars_scanned = {}, 0, 0
            proof = hashlib.sha256()

            def stamp_value(value):
                # Delimited exact selected row material, not a global counter.
                proof.update(json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode()+b"\n")

            for source in sorted(set(tools._scope_sources(grant, sources) or [])):
                for bucket in sorted(set(grant.buckets)):
                    generation = self.generations.get((source,bucket))
                    if generation is None:
                        return roll.incomplete(), None
                    state = et.scope_status(conn,source,bucket,generation)
                    if state.get("status") != "ready":
                        return roll.incomplete(), None
                    # Unknown event type could hide relevant coverage; invalid or
                    # unknown semantic time cannot prove a complete interval.
                    # Known non-semantic time failures are not relevant here.
                    scope = (source,bucket,generation)
                    unknown_type = conn.execute("SELECT 1 FROM event_time_projection INDEXED BY idx_event_time_scope_utc "
                        "WHERE source=? AND bucket=? AND generation=? AND event_type IS NULL LIMIT 1", scope).fetchone()
                    unknown_time = conn.execute("SELECT 1 FROM event_time_projection INDEXED BY idx_event_time_scope_utc "
                        "WHERE source=? AND bucket=? AND generation=? AND event_type='semantic_event' AND utc IS NULL LIMIT 1", scope).fetchone()
                    if unknown_type or unknown_time:
                        return roll.incomplete(), None
                    stamp_value(["lane",source,bucket,generation,et.NORMALIZER_VERSION])
                    rows=conn.execute(SEEK,(roll.BYTE_CAP,*scope,since,until,roll.ROW_CAP-scanned+1))
                    for row in rows:
                        scanned += 1
                        if scanned>roll.ROW_CAP or monotonic()>=deadline or row["raw_id"] is None or row["eligible"] is None:
                            return roll.incomplete(),None
                        utc,quality=et.normalize_time(row["ts_start"])
                        if utc!=row["utc"] or quality!=row["quality"]:
                            return roll.incomplete(),None
                        stamp_value([row["id"],utc,quality,row["ts_start"],row["eligible"],
                                     row["text"],row["bytes"],row["provenance"]])
                        if not row["eligible"]:
                            continue
                        observed=view(row["provenance"])
                        if observed["observation_channel"]!="source_record":
                            continue
                        role=observed["source_declared_role"]
                        if roles is not None and role not in roles:
                            continue
                        text=row["text"]
                        if row["bytes"] is not None and (not isinstance(text,str) or row["bytes"]>roll.BYTE_CAP):
                            return roll.incomplete(),None
                        text=text or ""
                        chars_scanned+=len(text)
                        if chars_scanned>roll.CHAR_CAP:
                            return roll.incomplete(),None
                        try:
                            chars=len(tools._redact_text(text))
                            key=(tools._redact_text(source),role,utc[:10],tools._stats_group(row,"length",chars))
                        except Exception:
                            return tools.redaction_failed(),None
                        count,total=cells.get(key,(0,0))
                        cells[key]=(count+1,total+chars)
            if monotonic()>=deadline:
                return roll.incomplete(),None
            database_authority_stamp(conn,expected=stamp)
            return {"status":"ok","coverage":roll.COVERAGE,"author_identity":"unknown","input_action":"unknown",
                    "count":sum(v[0] for v in cells.values()),"character_count":sum(v[1] for v in cells.values()),
                    "groups":[{"source":k[0],"source_declared_role":k[1],"utc_day":k[2],"length":k[3],
                               "count":v[0],"character_count":v[1]} for k,v in sorted(cells.items())]},proof.hexdigest()
        except DatabasePathConflict:
            return tools.permission_denied(),None
        except (sqlite3.Error, ValueError, TypeError):
            return roll.incomplete(),None
        finally:
            conn.close()
