# Working in `rust/cyclotron-node-migrations/`

These migrations own the `cyclotron_node` database, which backs the Node cyclotron job queue.
Read [Keep rows small](../../nodejs/src/cdp/services/cyclotron-v2/README.md#keep-rows-small-no-file-or-blob-storage) before you add a table or column here.

- **The cyclotron database is a job queue, not a persistence store.**
  Every row in a new table must belong to a job, or to a fence or key that protects one, and must have a deletion path:
  the job or fence resolves and deletes it, or an `expires_at` column and the janitor's expiry sweep remove it.
  Do not add durable records here, such as a send history, an audit log, a delivery log, or state that the app or the UI reads.
  Put those in the product's own store and keep only what the queue needs to run, retry, or deduplicate a job.
- **The cyclotron database holds no file or blob payloads.**
  A new table or column must not store large or variable-size bytes, such as email attachments, rendered bodies, exports or files from users.
  Put those bytes in object storage and keep only the key and the metadata in the row.
  Queue rows are inserted and deleted at a high rate, and large values in PostgreSQL go to TOAST, which only vacuum reclaims.
  That pattern bloats the database that every queue dequeues from.
- **Do not edit a migration that has been applied.**
  sqlx stores a checksum of each migration and refuses to run when a file changes.
  Add a new migration instead.
