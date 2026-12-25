# What a page and a ticket mean

An alert interrupts somebody's work, or their sleep. This page says when it may, how fast they look, and whom they get to help. All of it follows from one question: what do users feel? The answer is a level of severity, from SEV1, the worst, to SEV3:

| Level | What users feel | Label `severity` | Look | Get the owner |
| --- | --- | --- | --- | --- |
| SEV1 | A journey is down for most of them, or data is lost | `page` | At once | After 15 minutes without a way to stop it |
| SEV2 | A journey is degraded, or will be soon | `page` | Within 30 minutes | After an hour |
| SEV3 | Nothing yet | `ticket` | The next working day | |

- A **journey** is one thing a user does, such as browsing the catalog, placing an order or looking one up. A degraded one still works, but slowly or not every time.
- A **page** goes to whoever is **on call**, at any hour. A **ticket** waits in a list.
- The **owner** of a part knows it best. The parts are api, orders, worker, payments-sim, the gateway, the database and the monitoring.

## Users, not machines

A node that dies is SEV3, as long as the copies on the other nodes carry on and nobody notices. Orders that take two seconds to place are SEV2, even if every machine is healthy. So the main alerts watch [what the lab promises its users](../slos.md), not processors or pods:

| Promise | Fast burn | Slow burn |
| --- | --- | --- |
| A journey is answered (availability) | SEV1 | SEV2 |
| It is answered fast (latency) | SEV2 | SEV2 |
| Orders are completed in time (process-order-freshness) | SEV2 | SEV2 |

In a fast burn, many requests or orders go wrong at once. In a slow burn it is fewer, but it doesn't stop. What burns is the promise's [error budget](error-budget.md), the failures it allows. Users feel both, so every one of these alerts is a page. The label doesn't tell SEV1 from SEV2, but the alert's name does: only `RequestsUnanswered` and those that end in `AvailabilityFastBurn` are SEV1.

**Why late orders are a page, and why only SEV2.** When payments fail, for example, the shop still accepts orders, but they wait to be charged. Nobody is refused and no order is lost, so it isn't SEV1. But it doesn't heal while the cause lasts, and every second more customers join the queue. A ticket would leave them there until the next working day.

## When a page comes

1. Open the runbook that the alert links to. It says who is affected, what to check first and how to stop it.
2. Stop the harm first. The cause can wait until users are fine again.
3. Correct the level if users feel something else than the alert says. No alert notices lost data, for example: if you find any, it is SEV1.
4. If you can't stop it in the time the table gives you, get the owner of the part that is broken.

**One outage is one incident,** however many alerts it sends. When `api` is gone, three journeys break, and the availability of each has two alerts. Those six pages are one incident, with the highest level among them: SEV1.

## The level of a new alert

An alert on one of the promises gets its level from the table above. For any other, take the first line that fits:

1. Nobody has to do anything about it: it isn't an alert. Show it on a dashboard.
2. A journey is down for most users, or data is lost: `page`, SEV1.
3. Users feel it, or will before the next working day: `page`, SEV2.
4. It can wait until then: `ticket`, SEV3.

## In this lab

Nobody is woken here. Every alert goes to the [alert sink](../observability.md#alerts), a small service that writes down when it arrived, and the roles are played.
