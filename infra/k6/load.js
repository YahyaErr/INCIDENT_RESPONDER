// Steady traffic mix via constant-arrival-rate: 50% GET stock, 30% POST order,
// 10% GET order, 10% refund of an existing paid payment, plus 5% gift-card purchases
// (404 is expected while the feature is off).
// Env: RATE (requests/s total, default 20), DURATION (e.g. 3m, default 10m), BASE_URL.
import http from 'k6/http';
import exec from 'k6/execution';
import { check } from 'k6';

const BASE = __ENV.BASE_URL || 'http://gateway:8000';
const RATE = parseFloat(__ENV.RATE || '20');
const DURATION = __ENV.DURATION || '10m';
const PRODUCTS = 200;
const HEADERS = { headers: { 'Content-Type': 'application/json' } };

function toSeconds(d) {
  const m = /^(\d+)(s|m|h)$/.exec(d);
  if (!m) throw new Error(`bad DURATION: ${d} (use e.g. 90s, 3m, 1h)`);
  return parseInt(m[1], 10) * { s: 1, m: 60, h: 3600 }[m[2]];
}
const SECONDS = toSeconds(DURATION);

// Rates are expressed per 10s so shares like 10% of RATE=5 stay integers.
function scenario(share, exec_fn) {
  return {
    executor: 'constant-arrival-rate',
    exec: exec_fn,
    rate: Math.max(1, Math.round(RATE * share * 10)),
    timeUnit: '10s',
    duration: DURATION,
    preAllocatedVUs: Math.max(10, Math.ceil(RATE)),
    maxVUs: Math.max(50, Math.ceil(RATE * 5)),
    tags: { type: 'load' },
  };
}

export const options = {
  setupTimeout: '300s',
  scenarios: {
    get_stock: scenario(0.5, 'getStock'),
    create_order: scenario(0.3, 'createOrder'),
    get_order: scenario(0.1, 'getOrder'),
    refund: scenario(0.1, 'refund'),
    gift_card: scenario(0.05, 'giftCard'),
  },
  thresholds: {
    'http_req_failed{type:load}': ['rate<0.001'],
    'http_req_duration{type:load}': ['p(95)<300'],
  },
};

const rnd = (n) => 1 + Math.floor(Math.random() * n);
const orderBody = () =>
  JSON.stringify({ customer_id: rnd(1000), product_id: rnd(PRODUCTS), qty: 1 });

// Pre-create paid orders: refund targets (one per refund iteration, never reused) and
// ids for GET order. Setup traffic is not tagged type:load, so it is excluded from thresholds.
export function setup() {
  const needed = Math.ceil(RATE * 0.1 * SECONDS * 1.1) + 5;
  const orderIds = [];
  const paymentIds = [];
  for (let done = 0; done < needed; done += 20) {
    const batch = [];
    for (let i = 0; i < Math.min(20, needed - done); i++) {
      batch.push(['POST', `${BASE}/api/orders`, orderBody(), HEADERS]);
    }
    for (const r of http.batch(batch)) {
      if (r.status !== 201 || r.json('status') !== 'paid') {
        throw new Error(`setup order failed: ${r.status} ${r.body}`);
      }
      orderIds.push(r.json('id'));
      paymentIds.push(r.json('payment_id'));
    }
  }
  return { orderIds, paymentIds };
}

export function getStock() {
  const r = http.get(`${BASE}/api/stock/${rnd(PRODUCTS)}`);
  check(r, { 'stock 200': (x) => x.status === 200 });
}

export function createOrder() {
  const r = http.post(`${BASE}/api/orders`, orderBody(), HEADERS);
  check(r, { 'order 201 paid': (x) => x.status === 201 && x.json('status') === 'paid' });
}

export function getOrder(data) {
  const id = data.orderIds[Math.floor(Math.random() * data.orderIds.length)];
  const r = http.get(`${BASE}/api/orders/${id}`);
  check(r, { 'order 200': (x) => x.status === 200 });
}

const GIFT_CARD_OK = { ...HEADERS, responseCallback: http.expectedStatuses(201, 404) };

export function giftCard() {
  const body = JSON.stringify({ customer_id: rnd(1000), amount: '25.00' });
  const r = http.post(`${BASE}/api/payments/gift-cards`, body, GIFT_CARD_OK);
  check(r, { 'gift card 201/404': (x) => x.status === 201 || x.status === 404 });
}

export function refund(data) {
  const i = exec.scenario.iterationInTest;
  if (i >= data.paymentIds.length) return;
  const r = http.post(
    `${BASE}/api/payments/refund`,
    JSON.stringify({ payment_id: data.paymentIds[i] }),
    HEADERS,
  );
  check(r, { 'refund 200': (x) => x.status === 200 });
}
