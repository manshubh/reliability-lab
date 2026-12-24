# Databases

How to keep data correct while many things happen at once, and how to keep going when the database itself fails.

![Animation: the services write through one name, orders-db-rw, to the primary Postgres, and a replica in another zone copies every write. The primary is deleted and writes fail. The operator promotes the replica and points the name at it, and writes work again after 3.3 seconds. After about 13 seconds the lost one is back as the new replica. 32 of 6,002 requests failed.](failover.gif)

## The ideas

### All or nothing

A **transaction** groups several changes, so that either all of them happen or none does, even if the power goes out in between.

**In this lab:** an order and the job that charges it are written in one transaction. So are "the order is completed" and "its job is done". The [queues page](../queues/README.md) shows what goes wrong without that.

### Let the database guard the rules

Checks in code protect the data from that code only. The next version, a script or a tired person at a prompt can still get it wrong. A **constraint** in the database stops them all.

**In this lab:** the table itself refuses a second order with the same key, a negative amount, or a completed order without a charge ([migration 10](../../../app/internal/schema/migrations/00010_orders.sql) and [11](../../../app/internal/schema/migrations/00011_orders_charge_and_queue_metrics.sql)). Prices are whole cents, so nothing is ever rounded.

### Share connections, and don't hold them

Postgres allows a limited number of connections, 100 here, and opening one is slow. So each program keeps a small **pool** and shares it between requests. The quickest way to empty a pool is to hold a connection while waiting for something else.

**In this lab:** each pod has at most 8. The worker holds none while it waits for the payment provider, so slow payments can't use up the database ([`job.go`](../../../app/cmd/worker/job.go)).

### Have a second copy, and a way to switch

A **replica** copies everything the **primary** writes. If the primary is lost, the replica takes over. This is a **failover**, and somebody has to notice, switch, and tell the clients.

**In this lab:** an operator, [CloudNativePG](https://cloudnative-pg.io), does all three. The services only know the name `orders-db-rw`, which always leads to the primary ([`orders-db.yaml`](../../../platform/data/orders-db.yaml)).

The replica may be a moment behind, so a failover can lose the last few writes. Waiting for the replica on every write would prevent that. But then, with only one replica, losing it would stop all writes.

### Defaults are written for someone else

By default, a deleted primary first waits up to 180 seconds for its clients to disconnect. That sounds polite. But pools never disconnect, so the old primary lingered for three minutes before the failover even began.

**In this lab:** that wait is 0, so the failover is over after 3.3 seconds instead of 184. No fewer requests failed: 32, against 25 before. The wait had only put the failures off.

### Page by key, not by number

`OFFSET 900 LIMIT 20` means "read 920 rows, throw away 900". Page 1 is fast, and page 1,000 isn't. Asking for "20 rows after ID 900" goes straight there.

**In this lab:** the catalog's `next` link holds the last ID of the page ([`catalog.go`](../../../app/cmd/api/catalog.go)).

### Change the tables in numbered steps

Each change to the tables is a **migration**: a numbered file, applied once, in order, and never edited afterwards. Every database then has the same history.

**In this lab:** `make up` runs them before it starts the services, so no service meets tables older than itself.

## Try it

See both copies, and which one is the primary:

```sh
kubectl --context kind-lab -n app get pods -l cnpg.io/cluster=orders-db -L cnpg.io/instanceRole
```

Open a prompt on the database:

```sh
kubectl --context kind-lab -n app exec -it orders-db-1 -c postgres -- psql orders
```

Then look at the rules on the table, and at what each way of paging reads:

```sql
\d orders
EXPLAIN (ANALYZE, COSTS OFF) SELECT id FROM catalog_items ORDER BY id OFFSET 900 LIMIT 20;
EXPLAIN (ANALYZE, COSTS OFF) SELECT id FROM catalog_items WHERE id > 900 ORDER BY id LIMIT 20;
```

Both return 20 rows. Compare `rows` on the scan below them: 920 and 20.

## Check yourself

1. The code already checks that an amount is positive. Why check it in the table too?
2. Why don't the services need new settings after a failover?
3. A worker holds a database connection while it waits for a payment. What happens when payments get slow?

### Answers

1. Because that code isn't the only thing that will ever write to the table.
2. They connect to a name that always leads to the primary. What is behind the name changed, not the name.
3. Each waiting job holds a connection. Soon the pool is empty, and requests that have nothing to do with payments wait as well.
