-- Migration 085: add kg_fact_extraction_state watermark table for incremental KG fact backfill.
-- Enforces ON DELETE CASCADE against memories(id) so hard-deletes never leak erased IDs or hashes.

CREATE TABLE IF NOT EXISTS kg_fact_extraction_state (
    memory_id TEXT PRIMARY KEY,
    content_hash TEXT NOT NULL,
    updated_at TEXT,
    facts_count INTEGER NOT NULL DEFAULT 0,
    fact_triples TEXT,
    extraction_mode TEXT NOT NULL DEFAULT 'regex',
    extracted_at REAL NOT NULL,
    FOREIGN KEY (memory_id) REFERENCES memories(id) ON DELETE CASCADE
);
