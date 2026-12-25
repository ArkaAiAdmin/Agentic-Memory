"""Native routing for IDE ``amiSync`` and typed REST entity writes.

Routes non-note entities synced from ``agentic-memory-ide`` directly into
their native kernel SQLite tables instead of polluting ``memories`` and
``memories_fts`` with synthetic ``"[Belief] ..."`` / ``"[Skill] ..."`` notes:

  * ``belief``    -> ``kg_facts`` + ``belief_assertions``
  * ``skill``     -> ``memory_skills``
  * ``kg_entity`` -> ``kg_entities``
  * ``kg_edge``   -> ``kg_edges`` (resolving/upserting endpoints in ``kg_entities``)
  * ``kg_fact``   -> ``kg_facts``

The router is idempotent and handles ``op == "delete"`` gracefully.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import sqlite3
import time
from typing import Any

logger = logging.getLogger(__name__)

SUPPORTED_AMI_SYNC_KINDS = frozenset({
    "belief",
    "skill",
    "kg_entity",
    "kg_edge",
    "kg_fact",
})

SUPPORTED_AMI_SYNC_OPS = frozenset({"upsert", "delete"})

VALID_BELIEF_STATUSES = frozenset({"active", "retracted", "deprecated", "unconfirmed"})


class AmiSyncConflictError(Exception):
    """Raised when an amiSync write conflicts with another tenant's unique key."""


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table,),
    ).fetchone()
    return row is not None


def _table_has_column(conn: sqlite3.Connection, table: str, column: str) -> bool:
    if not table or not table.replace("_", "").isalnum():
        return False
    if not column or not column.replace("_", "").isalnum():
        return False
    try:
        rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    except sqlite3.Error:
        return False
    return any(r[1] == column for r in rows)


def _exec_ddl_no_commit(conn: sqlite3.Connection, sql_script: str) -> None:
    """Execute semicolon-separated DDL statements without ``executescript()``.

    Unlike ``sqlite3.Connection.executescript()``, calling ``conn.execute()``
    per statement preserves any active caller transaction.
    """
    for raw_stmt in sql_script.split(";"):
        stmt = raw_stmt.strip()
        if stmt:
            conn.execute(stmt)


def _parse_finite_float(
    raw: Any,
    field: str,
    *,
    default: float = 1.0,
    min_value: float | None = None,
    max_value: float | None = None,
) -> float:
    if raw is None:
        val = default
    elif isinstance(raw, bool):
        raise ValueError(f"{field} must be a finite number, not boolean")
    else:
        try:
            val = float(raw)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{field} must be a finite number") from exc
    if not math.isfinite(val):
        raise ValueError(f"{field} must be finite")
    if min_value is not None and val < min_value:
        raise ValueError(f"{field} must be >= {min_value}")
    if max_value is not None and val > max_value:
        raise ValueError(f"{field} must be <= {max_value}")
    return val


def _validate_belief_status(raw: Any) -> str:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return "active"
    status = str(raw).strip().lower()
    if status not in VALID_BELIEF_STATUSES:
        valid_list = ", ".join(sorted(VALID_BELIEF_STATUSES))
        raise ValueError(f"invalid belief_status {raw!r}; expected one of: {valid_list}")
    return status


def _parse_entity_id_int(raw: Any, field: str) -> int | None:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None
    if isinstance(raw, bool):
        raise ValueError(f"{field} must not be a boolean")
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str):
        s = raw.strip()
        if s.isdigit():
            return int(s)
    return None


def _existing_memory_id(conn: sqlite3.Connection, mem_id: Any, tenant_id: str) -> str | None:
    if not isinstance(mem_id, str) or not mem_id.strip():
        return None
    mid = mem_id.strip()
    if not _table_exists(conn, "memories"):
        return None
    row = conn.execute(
        "SELECT id FROM memories WHERE id = ? AND tenant_id = ?",
        (mid, tenant_id),
    ).fetchone()
    return str(row[0]) if row else None


def _compute_entity_fingerprint(name: str, entity_type: str, description: str = "") -> str:
    try:
        from knowledge_graph.kg_crdt import _compute_fingerprint as _cfp
        return _cfp(name, entity_type, description)
    except Exception:
        key = f"{name.lower().strip()}|{entity_type.lower().strip()}|{description.lower().strip()}"
        return hashlib.sha256(key.encode("utf-8")).hexdigest()[:32]


def _ensure_kg_tables(conn: sqlite3.Connection) -> None:
    conn.execute(
        """CREATE TABLE IF NOT EXISTS kg_entities (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            name         TEXT    NOT NULL,
            entity_type  TEXT,
            mentions     INTEGER DEFAULT 1,
            created_at   TEXT,
            updated_at   TEXT,
            community_id INTEGER DEFAULT 0,
            betweenness  REAL    DEFAULT 0.0,
            fingerprint  TEXT,
            inception_at TEXT,
            tenant_id    TEXT NOT NULL DEFAULT 'default',
            UNIQUE(tenant_id, fingerprint)
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS kg_edges (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            source_id  INTEGER REFERENCES kg_entities(id) ON DELETE SET NULL,
            target_id  INTEGER REFERENCES kg_entities(id) ON DELETE SET NULL,
            relation   TEXT NOT NULL DEFAULT 'related_to',
            weight     REAL DEFAULT 1.0,
            created_at TEXT,
            valid_at   TEXT,
            invalid_at TEXT,
            tenant_id  TEXT NOT NULL DEFAULT 'default',
            UNIQUE(source_id, target_id, relation)
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS kg_facts (
            id                     INTEGER PRIMARY KEY AUTOINCREMENT,
            subject                TEXT NOT NULL,
            predicate              TEXT NOT NULL,
            object                 TEXT NOT NULL,
            confidence             REAL DEFAULT 1.0,
            locked                 INTEGER DEFAULT 0,
            first_seen             REAL,
            last_seen              REAL,
            mention_count          INTEGER DEFAULT 1,
            source_memory          TEXT,
            context                TEXT,
            subject_entity_id      INTEGER REFERENCES kg_entities(id) ON DELETE SET NULL,
            object_entity_id       INTEGER REFERENCES kg_entities(id) ON DELETE SET NULL,
            event_time             REAL,
            event_time_granularity TEXT,
            transaction_time       REAL,
            valid_at               REAL,
            invalid_at             REAL,
            superseded_by          INTEGER REFERENCES kg_facts(id) ON DELETE SET NULL,
            supersedes             INTEGER REFERENCES kg_facts(id) ON DELETE SET NULL,
            contradiction_score    REAL DEFAULT 0.0,
            invalidation_reason    TEXT,
            belief_status          TEXT DEFAULT 'active',
            epistemic_source       TEXT DEFAULT 'agent',
            asserting_agent_id     TEXT,
            evidence_chain         TEXT,
            embedding              BLOB,
            fact_type              TEXT DEFAULT 'observation',
            is_entailed            BOOLEAN DEFAULT 0,
            tenant_id              TEXT NOT NULL DEFAULT 'default',
            UNIQUE(subject, predicate, object)
        )"""
    )


def _upsert_kg_entity(
    conn: sqlite3.Connection,
    payload: dict[str, Any],
    *,
    tenant_id: str,
    fallback_name: str = "",
) -> tuple[int, str]:
    _ensure_kg_tables(conn)
    name = str(payload.get("name") or fallback_name).strip()
    if not name:
        raise ValueError("kg_entity requires a non-empty name")
    entity_type = str(
        payload.get("entity_type") or payload.get("entityType") or "entity"
    ).strip() or "entity"
    mentions = payload.get("mentions", 1)
    if isinstance(mentions, bool):
        raise ValueError("mentions must not be a boolean")
    try:
        mentions_int = max(1, int(mentions))
    except (TypeError, ValueError):
        mentions_int = 1
    description = str(payload.get("description") or "").strip()
    fp = str(payload.get("fingerprint") or "").strip() or _compute_entity_fingerprint(
        name, entity_type, description
    )

    row = conn.execute(
        "SELECT id FROM kg_entities WHERE fingerprint = ? AND tenant_id = ?",
        (fp, tenant_id),
    ).fetchone()
    if not row:
        row = conn.execute(
            "SELECT id FROM kg_entities WHERE LOWER(name) = ? AND LOWER(entity_type) = ? AND tenant_id = ?",
            (name.lower(), entity_type.lower(), tenant_id),
        ).fetchone()

    if row:
        eid = int(row[0])
        conn.execute(
            "UPDATE kg_entities "
            "SET entity_type = ?, mentions = MAX(mentions, ?), fingerprint = COALESCE(fingerprint, ?), "
            "updated_at = datetime('now') "
            "WHERE id = ? AND tenant_id = ?",
            (entity_type, mentions_int, fp, eid, tenant_id),
        )
        return eid, name

    cur = conn.execute(
        "INSERT INTO kg_entities (name, entity_type, mentions, fingerprint, created_at, updated_at, tenant_id) "
        "VALUES (?, ?, ?, ?, datetime('now'), datetime('now'), ?)",
        (name, entity_type, mentions_int, fp, tenant_id),
    )
    if cur.lastrowid is None:
        raise RuntimeError("failed to insert kg_entity")
    return int(cur.lastrowid), name


def _resolve_edge_endpoint(
    conn: sqlite3.Connection,
    raw_id: Any,
    name: str,
    *,
    field_id: str,
    field_name: str,
    tenant_id: str,
) -> int:
    parsed_id = _parse_entity_id_int(raw_id, field_id)
    if parsed_id is not None and conn.execute(
        "SELECT 1 FROM kg_entities WHERE id = ? AND tenant_id = ?",
        (parsed_id, tenant_id),
    ).fetchone():
        return parsed_id
    if name:
        existing = conn.execute(
            "SELECT id FROM kg_entities WHERE LOWER(name) = ? AND tenant_id = ? "
            "ORDER BY id ASC LIMIT 1",
            (name.lower(), tenant_id),
        ).fetchone()
        if existing:
            return int(existing[0])
        eid, _ = _upsert_kg_entity(
            conn, {"name": name, "entity_type": "entity"}, tenant_id=tenant_id
        )
        return eid
    raise ValueError(f"kg_edge requires {field_id} or {field_name}")


def _upsert_kg_edge(
    conn: sqlite3.Connection,
    payload: dict[str, Any],
    *,
    tenant_id: str,
) -> tuple[int, int, int]:
    _ensure_kg_tables(conn)
    src_id_raw = payload.get("source_id") if "source_id" in payload else payload.get("sourceId")
    dst_id_raw = payload.get("target_id") if "target_id" in payload else payload.get("targetId")
    src_name = str(payload.get("source_name") or payload.get("sourceName") or "").strip()
    dst_name = str(payload.get("target_name") or payload.get("targetName") or "").strip()

    src_id = _resolve_edge_endpoint(
        conn, src_id_raw, src_name,
        field_id="source_id", field_name="source_name", tenant_id=tenant_id,
    )
    dst_id = _resolve_edge_endpoint(
        conn, dst_id_raw, dst_name,
        field_id="target_id", field_name="target_name", tenant_id=tenant_id,
    )

    relation = str(payload.get("relation") or "related_to").strip() or "related_to"
    weight = _parse_finite_float(payload.get("weight"), "weight", default=1.0, min_value=0.0)

    row = conn.execute(
        "SELECT id FROM kg_edges WHERE source_id = ? AND target_id = ? AND relation = ? AND tenant_id = ?",
        (src_id, dst_id, relation, tenant_id),
    ).fetchone()
    if row:
        edge_id = int(row[0])
        conn.execute(
            "UPDATE kg_edges SET weight = ?, invalid_at = NULL WHERE id = ? AND tenant_id = ?",
            (weight, edge_id, tenant_id),
        )
        return edge_id, src_id, dst_id

    cur = conn.execute(
        "INSERT INTO kg_edges (source_id, target_id, relation, weight, created_at, valid_at, tenant_id) "
        "VALUES (?, ?, ?, ?, datetime('now'), datetime('now'), ?)",
        (src_id, dst_id, relation, weight, tenant_id),
    )
    if cur.lastrowid is None:
        raise RuntimeError("failed to insert kg_edge")
    return int(cur.lastrowid), src_id, dst_id


def _upsert_kg_fact(
    conn: sqlite3.Connection,
    payload: dict[str, Any],
    *,
    tenant_id: str,
    entity_id: str = "",
    allow_belief_fallback: bool = False,
) -> int:
    _ensure_kg_tables(conn)
    subject = str(payload.get("subject") or "").strip()
    predicate = str(payload.get("predicate") or "").strip()
    obj = str(payload.get("object") or "").strip()

    if not subject or not predicate or not obj:
        # Only allow synthetic SPO placeholders for belief-only sync payloads.
        if allow_belief_fallback and entity_id:
            subject = subject or f"belief:{entity_id}"
            predicate = predicate or "asserts"
            obj = obj or str(payload.get("rationale") or entity_id).strip()
        else:
            raise ValueError("kg_fact requires non-empty subject, predicate, and object")

    confidence = _parse_finite_float(
        payload.get("confidence"), "confidence", default=1.0, min_value=0.0, max_value=1.0
    )
    belief_status = _validate_belief_status(
        payload.get("belief_status") if "belief_status" in payload else payload.get("beliefStatus")
    )
    epistemic_source = str(
        payload.get("epistemic_source") or payload.get("epistemicSource") or "agent"
    ).strip() or "agent"
    asserting_agent_id = payload.get("asserting_agent_id") or payload.get("assertingAgentId")
    context = payload.get("context") or payload.get("rationale")
    source_memory = _existing_memory_id(
        conn, payload.get("source_memory") or payload.get("sourceMemory") or payload.get("memory_id"),
        tenant_id,
    )
    now = time.time()

    row = conn.execute(
        "SELECT id, tenant_id FROM kg_facts WHERE subject = ? AND predicate = ? AND object = ?",
        (subject, predicate, obj),
    ).fetchone()
    if row:
        fid = int(row[0])
        existing_tenant = str(row[1] or "default")
        if existing_tenant != tenant_id:
            raise AmiSyncConflictError("kg_fact SPO triple collides with another tenant")
        conn.execute(
            "UPDATE kg_facts SET confidence = ?, last_seen = ?, mention_count = mention_count + 1, "
            "belief_status = ?, epistemic_source = ?, asserting_agent_id = COALESCE(?, asserting_agent_id), "
            "context = COALESCE(?, context), source_memory = COALESCE(?, source_memory) "
            "WHERE id = ? AND tenant_id = ?",
            (
                confidence, now, belief_status, epistemic_source,
                asserting_agent_id, context, source_memory, fid, tenant_id,
            ),
        )
        return fid

    cur = conn.execute(
        "INSERT INTO kg_facts ("
        "subject, predicate, object, confidence, first_seen, last_seen, mention_count, "
        "source_memory, context, belief_status, epistemic_source, asserting_agent_id, tenant_id"
        ") VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?)",
        (
            subject, predicate, obj, confidence, now, now,
            source_memory, context, belief_status, epistemic_source, asserting_agent_id, tenant_id,
        ),
    )
    if cur.lastrowid is None:
        raise RuntimeError("failed to insert kg_fact")
    return int(cur.lastrowid)


def _upsert_belief(
    conn: sqlite3.Connection,
    payload: dict[str, Any],
    *,
    tenant_id: str,
    entity_id: str = "",
) -> tuple[int, int]:
    _ensure_kg_tables(conn)
    if not _table_exists(conn, "belief_assertions"):
        from belief.belief_schema import _BELIEF_SCHEMA_SQL
        _exec_ddl_no_commit(conn, _BELIEF_SCHEMA_SQL)

    confidence = _parse_finite_float(
        payload.get("confidence"), "confidence", default=1.0, min_value=0.0, max_value=1.0
    )
    belief_status = _validate_belief_status(
        payload.get("belief_status") if "belief_status" in payload else payload.get("beliefStatus")
    )
    fact_id = _upsert_kg_fact(
        conn, payload, tenant_id=tenant_id, entity_id=entity_id, allow_belief_fallback=True
    )

    epistemic_source = str(
        payload.get("epistemic_source") or payload.get("epistemicSource") or "agent"
    ).strip() or "agent"
    certainty_tier = str(
        payload.get("certainty_tier") or payload.get("certaintyTier") or "likely"
    ).strip() or "likely"
    asserting_agent_id = payload.get("asserting_agent_id") or payload.get("assertingAgentId")
    rationale = payload.get("rationale")
    evidence_raw = payload.get("evidence_chain") if "evidence_chain" in payload else payload.get("evidenceChain")
    evidence_chain: list[int] | None = None
    if isinstance(evidence_raw, list):
        evidence_chain = [
            int(x) for x in evidence_raw
            if not isinstance(x, bool) and isinstance(x, (int, str)) and str(x).isdigit()
        ]
    elif isinstance(evidence_raw, str) and evidence_raw.strip():
        try:
            parsed = json.loads(evidence_raw)
            if isinstance(parsed, list):
                evidence_chain = [
                    int(x) for x in parsed
                    if not isinstance(x, bool) and isinstance(x, (int, str)) and str(x).isdigit()
                ]
        except json.JSONDecodeError:
            evidence_chain = None

    memory_id = _existing_memory_id(
        conn, payload.get("memory_id") or payload.get("memoryId"), tenant_id
    )

    from belief.belief_lifecycle import ensure_belief_assertion
    belief_id = ensure_belief_assertion(
        conn,
        fact_id=fact_id,
        memory_id=memory_id,
        belief_status=belief_status,
        confidence=confidence,
        epistemic_source=epistemic_source,
        asserting_agent_id=asserting_agent_id,
        evidence_chain=evidence_chain,
        rationale=rationale,
        certainty_tier=certainty_tier,
        tenant_id=tenant_id,
    )
    if belief_id is None:
        raise RuntimeError("failed to persist belief_assertion")
    return int(belief_id), fact_id


def _upsert_skill(
    conn: sqlite3.Connection,
    payload: dict[str, Any],
    *,
    tenant_id: str,
    entity_id: str = "",
) -> tuple[int, str]:
    if not _table_exists(conn, "memory_skills"):
        _exec_ddl_no_commit(
            conn,
            """CREATE TABLE IF NOT EXISTS "memory_skills" (
                id               INTEGER PRIMARY KEY AUTOINCREMENT,
                name             TEXT NOT NULL UNIQUE,
                source_memory_id TEXT,
                topic            TEXT,
                description      TEXT,
                triggers         TEXT DEFAULT '[]',
                steps            TEXT DEFAULT '[]',
                content_hash     TEXT,
                hit_count        INTEGER DEFAULT 0,
                fitness_score    REAL DEFAULT 1.0,
                last_used_at     REAL,
                epistemic_source TEXT NOT NULL DEFAULT 'agent',
                hit_vector       TEXT DEFAULT '{}',
                last_used_vector TEXT DEFAULT '{}',
                logical_clock    INTEGER DEFAULT 0,
                tenant_id        TEXT NOT NULL DEFAULT 'default',
                created_at       REAL NOT NULL,
                updated_at       REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_memory_skills_topic ON "memory_skills"(topic);
            CREATE INDEX IF NOT EXISTS idx_memory_skills_hit ON "memory_skills"(hit_count DESC);
            CREATE INDEX IF NOT EXISTS idx_memory_skills_tenant ON "memory_skills"(tenant_id);""",
        )

    name = str(payload.get("name") or entity_id).strip()
    if not name:
        raise ValueError("skill requires a non-empty name")
    topic = str(payload.get("topic") or "general").strip() or "general"
    description = str(payload.get("description") or "").strip()

    triggers_raw = payload.get("triggers", [])
    if isinstance(triggers_raw, str):
        try:
            triggers_raw = json.loads(triggers_raw)
        except json.JSONDecodeError:
            triggers_raw = [t.strip() for t in triggers_raw.split(",") if t.strip()]
    triggers_json = json.dumps(triggers_raw if isinstance(triggers_raw, list) else [])

    steps_raw = payload.get("steps", [])
    if isinstance(steps_raw, str):
        try:
            steps_raw = json.loads(steps_raw)
        except json.JSONDecodeError:
            steps_raw = [steps_raw] if steps_raw.strip() else []
    steps_json = json.dumps(steps_raw if isinstance(steps_raw, list) else [])

    content_hash = str(payload.get("content_hash") or payload.get("contentHash") or "").strip()
    if not content_hash:
        digest_src = f"{name}|{topic}|{description}|{triggers_json}|{steps_json}"
        content_hash = hashlib.sha256(digest_src.encode("utf-8")).hexdigest()[:32]

    source_memory_id = _existing_memory_id(
        conn, payload.get("source_memory_id") or payload.get("sourceMemoryId"), tenant_id
    )
    now = time.time()
    has_tenant = _table_has_column(conn, "memory_skills", "tenant_id")

    if has_tenant:
        row = conn.execute(
            "SELECT id, tenant_id FROM memory_skills WHERE name = ?",
            (name,),
        ).fetchone()
        if row:
            sid = int(row[0])
            existing_tenant = str(row[1] or "default")
            if existing_tenant != tenant_id:
                raise AmiSyncConflictError("skill name collides with another tenant")
            conn.execute(
                "UPDATE memory_skills "
                "SET source_memory_id = COALESCE(?, source_memory_id), topic = ?, description = ?, "
                "triggers = ?, steps = ?, content_hash = ?, updated_at = ? "
                "WHERE id = ? AND tenant_id = ?",
                (
                    source_memory_id, topic, description, triggers_json, steps_json,
                    content_hash, now, sid, tenant_id,
                ),
            )
            return sid, name

        cur = conn.execute(
            "INSERT INTO memory_skills "
            "(name, source_memory_id, topic, description, triggers, steps, content_hash, "
            "created_at, updated_at, tenant_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                name, source_memory_id, topic, description, triggers_json, steps_json,
                content_hash, now, now, tenant_id,
            ),
        )
        if cur.lastrowid is None:
            raise RuntimeError("failed to insert memory_skill")
        return int(cur.lastrowid), name

    # Legacy DB without tenant_id column.
    row = conn.execute(
        "SELECT id FROM memory_skills WHERE name = ?",
        (name,),
    ).fetchone()
    if row:
        sid = int(row[0])
        conn.execute(
            "UPDATE memory_skills "
            "SET source_memory_id = COALESCE(?, source_memory_id), topic = ?, description = ?, "
            "triggers = ?, steps = ?, content_hash = ?, updated_at = ? "
            "WHERE id = ?",
            (source_memory_id, topic, description, triggers_json, steps_json, content_hash, now, sid),
        )
        return sid, name

    cur = conn.execute(
        "INSERT INTO memory_skills "
        "(name, source_memory_id, topic, description, triggers, steps, content_hash, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (name, source_memory_id, topic, description, triggers_json, steps_json, content_hash, now, now),
    )
    if cur.lastrowid is None:
        raise RuntimeError("failed to insert memory_skill")
    return int(cur.lastrowid), name


def route_ami_sync(
    conn: sqlite3.Connection,
    entity_kind: str,
    payload: dict[str, Any],
    *,
    op: str = "upsert",
    entity_id: str = "",
    tenant_id: str = "default",
) -> dict[str, Any]:
    """Route a non-note ``amiSync`` or typed entity payload to its native table.

    Never writes to ``memories`` or ``memories_fts``.
    """
    kind = str(entity_kind or "").strip().lower()
    if kind not in SUPPORTED_AMI_SYNC_KINDS:
        raise ValueError(f"unsupported amiSync entityKind: {entity_kind!r}")
    if not isinstance(payload, dict):
        raise ValueError("amiSync payload must be a JSON object")

    norm_op = str(op or "upsert").strip().lower()
    if norm_op not in SUPPORTED_AMI_SYNC_OPS:
        raise ValueError(f"unsupported amiSync op: {op!r}")
    if norm_op == "delete":
        return _handle_delete(conn, kind, payload, entity_id=entity_id, tenant_id=tenant_id)

    if kind == "belief":
        bid, fid = _upsert_belief(conn, payload, tenant_id=tenant_id, entity_id=entity_id)
        return {
            "id": str(bid),
            "fact_id": fid,
            "entity_kind": "belief",
            "table": "belief_assertions",
            "status": "synced",
            "routed": True,
        }
    if kind == "skill":
        sid, name = _upsert_skill(conn, payload, tenant_id=tenant_id, entity_id=entity_id)
        return {
            "id": str(sid),
            "name": name,
            "entity_kind": "skill",
            "table": "memory_skills",
            "status": "synced",
            "routed": True,
        }
    if kind == "kg_entity":
        eid, name = _upsert_kg_entity(conn, payload, tenant_id=tenant_id, fallback_name=entity_id)
        return {
            "id": str(eid),
            "name": name,
            "entity_kind": "kg_entity",
            "table": "kg_entities",
            "status": "synced",
            "routed": True,
        }
    if kind == "kg_edge":
        edge_id, src_id, dst_id = _upsert_kg_edge(conn, payload, tenant_id=tenant_id)
        return {
            "id": str(edge_id),
            "source_id": src_id,
            "target_id": dst_id,
            "entity_kind": "kg_edge",
            "table": "kg_edges",
            "status": "synced",
            "routed": True,
        }
    # kg_fact
    fid = _upsert_kg_fact(
        conn, payload, tenant_id=tenant_id, entity_id=entity_id, allow_belief_fallback=False
    )
    return {
        "id": str(fid),
        "entity_kind": "kg_fact",
        "table": "kg_facts",
        "status": "synced",
        "routed": True,
    }


def _retract_belief_by_fact_id(
    conn: sqlite3.Connection, fact_id: int, tenant_id: str, now: float
) -> int:
    cur = conn.execute(
        "UPDATE belief_assertions SET belief_status = 'retracted', updated_at = ? "
        "WHERE fact_id = ? AND tenant_id = ?",
        (now, fact_id, tenant_id),
    )
    deleted = cur.rowcount or 0
    if _table_exists(conn, "kg_facts"):
        conn.execute(
            "UPDATE kg_facts SET belief_status = 'retracted' WHERE id = ? AND tenant_id = ?",
            (fact_id, tenant_id),
        )
    return deleted


def _handle_delete(
    conn: sqlite3.Connection,
    kind: str,
    payload: dict[str, Any],
    *,
    entity_id: str,
    tenant_id: str,
) -> dict[str, Any]:
    target = str(entity_id or payload.get("id") or "").strip()
    deleted = 0
    now = time.time()
    if kind == "belief" and _table_exists(conn, "belief_assertions"):
        table = "belief_assertions"
        fact_id_raw = payload.get("fact_id") if "fact_id" in payload else payload.get("factId")
        fact_id = _parse_entity_id_int(fact_id_raw, "fact_id")
        subject = str(payload.get("subject") or "").strip()
        predicate = str(payload.get("predicate") or "").strip()
        obj = str(payload.get("object") or "").strip()

        if target.isdigit():
            row = conn.execute(
                "SELECT fact_id FROM belief_assertions WHERE id = ? AND tenant_id = ?",
                (int(target), tenant_id),
            ).fetchone()
            if row:
                cur = conn.execute(
                    "UPDATE belief_assertions SET belief_status = 'retracted', updated_at = ? "
                    "WHERE id = ? AND tenant_id = ?",
                    (now, int(target), tenant_id),
                )
                deleted = cur.rowcount or 0
                if row[0] is not None and _table_exists(conn, "kg_facts"):
                    conn.execute(
                        "UPDATE kg_facts SET belief_status = 'retracted' "
                        "WHERE id = ? AND tenant_id = ?",
                        (int(row[0]), tenant_id),
                    )
        elif fact_id is not None:
            deleted = _retract_belief_by_fact_id(conn, fact_id, tenant_id, now)
        elif subject and predicate and obj and _table_exists(conn, "kg_facts"):
            frow = conn.execute(
                "SELECT id FROM kg_facts WHERE subject = ? AND predicate = ? AND object = ? "
                "AND tenant_id = ?",
                (subject, predicate, obj, tenant_id),
            ).fetchone()
            if frow:
                deleted = _retract_belief_by_fact_id(conn, int(frow[0]), tenant_id, now)
        elif target and _table_exists(conn, "kg_facts"):
            frows = conn.execute(
                "SELECT id FROM kg_facts WHERE subject = ? AND predicate = 'asserts' "
                "AND tenant_id = ?",
                (f"belief:{target}", tenant_id),
            ).fetchall()
            for frow in frows:
                deleted += _retract_belief_by_fact_id(conn, int(frow[0]), tenant_id, now)
    elif kind == "skill" and _table_exists(conn, "memory_skills"):
        has_tenant = _table_has_column(conn, "memory_skills", "tenant_id")
        if target.isdigit():
            if has_tenant:
                cur = conn.execute(
                    "DELETE FROM memory_skills WHERE id = ? AND tenant_id = ?",
                    (int(target), tenant_id),
                )
            else:
                cur = conn.execute("DELETE FROM memory_skills WHERE id = ?", (int(target),))
        else:
            name = str(payload.get("name") or target).strip()
            if not name:
                cur = None
            elif has_tenant:
                cur = conn.execute(
                    "DELETE FROM memory_skills WHERE name = ? AND tenant_id = ?",
                    (name, tenant_id),
                )
            else:
                cur = conn.execute("DELETE FROM memory_skills WHERE name = ?", (name,))
        deleted = (cur.rowcount or 0) if cur is not None else 0
        table = "memory_skills"
    elif kind == "kg_entity" and _table_exists(conn, "kg_entities"):
        table = "kg_entities"
        if target.isdigit():
            cur = conn.execute(
                "DELETE FROM kg_entities WHERE id = ? AND tenant_id = ?",
                (int(target), tenant_id),
            )
            deleted = cur.rowcount or 0
        else:
            fp = str(payload.get("fingerprint") or "").strip()
            name = str(payload.get("name") or target).strip()
            etype = str(payload.get("entity_type") or payload.get("entityType") or "").strip()
            if fp:
                cur = conn.execute(
                    "DELETE FROM kg_entities WHERE fingerprint = ? AND tenant_id = ?",
                    (fp, tenant_id),
                )
                deleted = cur.rowcount or 0
            elif name and etype:
                cur = conn.execute(
                    "DELETE FROM kg_entities WHERE LOWER(name) = ? AND LOWER(entity_type) = ? "
                    "AND tenant_id = ?",
                    (name.lower(), etype.lower(), tenant_id),
                )
                deleted = cur.rowcount or 0
            elif name:
                cur = conn.execute(
                    "DELETE FROM kg_entities WHERE LOWER(name) = ? AND tenant_id = ?",
                    (name.lower(), tenant_id),
                )
                deleted = cur.rowcount or 0
    elif kind == "kg_edge" and _table_exists(conn, "kg_edges"):
        table = "kg_edges"
        if target.isdigit():
            cur = conn.execute(
                "DELETE FROM kg_edges WHERE id = ? AND tenant_id = ?",
                (int(target), tenant_id),
            )
            deleted = cur.rowcount or 0
        else:
            relation = str(payload.get("relation") or "").strip()
            src_id_raw = payload.get("source_id") if "source_id" in payload else payload.get("sourceId")
            dst_id_raw = payload.get("target_id") if "target_id" in payload else payload.get("targetId")
            src_id = _parse_entity_id_int(src_id_raw, "source_id")
            dst_id = _parse_entity_id_int(dst_id_raw, "target_id")
            src_name = str(payload.get("source_name") or payload.get("sourceName") or "").strip()
            dst_name = str(payload.get("target_name") or payload.get("targetName") or "").strip()
            if src_id is None and src_name and _table_exists(conn, "kg_entities"):
                srow = conn.execute(
                    "SELECT id FROM kg_entities WHERE LOWER(name) = ? AND tenant_id = ? "
                    "ORDER BY id ASC LIMIT 1",
                    (src_name.lower(), tenant_id),
                ).fetchone()
                src_id = int(srow[0]) if srow else None
            if dst_id is None and dst_name and _table_exists(conn, "kg_entities"):
                drow = conn.execute(
                    "SELECT id FROM kg_entities WHERE LOWER(name) = ? AND tenant_id = ? "
                    "ORDER BY id ASC LIMIT 1",
                    (dst_name.lower(), tenant_id),
                ).fetchone()
                dst_id = int(drow[0]) if drow else None
            if src_id is not None and dst_id is not None and relation:
                cur = conn.execute(
                    "DELETE FROM kg_edges WHERE source_id = ? AND target_id = ? "
                    "AND relation = ? AND tenant_id = ?",
                    (src_id, dst_id, relation, tenant_id),
                )
                deleted = cur.rowcount or 0
    elif kind == "kg_fact" and _table_exists(conn, "kg_facts"):
        table = "kg_facts"
        if target.isdigit():
            cur = conn.execute(
                "DELETE FROM kg_facts WHERE id = ? AND tenant_id = ?",
                (int(target), tenant_id),
            )
            deleted = cur.rowcount or 0
        else:
            subject = str(payload.get("subject") or "").strip()
            predicate = str(payload.get("predicate") or "").strip()
            obj = str(payload.get("object") or "").strip()
            if subject and predicate and obj:
                cur = conn.execute(
                    "DELETE FROM kg_facts WHERE subject = ? AND predicate = ? AND object = ? "
                    "AND tenant_id = ?",
                    (subject, predicate, obj, tenant_id),
                )
                deleted = cur.rowcount or 0
    else:
        table = kind
    return {
        "id": target,
        "entity_kind": kind,
        "table": table,
        "deleted": deleted,
        "status": "deleted",
        "routed": True,
    }


__all__ = [
    "AmiSyncConflictError",
    "SUPPORTED_AMI_SYNC_KINDS",
    "SUPPORTED_AMI_SYNC_OPS",
    "VALID_BELIEF_STATUSES",
    "route_ami_sync",
]
