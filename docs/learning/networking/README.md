# Networking

What happens between typing `curl` and the code that answers, and how an error code tells you where to look.

![Animation: the database has stopped answering. In the lab, orders waits 2 seconds, api 3 and the gateway 15. orders gives up first, and the customer reads that the database didn't answer. If orders waited 5 seconds instead, api would give up first, after 3 seconds, and the customer would only read that orders didn't answer.](timeouts.gif)

## The ideas

### Follow one request

```mermaid
graph LR
  You["curl<br>localhost:8080"] --> Node["Kubernetes node<br>port 30080"] --> Traefik["Traefik<br>1 of 2 pods"] --> api["api<br>1 of 2 pods"] --> orders["orders<br>1 of 2 pods"] --> DB["Postgres<br>primary"]
```

Pods come and go, and each new one gets a new address. So nobody calls a pod by its address. They call a **Service**, a fixed name with the current pods behind it.

**In this lab:** `api` calls `http://orders:8080`, and `orders` finds the database at `orders-db-rw`. Whichever pod is behind the name today answers.

### One front door

Letting every service face the internet means solving security, routing and measuring in every one of them. A **gateway** does it once.

**In this lab:** the gateway is Traefik, set up with Kubernetes' standard **Gateway API**, which splits the job in two:

| Object | Says | Belongs to |
| --- | --- | --- |
| `Gateway` | There is a door, on this port | The platform ([`gateway.yaml`](../../../platform/gateway/gateway.yaml)) |
| `HTTPRoute` | These requests go to that service | The app ([`routes.yaml`](../../../app/deploy/base/routes.yaml)) |

Each thing a customer can do has a route of its own, so each is measured on its own.

### An error code says where to look

| You get | From | It means |
| --- | --- | --- |
| 404 | Traefik | No route matches this request |
| 405 | `api` | The path exists, but not for this method |
| 502 | `api` | `orders` couldn't be reached at all |
| 503, JSON | `api` or `orders` | It was reached, but the database didn't answer in time |
| 503, plain text | Traefik | No `api` pod is ready |
| 504 | `api` | `orders` was reached, but didn't answer in time |

Read the body too. An error that the services wrote themselves is JSON, with a sentence that says what went wrong. Plain text comes from a router that had nowhere to send the request.

### Give up from the inside out

Every call needs a time limit, or one stuck service leaves everybody waiting. Make the limits shorter towards the inside, as in the animation. The layer closest to the problem then gives up first, and it knows best what went wrong.

**In this lab:** 2 seconds in `orders`, 3 in `api`, 15 in Traefik. The reasoning is next to the setting, in [`main.go`](../../../app/cmd/api/main.go).

### Retry in one place only

Retries multiply. If the gateway tries 3 times, and the service behind it 3 times each, a struggling database gets 9 requests instead of 1, just when it can least cope.

**In this lab:** neither the gateway nor the services retry a request. The client may, because each order has a key that makes repeating it safe. Charging is retried by the [queue](../queues/README.md), which waits longer each time.

### Keep connections open

Opening a connection takes time and work on both sides, so clients keep some open for the next call. The default may be too few.

**In this lab:** Go keeps 2 per server unless told otherwise. With 20 calls at once, 200 calls opened 115 to 125 connections. With room for 32, they opened 20 ([`orders.go`](../../../app/cmd/api/orders.go)).

## Try it

Get an error from each layer, and compare the bodies:

```sh
curl -i -X PUT localhost:8080/orders   # 404: Traefik has no route for it
curl -i localhost:8080/orders          # 405: api has the path, but not for GET
curl -i localhost:8080/orders/nope     # 400: orders itself says what is wrong
```

See the names, and the pods behind one of them:

```sh
kubectl --context kind-lab -n app get services
kubectl --context kind-lab -n app get endpointslices -l kubernetes.io/service-name=orders
kubectl --context kind-lab -n app get httproutes
```

## Check yourself

1. You get a 504. Which service do you look at first?
2. Why does `api` wait longer for `orders` than `orders` waits for the database?
3. Where should a retry go, if three layers could each do it?

### Answers

1. The one behind the service that answered. `api` sends the 504, and it means that `orders` was too slow.
2. So that `orders` gives up first and its answer, which names the real cause, still reaches the customer.
3. In one of them only, and only if repeating the request is safe.
