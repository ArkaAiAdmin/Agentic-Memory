-- Roll back migration 061: no migration 000..060 created memory_ctr_feedback
-- (it originated in Python safety-net DDL and migration 061 creates it on fresh
-- DBs), so drop the table and its index cleanly for full 000->current->000 symmetry (BS-008).
DROP INDEX IF EXISTS idx_ctr_query_id;
DROP TABLE IF EXISTS memory_ctr_feedback_new;
DROP TABLE IF EXISTS memory_ctr_feedback_old;
DROP TABLE IF EXISTS memory_ctr_feedback;
