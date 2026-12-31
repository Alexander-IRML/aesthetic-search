import { neon } from "@neondatabase/serverless";

export type PublicDataEnv = {
  DATABASE_URL: string;
  ARTSEARCH_VISITOR_HASH_SECRET: string;
};

export class RequestBoundaryError extends Error {
  constructor(public status: number, public code: string, message: string) {
    super(message);
  }
}

export async function boundedBody(request: Request, cap: number): Promise<Blob> {
  const chunks: Uint8Array<ArrayBuffer>[] = [];
  const reader = request.body?.getReader();
  if (!reader) return new Blob();
  let size = 0;
  let expired = false;
  const timeout = setTimeout(() => {
    expired = true;
    void reader.cancel().catch(() => undefined);
  }, 30_000);
  try {
    while (true) {
      const { done, value } = await reader.read();
      if (expired) throw new RequestBoundaryError(408, "upload_timeout", "Upload timed out.");
      if (done) break;
      size += value.byteLength;
      if (size > cap) {
        await reader.cancel();
        throw new RequestBoundaryError(413, "upload_too_large", "Request is too large.");
      }
      chunks.push(new Uint8Array(value));
    }
    return new Blob(chunks);
  } finally {
    clearTimeout(timeout);
    reader.releaseLock();
  }
}

function sqlFor(env: PublicDataEnv) {
  return neon(env.DATABASE_URL, { fetchOptions: { signal: AbortSignal.timeout(8000) } });
}

async function bodyObject(request: Request): Promise<Record<string, unknown>> {
  if (!request.headers.get("Content-Type")?.toLowerCase().startsWith("application/json")) {
    throw new RequestBoundaryError(415, "invalid_content_type", "JSON is required.");
  }
  const body = await boundedBody(request, 8192);
  try {
    const result: unknown = JSON.parse(await body.text());
    if (result !== null && typeof result === "object" && !Array.isArray(result)) {
      return result as Record<string, unknown>;
    }
  } catch { /* Return a stable error, not parser details. */ }
  throw new RequestBoundaryError(400, "invalid_request", "Invalid JSON object.");
}

function field(body: Record<string, unknown>, key: string, max: number): string {
  const value = body[key];
  if (typeof value !== "string" || !value.trim() || value.length > max) {
    throw new RequestBoundaryError(400, "invalid_request", `Invalid ${key}.`);
  }
  return value.trim();
}

function session(body: Record<string, unknown>): string {
  const key = field(body, "session_key", 128);
  if (!/^[A-Za-z0-9._:-]{8,128}$/.test(key)) {
    throw new RequestBoundaryError(400, "invalid_session", "Invalid session key.");
  }
  return key;
}

export async function recordVisit(request: Request, env: PublicDataEnv): Promise<Response> {
  const body = await bodyObject(request);
  const key = session(body);
  const ip = request.headers.get("CF-Connecting-IP");
  if (!ip || !env.ARTSEARCH_VISITOR_HASH_SECRET) {
    return Response.json({ status: "disabled" }, { headers: { "Cache-Control": "no-store" } });
  }
  const encoder = new TextEncoder();
  const secret = await crypto.subtle.importKey(
    "raw", encoder.encode(env.ARTSEARCH_VISITOR_HASH_SECRET),
    { name: "HMAC", hash: "SHA-256" }, false, ["sign"],
  );
  const digest = await crypto.subtle.sign("HMAC", secret, encoder.encode(`artsearch-site-visitor-v1:${ip}`));
  const hash = Array.from(new Uint8Array(digest), b => b.toString(16).padStart(2, "0")).join("");
  const metadata = JSON.stringify({
    surface: "public_search", visitor_ip_hash: hash, visitor_hash_version: "hmac-sha256-v1",
  });
  await sqlFor(env)`INSERT INTO product.sessions (session_id, client_session_key, client_metadata)
    VALUES (${crypto.randomUUID()}::uuid, ${key}, ${metadata}::jsonb)
    ON CONFLICT (client_session_key) DO UPDATE
    SET last_seen_at = now(), client_metadata = product.sessions.client_metadata || EXCLUDED.client_metadata`;
  return Response.json({ status: "recorded" }, { headers: { "Cache-Control": "no-store" } });
}

export async function reportImage(request: Request, env: PublicDataEnv): Promise<Response> {
  const body = await bodyObject(request);
  const artwork = field(body, "artwork_id", 256);
  const reason = field(body, "reason", 2000);
  const requestType = field(body, "request_type", 32);
  if (!["report", "artist_opt_out", "source_deletion"].includes(requestType)) {
    throw new RequestBoundaryError(400, "invalid_request", "Invalid report category.");
  }
  const contact = body.contact === undefined || body.contact === ""
    ? null : field(body, "contact", 200);
  const id = crypto.randomUUID();
  const rows = await sqlFor(env)`INSERT INTO discovery.removal_requests
      (request_id, subject_type, subject_key, request_type, requester_reference, reason, metadata)
    SELECT ${id}::uuid, 'media', artwork_id, ${requestType}, ${contact}, ${reason},
      '{"surface":"public_search"}'::jsonb
    FROM catalog.artworks WHERE artwork_id = ${artwork}
    RETURNING request_id`;
  if (!rows.length) throw new RequestBoundaryError(404, "not_found", "Artwork not found.");
  return Response.json({ status: "received", request_id: id }, {
    status: 202, headers: { "Cache-Control": "no-store" },
  });
}

export async function recordFeedback(request: Request, env: PublicDataEnv): Promise<Response> {
  const body = await bodyObject(request);
  const key = session(body);
  const query = field(body, "query_id", 36);
  const artwork = field(body, "artwork_id", 256);
  const grade = field(body, "grade", 5);
  if (!/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(query) || !["great", "good", "bad"].includes(grade)) {
    throw new RequestBoundaryError(400, "invalid_request", "Invalid feedback.");
  }
  const relevance = grade === "great" ? 2 : (grade === "good" ? 1 : 0);
  const id = crypto.randomUUID();
  const metadata = JSON.stringify({ grade, relevance });
  const sql = sqlFor(env);
  // Search telemetry commits asynchronously after the response. Allow bounded lag.
  for (let attempt = 0; attempt < 5; attempt++) {
  const rows = await sql`INSERT INTO product.interaction_events
    (interaction_id, query_id, session_id, user_id, artwork_id, artist_id,
     interaction_type, result_rank, value, metadata)
    SELECT ${id}::uuid, q.query_id, q.session_id, q.user_id, i.artwork_id, i.artist_id,
      'relevance_feedback', i.result_rank, ${relevance > 0}, ${metadata}::jsonb
    FROM product.queries q JOIN product.sessions s ON s.session_id = q.session_id
    JOIN product.result_impressions i ON i.query_id = q.query_id AND i.session_id = q.session_id
    WHERE q.query_id = ${query}::uuid AND s.client_session_key = ${key}
      AND i.artwork_id = ${artwork} AND q.status = 'completed'
    RETURNING result_rank`;
  if (!rows.length) {
    if (attempt < 4) await new Promise(resolve => setTimeout(resolve, 250 * (attempt + 1)));
    continue;
  }
  return Response.json({ status: "recorded", interaction_id: id, query_id: query,
    artwork_id: artwork, result_rank: rows[0].result_rank, grade, relevance },
  { headers: { "Cache-Control": "no-store" } });
  }
  throw new RequestBoundaryError(404, "feedback_target_not_found", "Result not found; try again shortly.");
}

export async function mediaAllowed(key: string, env: PublicDataEnv): Promise<boolean> {
  const rows = await sqlFor(env)`SELECT 1 FROM catalog.artwork_objects o
    JOIN catalog.serving_artworks a USING (artwork_id)
    WHERE o.object_key = ${key} OR o.object_uri = ${`s3://artsearch-artifacts-alpha/${key}`}
    LIMIT 1`;
  return rows.length > 0;
}

export async function pruneTelemetry(env: PublicDataEnv): Promise<void> {
  await sqlFor(env)`SELECT product.prune_telemetry(interval '30 days')`;
}
