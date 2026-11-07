-- What the worker needs to complete an order, and what the database's
-- exporter needs to measure the queue.
--
-- charge_id is the payment provider's ID for the charge that paid for the
-- order. The worker sets it with the status, so a completed order always
-- says which charge paid it, and a charge made twice for one order (a job
-- run again) is visibly the same charge.
--
-- The index covers only pending orders, which is all the queue's gauges
-- count: how many there are, and when the oldest was placed. Completed
-- orders, nearly every row in time, never enter it, so it stays as small as
-- the backlog.
--
-- cnpg_metrics_exporter is the role CloudNativePG's exporter runs its queries
-- as, on every instance: a member of pg_monitor, which reads the statistics
-- views but no table. It may read these two tables, which the queue's gauges
-- are computed from, and nothing else.

-- +goose Up
ALTER TABLE orders
    ADD COLUMN charge_id text,
    ADD CONSTRAINT charge_id_when_completed CHECK ((status = 'completed') = (charge_id IS NOT NULL));
CREATE INDEX orders_pending_by_created_at ON orders (created_at) WHERE status = 'pending';
GRANT SELECT ON orders, river_job TO cnpg_metrics_exporter;

-- +goose Down
REVOKE SELECT ON orders, river_job FROM cnpg_metrics_exporter;
DROP INDEX orders_pending_by_created_at;
ALTER TABLE orders DROP CONSTRAINT charge_id_when_completed, DROP COLUMN charge_id;
