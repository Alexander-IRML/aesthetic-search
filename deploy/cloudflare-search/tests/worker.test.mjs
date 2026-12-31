import assert from "node:assert/strict";
import { beforeEach, test } from "node:test";
import { build } from "esbuild";

// Bundle actual route code; replace only network/provider boundaries.
const built = await build({
  entryPoints: ["src/index.ts"], bundle: true, write: false, format: "esm", platform: "node",
  plugins: [{ name: "provider-fakes", setup(build) {
    build.onResolve({ filter: /^@cloudflare\/containers$/ }, () => ({ path: "containers", namespace: "fake" }));
    build.onResolve({ filter: /^@neondatabase\/serverless$/ }, () => ({ path: "neon", namespace: "fake" }));
    build.onLoad({ filter: /.*/, namespace: "fake" }, args => ({ contents: args.path === "containers"
      ? "export class Container {}; export const getContainer = () => globalThis.testContainer;"
      : "export const neon = () => (...args) => globalThis.testSql(...args);" }));
  } }],
});
const { default: worker } = await import(`data:text/javascript;base64,${Buffer.from(built.outputFiles[0].text).toString("base64")}`);
let starts, reads, sqlCalls, env;
beforeEach(() => {
  starts = reads = sqlCalls = 0;
  globalThis.testContainer = {
    getState: async () => ({ status: "stopped", lastChange: Date.now() }),
    startAndWaitForPorts: async () => { starts++; },
    fetch: async () => Response.json({ status: "ok" }),
  };
  globalThis.testSql = async () => { sqlCalls++; return []; };
  const limiter = { limit: async () => ({ success: true }) };
  env = {
    ARTSEARCH_API_CONTAINER: {}, DATABASE_URL: "not-a-real-secret", QDRANT_URL: "test", QDRANT_API_KEY: "test",
    ARTSEARCH_VISITOR_HASH_SECRET: "test-only", ARTSEARCH_SEARCH_ENABLED: "true",
    ARTSEARCH_MEDIA_PREFIX: "artsearch/corpus/",
    ARTSEARCH_MEDIA: { get: async () => { reads++; return null; } },
    ASSETS: { fetch: async () => new Response("page") },
    SEARCH_RATE_LIMITER: limiter, SEARCH_LOCATION_RATE_LIMITER: limiter,
    VISIT_RATE_LIMITER: limiter, VISIT_LOCATION_RATE_LIMITER: limiter,
    FEEDBACK_RATE_LIMITER: limiter,
  };
});
const fetchWorker = (path, options = {}) => worker.fetch(new Request(`https://test.invalid${path}`, options), env);
const post = body => ({ method: "POST", headers: { "Content-Type": "application/json", "CF-Connecting-IP": "192.0.2.1" }, body: JSON.stringify(body) });

test("health, runtime, static assets and invalid routes do not wake the encoder", async () => {
  for (const [path, status] of [["/health/edge", 200], ["/health/live", 200], ["/health/ready", 503],
    ["/api/runtime-status", 200], ["/search", 200], ["/docs", 404], ["/openapi.json", 404], ["/api/search-by-image", 405]]) {
    assert.equal((await fetchWorker(path)).status, status, path);
  }
  assert.equal(starts, 0);
});

test("page visits and reports use the database without waking ML", async () => {
  assert.equal((await fetchWorker("/api/site-visit", post({ session_key: "test-session" }))).status, 200);
  globalThis.testSql = async () => [{ request_id: "test" }];
  const response = await fetchWorker("/api/report-image", post({ artwork_id: "art-1", request_type: "artist_opt_out", reason: "my work" }));
  assert.equal(response.status, 202);
  assert.equal(starts, 0);
  assert.equal(reads, 0);
});

test("chunked oversized uploads fail before a container starts", async () => {
  const body = new ReadableStream({ start(controller) {
    controller.enqueue(new Uint8Array(6_000_000));
    controller.enqueue(new Uint8Array(6_000_000));
    controller.close();
  } });
  const response = await fetchWorker("/api/search-by-image", { method: "POST",
    headers: { "Content-Type": "multipart/form-data; boundary=test" }, body, duplex: "half" });
  assert.equal(response.status, 413);
  assert.equal(starts, 0);
});

test("kill switch leaves browsing available and stops encoder requests", async () => {
  env.ARTSEARCH_SEARCH_ENABLED = "false";
  assert.equal((await fetchWorker("/api/search-by-image", post({}))).status, 503);
  assert.equal((await fetchWorker("/search")).status, 200);
  assert.equal(starts, 0);
});

test("removed media and database failures never read R2", async () => {
  assert.equal((await fetchWorker("/media/artsearch/corpus/hidden.jpg")).status, 404);
  globalThis.testSql = async () => { throw new Error("database offline"); };
  assert.equal((await fetchWorker("/media/artsearch/corpus/hidden.jpg")).status, 503);
  assert.equal(reads, 0);
  assert.equal(starts, 0);
});

test("eligible media has no browser/CDN cache lifetime", async () => {
  globalThis.testSql = async () => [{ allowed: 1 }];
  env.ARTSEARCH_MEDIA.get = async () => ({ body: "image", httpEtag: "test", writeHttpMetadata: () => {} });
  const response = await fetchWorker("/media/artsearch/corpus/visible.jpg");
  assert.equal(response.status, 200);
  assert.equal(response.headers.get("Cache-Control"), "private, no-store");
  assert.equal(starts, 0);
});

test("feedback tolerates delayed impression persistence", async () => {
  globalThis.testSql = async () => ++sqlCalls === 1 ? [] : [{ result_rank: 2 }];
  const response = await fetchWorker("/api/result-feedback", post({
    query_id: "00000000-0000-4000-8000-000000000001", session_key: "test-session", artwork_id: "a", grade: "great",
  }));
  assert.equal(response.status, 200);
  assert.equal((await response.json()).relevance, 2);
  assert.equal(sqlCalls, 2);
  assert.equal(starts, 0);
});

test("scheduled retention cleanup does not start a container", async () => {
  await worker.scheduled({}, env);
  assert.equal(sqlCalls, 1);
  assert.equal(starts, 0);
});
