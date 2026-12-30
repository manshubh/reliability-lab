# Queues

Placing an order and charging for it are two separate steps in this shop, with a queue between them. This page explains what that buys, what it costs, and how to survive a job that runs twice.

![Animation: a worker takes a job, charges the card, and dies before saving the result. For 71 seconds the job is marked as running, but nobody works on it. The queue then puts it back, and a second worker charges again with the same idempotency key. The payment provider returns the first charge, so it was asked twice and charged the card once.](redelivery.gif)

## The ideas

### Answer now, work later

If the shop charged the card while the customer waited, a slow payment provider would mean a slow shop, and a broken one would mean no orders at all. With a queue, the shop stores the order, answers, and charges later.

The price: "accepted" no longer means "done". Somebody now has to watch how long orders wait.

**In this lab:** `orders` answers as soon as the order is stored, and `worker` charges it. When every charge failed for 90 seconds, [no customer saw an error](../../../README.md#what-a-failure-looks-like).

### Store the order and its job together

Say the order goes to a database and the job to a separate queue. If the program dies between the two, you have an order that nobody will ever process. In the opposite order, you may charge for an order that doesn't exist. Trying again doesn't help, because you can't tell which half happened. This is the **dual-write problem**.

**In this lab:** the queue, [River](https://riverqueue.com), is a table in the same Postgres. One transaction writes both rows, so either both exist or neither does. See `place` in [`store.go`](../../../app/cmd/orders/store.go). The price is that the queue is down whenever the database is.

### Expect a job to run twice

A worker can die after charging the card and before saving that it did. From outside, that looks the same as never having started, so the queue must run the job again. This is **at-least-once delivery**, and it is what most queues promise.

So the work has to be safe to repeat, or **idempotent**. The usual way is a key: send the same key with every attempt, and the other side does the work once and repeats its first answer.

**In this lab:** the order's ID is the key ([`payments.go`](../../../app/cmd/worker/payments.go)), and the payment simulator remembers it ([`replays.go`](../../../app/cmd/payments-sim/replays.go)). It remembers in memory only, so a restart forgets. A real provider stores its keys.

### Wait longer after each failure

Trying again at once, thousands of times, keeps a struggling service down. So each retry waits longer than the last. This is **backoff**. It has a cost too: after a long outage, some jobs are still waiting when the problem is long gone. So there should be a longest wait. And chance should choose each one, or the jobs that failed together all come back together. This is **jitter**.

**In this lab:** left alone, River waits about 1, 16, 81 and 256 seconds. After a two-minute outage, 392 of 600 orders completed within 90 seconds of the provider's return. The other 208 took 4 minutes 45 seconds, waiting for their next try. So `worker` chooses the waits itself: up to 1 second after the first failure, then up to 2, 4, 8 and 16, and never more than 30 ([`retry.go`](../../../app/cmd/worker/retry.go)).

Short waits have a price, too. A job that has used up its attempts is given up, and with these waits, River's usual 25 can be gone within minutes. So every order's job has 100 ([`orderjobs.go`](../../../app/internal/orderjobs/orderjobs.go)).

### Stop asking when nobody answers

When the payment provider is down, the next charge will fail like the last one. Asking anyway keeps the workers busy with waiting, and a provider that is just getting up again meets a crowd. So count the failures, and after a few in a row, stop calling for a while. This is a **circuit breaker**. It *opens* and refuses every call. Now and then it lets a single one through, and when that one succeeds, it *closes* again.

The price: for some seconds after the repair, nobody has noticed it yet. And a breaker is made for a provider that is gone. If only half of the calls fail, a few in a row fail by chance, and it refuses calls that would have succeeded. So it shouldn't open too easily.

**In this lab:** `worker` stops after several failures in a row, for 10 seconds at a time ([`breaker.go`](../../../app/cmd/worker/breaker.go)). Until the provider is back, every order that comes up is put off for 5 to 15 seconds, and that doesn't count as one of its attempts. Not even for the one whose charge is let through and fails: in a quiet shop it would be the same order every time, and that one would soon be given up.

### Measure the queue from outside the worker

If the worker reports the length of the queue, the number disappears when the worker dies, which is when you need it.

**In this lab:** the database counts, whether or not a worker runs ([`orders-db-queries.yaml`](../../../platform/data/orders-db-queries.yaml)). It reports how many orders wait, and how old the oldest is. The age says more: a busy shop always has a few orders waiting, but none for long.

## Try it

Stop the payments, place an order, and watch its job being retried:

```sh
kubectl --context kind-lab -n app set env deployment/payments-sim ERROR_RATE=1
curl -X POST localhost:8080/orders -H 'Idempotency-Key: queue-1' -d '{"item_id": 42, "quantity": 1}'
kubectl --context kind-lab -n app exec orders-db-1 -c postgres -- \
  psql orders -c "select id, state, attempt, scheduled_at from river_job order by id desc limit 3"
```

Run the query a few times. At first, `attempt` climbs: the job fails, waits for some seconds, and is tried again. After several failures in a row, a worker stops calling and only puts the job off. There are two workers, and each has to find out for itself. So after a few minutes, `attempt` doesn't grow any more, however long you wait. Between two tries, the job is `retryable` if its charge failed, and `scheduled` if it was put off. In both cases it is `available`, with a `scheduled_at` that is still to come, when it is due within 5 seconds.

Send the same `curl` again: you get the same order, not a second one. Then repair the payments, and run the query until the job is `completed`, which should take half a minute or so:

```sh
kubectl --context kind-lab -n app set env deployment/payments-sim ERROR_RATE=0
```

## Check yourself

1. A worker charged the card and died before saving it. What stops a second charge?
2. Why does the shop keep its queue in the same database as its orders?
3. Ten orders are waiting. Is that bad?
4. The payments are down for a day. A job has 100 attempts, at most 30 seconds apart. Why isn't every order given up?

### Answers

1. The second attempt sends the same key, so the provider returns the first charge instead of making another.
2. So that one transaction can store both. With two systems, a crash in between leaves an order without a job, or a job without an order.
3. You can't tell from the count. Look at the age of the oldest: half a second is a busy shop, five minutes is a problem.
4. After several failures in a row, the circuit breaker opens. Until it closes again, jobs are put off, which costs them no attempt.
