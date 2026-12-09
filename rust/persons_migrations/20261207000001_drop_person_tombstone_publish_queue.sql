-- SAFE: nothing reads or writes this table, and it has no foreign keys, so the drop takes
-- ACCESS EXCLUSIVE on this table alone. Idempotent.

DROP TABLE IF EXISTS person_tombstone_publish_queue;
