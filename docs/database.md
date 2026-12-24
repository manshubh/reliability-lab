# The database

Postgres runs on [CloudNativePG](https://cloudnative-pg.io), an operator that runs each database from a `Cluster` resource. Its files are in `platform/data/`.

- **What runs where.** The operator runs in namespace `cnpg-system`. The orders database, `orders-db`, runs in namespace `app`, next to the services that will use it: two Postgres 18 instances, a primary and a streaming replica, always in different zones. Each keeps its data on a volume on its own node.
- **How services reach it.** Through the Service `orders-db-rw`, which always leads to the primary; `orders-db-ro` leads to the replica, and `orders-db-r` to either. The operator generates the credentials and keeps them in the Secret `orders-db-app` in namespace `app`: user `orders`, database `orders`, host `orders-db-rw`, and a password made for this cluster. The app's connections use TLS and check the server's certificate against the CA the operator made for this cluster, from the Secret `orders-db-ca` (`sslmode=verify-full`), so nothing in between can pose as the database.
- **When the primary is lost.** The operator promotes the replica and points `orders-db-rw` at it. The lost instance comes back under the same name, on the same node, as the new replica. Replication is asynchronous, so a failover can lose the last writes the replica hadn't received. Measured by deleting the primary's pod, six times: writes through `orders-db-rw` worked again after 2.5 to 3 s, and both instances were ready again after 12 to 14 s.
- **Stopping without waiting for the pools.** Postgres's polite "smart" shutdown waits for clients to disconnect, and connection pools never do, so a deleted primary, a drain or hibernation waited the operator's default 180 s before the failover could start. `smartShutdownTimeout: 0` skips straight to the "fast" shutdown. Measured under traffic from all three services: writes worked again 3.3 s after the primary's pod was deleted, instead of 184 s.
- **Planned changes.** A change that restarts the instances, such as a new image, restarts the replica first, then hands it the primary role with a switchover, so writes stop only for the handover: about 6 s, measured.
- **Its metrics.** Prometheus scrapes each instance's exporter, through `platform/data/podmonitor.yaml`, and the operator. Grafana has the official CloudNativePG dashboard, which the operator's chart provides. `make smoke` checks that both instances report.
- **What `make smoke` checks.** The cluster is healthy, with its instances in two zones; the replica streams from the primary, and a row written on the primary can be read on the replica; and the generated credentials connect through `orders-db-rw` to the primary.

For a psql session on the primary (`make up` prints which instance that is):

```sh
kubectl --context kind-lab --namespace app exec -it orders-db-1 -- psql orders
```
