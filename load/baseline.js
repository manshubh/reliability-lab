// The baseline: what 40 visitors a second do to a healthy lab, the same way
// every time, so that two runs can be compared. `make baseline` runs it.
//
// It needs two settings: MINUTES, how long to send traffic, and GATEWAY, the
// host and port to send it to.
import exec from 'k6/execution';
import http from 'k6/http';

// Requests a second, for each journey.
const RATES = { browse: 32, 'place-order': 6, 'view-order': 2 };
const SECONDS = Number(__ENV.MINUTES) * 60;

// Longer than the gateway waits for a service (15 s), so that a request that
// hangs ends with the gateway's 504. If k6 gave up first, the gateway would
// record a 499, "the client left". As a 4xx, it would pass for the visitor's
// doing, when it is the lab that didn't answer.
const TIMEOUT_SECONDS = 20;

const ITEMS = 1000; // the catalog's ids are 1 to 1000
const ORDERS_TO_VIEW = 20;

// Visitors don't wait for each other. So requests start at a fixed rate,
// whatever became of the ones before: a load that slowed down with the lab
// would hide the very slowness it is there to find.
function journey(name, run) {
  const rate = RATES[name];
  return {
    executor: 'constant-arrival-rate',
    exec: run,
    // What the gateway's series call it, so that one query fits both. k6 doesn't
    // put it on dropped_iterations, so the summary goes by scenario.
    tags: { journey: name },
    rate,
    // Ends 10 ms early. The next request is due at the very end, and k6
    // sends it or not, as it happens: two runs would differ by a request.
    duration: `${SECONDS * 1000 - 10}ms`,
    // Each request under way needs a virtual user of its own. When every
    // answer takes until the timeout, that is rate x timeout of them, and one
    // second's worth to spare. All are made before the start: k6 can add some
    // during the run, but only after dropping a request for want of one.
    preAllocatedVUs: rate * (TIMEOUT_SECONDS + 1),
  };
}

export const options = {
  scenarios: {
    browse: journey('browse', 'browse'),
    'place-order': journey('place-order', 'placeOrder'),
    'view-order': journey('view-order', 'viewOrder'),
  },
  // Each combination of tags is a set of series in Prometheus. By default the
  // URL is a tag too, and a thousand items make a thousand sets: one run added
  // 131,000 series, to the 35,000 of the whole lab.
  systemTags: ['scenario', 'status', 'error_code', 'expected_response'],
  // noConnectionReuse stays off: each virtual user keeps its connection open
  // between requests, as a browser does. The gateway has two pods, and which
  // one serves a visitor is decided once per connection. With a new one for
  // every request, nobody would ever be connected to a pod that goes away.
  summaryTrendStats: ['med', 'p(99)', 'max'],
  thresholds: submetrics(),
};

// The summary splits a metric by journey only for the metrics named in the
// thresholds. The lists are empty: nothing is judged here.
function submetrics() {
  const thresholds = {};
  for (const name of Object.keys(RATES)) {
    thresholds[`http_reqs{scenario:${name}}`] = [];
    thresholds[`http_req_failed{scenario:${name}}`] = [];
    thresholds[`dropped_iterations{scenario:${name}}`] = [];
    // Of the requests that worked. A refused connection takes no time at all,
    // and would make an outage look fast.
    thresholds[`http_req_duration{scenario:${name},expected_response:true}`] = [];
  }
  return thresholds;
}

// Runs once, before the clock starts: view-order needs orders to view.
export function setup() {
  // New for each run. With the keys of an earlier run, the lab would answer
  // with that run's orders and place none.
  const run = `baseline-${Date.now()}`;
  const orders = [];
  for (let n = 0; n < ORDERS_TO_VIEW; n++) {
    const response = place(n, `${run}-setup-${n}`);
    if (response.status !== 201) {
      exec.test.abort(
        `order ${n + 1} of the ${ORDERS_TO_VIEW} to view wasn't accepted: ` +
          `status ${response.status}, ${response.body || response.error}`,
      );
    }
    orders.push(response.json('id'));
  }
  return { run, orders };
}

// No randomness: the number of a request decides what it asks for, so that
// request n is the same in every run.

// One request in four reads a page of the catalog, the others one item.
export function browse() {
  const n = exec.scenario.iterationInTest;
  get(n % 4 === 0 ? `/catalog?after=${n % ITEMS}` : `/catalog/${item(n)}`);
}

export function placeOrder({ run }) {
  const n = exec.scenario.iterationInTest;
  place(n, `${run}-${n}`);
}

export function viewOrder({ orders }) {
  get(`/orders/${orders[exec.scenario.iterationInTest % orders.length]}`);
}

function item(n) {
  return (n % ITEMS) + 1;
}

function get(path) {
  return http.get(`http://${__ENV.GATEWAY}${path}`, { timeout: `${TIMEOUT_SECONDS}s` });
}

function place(n, key) {
  return http.post(
    `http://${__ENV.GATEWAY}/orders`,
    JSON.stringify({ item_id: item(n), quantity: 1 }),
    {
      timeout: `${TIMEOUT_SECONDS}s`,
      headers: { 'Content-Type': 'application/json', 'Idempotency-Key': key },
    },
  );
}

// k6 calls this at the end, in place of printing its own summary.
export function handleSummary({ metrics }) {
  const planned = {};
  for (const [name, rate] of Object.entries(RATES)) {
    planned[name] = rate * SECONDS;
  }
  return { [__ENV.SUMMARY || 'stdout']: JSON.stringify({ planned, metrics }, null, 2) };
}
