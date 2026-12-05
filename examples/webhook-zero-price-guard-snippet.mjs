// Minimal Shopify products/update webhook guard. Node 18+, zero dependencies.
// Run: SHOPIFY_WEBHOOK_SECRET=... node webhook-zero-price-guard-snippet.mjs
import { createServer } from 'node:http';
import { createHmac, timingSafeEqual } from 'node:crypto';

const SECRET = process.env.SHOPIFY_WEBHOOK_SECRET ?? '';
const PORT = Number(process.env.PORT ?? 3000);

// Shopify signs the raw body: base64(HMAC-SHA256(secret, rawBody)).
export function verifyHmac(rawBody, headerValue) {
  const digest = createHmac('sha256', SECRET).update(rawBody).digest();
  const given = Buffer.from(headerValue ?? '', 'base64');
  return given.length === digest.length && timingSafeEqual(given, digest);
}

// Returns a list of problems found in a products/update payload.
export function findPriceProblems(product) {
  const problems = [];
  for (const v of product.variants ?? []) {
    const price = Number(v.price);
    const compare = v.compare_at_price == null ? null : Number(v.compare_at_price);
    if (!(price > 0)) problems.push({ sku: v.sku, issue: 'price <= 0', price: v.price });
    if (compare !== null && compare > 0 && compare < price) {
      problems.push({ sku: v.sku, issue: 'compare_at_price < price', price: v.price, compare: v.compare_at_price });
    }
  }
  return problems;
}

createServer((req, res) => {
  const chunks = [];
  req.on('data', (c) => chunks.push(c));
  req.on('end', () => {
    const raw = Buffer.concat(chunks);
    if (!verifyHmac(raw, req.headers['x-shopify-hmac-sha256'])) {
      res.writeHead(401).end('bad signature');
      return;
    }
    const product = JSON.parse(raw.toString('utf8'));
    const problems = findPriceProblems(product);
    if (problems.length) console.warn(`[guard] ${product.handle}:`, problems);
    res.writeHead(200).end('ok'); // ack fast; Shopify retries slow handlers
  });
}).listen(PORT, () => console.log(`listening on :${PORT}`));

// This sketch only detects. A production guard also needs to draft the product via
// the Admin API, avoid re-triggering itself on its own writes (a loop guard), and
// call from a fixed egress IP so it passes Shopify's 2026-11-20 custom app IP
// allowlist. The hosted version does all of that: https://catalogcleanse.com/shield
