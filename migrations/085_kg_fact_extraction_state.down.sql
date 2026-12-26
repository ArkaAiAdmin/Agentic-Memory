-- Down migration for 085_kg_fact_extraction_state.
-- Reverts the kg_fact_extraction_state watermark table.

DROP TABLE IF EXISTS kg_fact_extraction_state;
