# Targets and error budgets

How to say what "it works" means, how much may go wrong, and when that is worth waking somebody. This page is about turning a promise into a number, and the number into an alert.

![Animation of a recorded outage. Bars of orders turn red when all api pods are gone, and two brackets slide along them: the last 30 seconds and the last 2 minutes. After 10 seconds, 29% and 8.8% of the orders in them have failed. Both are over the limit of 7.2%, so the alert fires. 44 seconds after the repair, the short window is clean and the alert ends, although the long one still says 73%.](burn.gif)

## The ideas

### A promise first, then a number

"The shop works" can't be checked. "99.5% of the orders placed are accepted" can. The sentence is the promise, and the number is a **service level objective (SLO)**. It counts what a user gets, not how the machines feel.

**In this lab:** each promise is a small file, such as [`place-order-availability.yaml`](../../../reliability/slos/place-order-availability.yaml). The dashboards and the alerts are made from these files, never written by hand ([all of them](../../slos.md)).

### 100% is the wrong target

Something always fails: a disk, a cable, a release. A promise of 100% is broken by the first failed request, for good. And each step closer to it costs more than the one before, for something that users stop noticing.

**In this lab:** `make test` refuses a target of 100.

### The failures you may have are a budget

If 99.5% must work, 0.5% may fail. That is the **error budget**. It isn't a sign of poor work, but an allowance to spend: on releases, on experiments, on bad luck.

**In this lab:** at 6 orders a second, a month has 15,552,000 orders, so 77,760 may fail. One minute in which every order fails costs 360 of them, 0.46% of the month. What happens when nothing is left is written down in advance, while everybody is calm: [the error budget policy](../../policies/error-budget.md).

### Watch how fast it burns

Ring at each failure, and nobody sleeps. Ring when the budget is gone, and it is too late. So look at the speed. The **burn rate** is the share that fails, divided by the share that may. At 1, the budget lasts exactly a month. At 14.4, it lasts two days.

**In this lab:** the fast alert fires above 14.4. For orders that is 14.4 × 0.5% = 7.2% failed, the limit in the animation.

### Two windows, two questions

Look at the last 30 seconds only, and every hiccup rings. Look at the last 2 minutes only, and the alert goes on long after the repair. So the alert needs both. The long window says that it matters, and the short one says that it is still happening.

**In this lab:** production usually looks at an hour and at 5 minutes. An experiment here is over by then, so the windows are shorter ([why these](../../slos.md#from-a-promise-to-an-alert)).

### A share means little when there are three requests

At night, one failed request out of one is 100%.

**In this lab:** with nobody else using the shop, one failed request fired the most urgent alert, 5.7 seconds later. Now an alert also needs about ten failures. That has a price too: a shop with one customer an hour never rings.

### No failures counted isn't no failures

Whoever counts the failures can fail too. Then the count stands still, and that looks just like a good day.

**In this lab:** the gateway counts. When it was away for 20 seconds, 472 of 2,400 requests got no answer. The gateway reported no error, and no alert on a promise fired. So [the load generator keeps its own count](../../running.md#what-the-users-saw-and-what-the-gateway-saw), from outside. Each run compares the two, and the worse one decides whether the lab kept its promises.

## Try it

Break the shop while it has customers, and follow the alert. In one terminal, send three minutes of traffic:

```sh
make baseline MINUTES=3
```

A minute later, in another, take all `api` pods away:

```sh
kubectl --context kind-lab -n app scale deployment/api --replicas=0
```

Open [Prometheus](http://localhost:9090) and ask for the two shares, again and again. Both have to pass 0.072:

```promql
{__name__=~"slo:bad_ratio:rate(30s|2m)", slo="place-order-availability"}
```

The [Journeys dashboard](http://localhost:3000/d/lab-journeys) shows which alerts fire, and [the runbook](../../runbooks/BrowseAvailability.md) says what to do. Follow it, even though you know the answer. Then bring the pods back, and see which of the two shares falls first:

```sh
kubectl --context kind-lab -n app scale deployment/api --replicas=2
```

The first terminal ends with an error: `the lab broke its promises`. It is right, [the run was judged](../../running.md#did-the-lab-keep-its-promises).

## Check yourself

1. The target is 99.5%, and 1% of the requests fail, all month long. How long does the budget last? Does the fast alert fire?
2. Everything failed for a minute, and the repair is done. Why does the alert go on for a moment, and which window ends it?
3. All `api` pods are gone, and every answer is an error that comes back in 2 ms. What does the promise "99% are answered within 250 ms" say?
4. The dashboard shows 0% errors. Name two very different reasons.

### Answers

1. Half a month: 1% is twice what may fail, a burn rate of 2. The alert stays quiet, as its limit is 14.4. Slow leaks like this one need another alert, or somebody who looks at the budget.
2. The failures are still inside both windows. The short one forgets them first, after 30 seconds, and that ends it. The lab holds the alert for 15 seconds more, so that one which hovers around its limit doesn't ring over and over.
3. Nothing. It counts only the answers that aren't errors, and there are none. With the errors counted, a total outage would look like a very fast shop.
4. All is well, or nobody is counting: no traffic, or the thing that counts is gone.
