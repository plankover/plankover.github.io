/**
 * Plan Kover admin API.
 * Secrets are configured with `wrangler secret put`; never put them in source control.
 */
const API = "https://api.github.com";
const REPO = "plankover/plankover.github.io";
const DATA_PATH = "data/data.json";
const OVERRIDES_PATH = "data/admin-overrides.json";
const WORKFLOW = "telegram-collector.yml";
const COOKIE = "pk_admin_session";
const STATE_COOKIE = "pk_oauth_state";

function b64url(input) {
  const bytes = typeof input === "string"
    ? new TextEncoder().encode(input)
    : input instanceof ArrayBuffer
      ? new Uint8Array(input)
      : ArrayBuffer.isView(input)
        ? new Uint8Array(input.buffer, input.byteOffset, input.byteLength)
        : new Uint8Array(input);
  let binary = "";
  for (const b of bytes) binary += String.fromCharCode(b);
  return btoa(binary).replace(/=/g, "").replace(/\+/g, "-").replace(/\//g, "_");
}
function fromB64url(s) {
  const raw = atob(s.replace(/-/g, "+").replace(/_/g, "/") + "=".repeat((4 - s.length % 4) % 4));
  return Uint8Array.from(raw, c => c.charCodeAt(0));
}
async function hmac(value, secret) {
  const key = await crypto.subtle.importKey("raw", new TextEncoder().encode(secret), { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
  return b64url(await crypto.subtle.sign("HMAC", key, new TextEncoder().encode(value)));
}
async function signed(value, secret) {
  const body = b64url(JSON.stringify(value));
  return body + "." + await hmac(body, secret);
}
async function verifySigned(token, secret) {
  if (!token || !token.includes(".")) return null;
  const [body, sig] = token.split(".");
  if (await hmac(body, secret) !== sig) return null;
  try { return JSON.parse(new TextDecoder().decode(fromB64url(body))); } catch { return null; }
}
function cookies(request) {
  return Object.fromEntries((request.headers.get("Cookie") || "").split(";").map(v => v.trim()).filter(Boolean).map(v => {
    const i = v.indexOf("="); return [v.slice(0, i), decodeURIComponent(v.slice(i + 1))];
  }));
}
function cookie(name, value, maxAge) {
  return name + "=" + encodeURIComponent(value) + "; Path=/; HttpOnly; Secure; SameSite=None; Max-Age=" + maxAge;
}
function response(body, status = 200, headers = {}) {
  return new Response(body, { status, headers: { "Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store", ...headers } });
}
function json(data, status = 200, headers = {}) { return response(JSON.stringify(data), status, headers); }
const SITE_ORIGIN = "https://plankover.github.io";
function allowedOrigin(origin, env) {
  return origin === env.CORS_ORIGIN || origin === SITE_ORIGIN;
}
function cors(env, origin = env.CORS_ORIGIN) {
  return { "Access-Control-Allow-Origin": allowedOrigin(origin, env) ? origin : env.CORS_ORIGIN, "Access-Control-Allow-Credentials": "true", "Access-Control-Allow-Headers": "Content-Type", "Access-Control-Allow-Methods": "GET,POST,OPTIONS", "Vary": "Origin" };
}
async function ensureRefreshTable(env) {
  await env.DB.prepare("CREATE TABLE IF NOT EXISTS public_refresh (id INTEGER PRIMARY KEY CHECK (id = 1), requested_at INTEGER NOT NULL)").run();
}
async function publicRefreshRoute(request, env) {
  await ensureRefreshTable(env);
  if (request.method === "POST") {
    const now = Date.now();
    const claim = await env.DB.prepare(
      "INSERT INTO public_refresh (id, requested_at) VALUES (1, ?) ON CONFLICT(id) DO UPDATE SET requested_at = excluded.requested_at WHERE public_refresh.requested_at <= ?"
    ).bind(now, now - 60000).run();
    if (!claim.meta?.changes) return json({ ok: true, status: "cooldown", retryAfter: 60 }, 429);
    try {
      await gh(env, "/repos/" + REPO + "/actions/workflows/" + WORKFLOW + "/dispatches", {
        method: "POST", body: JSON.stringify({ ref: "main" })
      });
      return json({ ok: true, requestedAt: now, status: "queued" }, 202);
    } catch (error) {
      await env.DB.prepare("UPDATE public_refresh SET requested_at = 0 WHERE id = 1 AND requested_at = ?").bind(now).run();
      throw error;
    }
  }
  if (request.method === "GET") {
    const row = await env.DB.prepare("SELECT requested_at FROM public_refresh WHERE id = 1").first();
    if (!row?.requested_at) return json({ status: "idle" });
    const requestedAt = Number(row.requested_at);
    const runs = await gh(env, "/repos/" + REPO + "/actions/workflows/" + WORKFLOW + "/runs?event=workflow_dispatch&per_page=5");
    const run = (runs.workflow_runs || []).find(item => Date.parse(item.created_at || "") >= requestedAt - 15000);
    if (!run) return json({ status: "queued", requestedAt });
    if (run.status === "completed") return json({ status: "completed", conclusion: run.conclusion, requestedAt, completedAt: run.updated_at });
    return json({ status: run.status || "queued", requestedAt });
  }
  return json({ error: "Method not allowed" }, 405);
}
async function requireAdmin(request, env) {
  const token = cookies(request)[COOKIE];
  const session = await verifySigned(token, env.SESSION_SECRET);
  if (!session || session.exp < Date.now() || session.login !== env.ADMIN_GITHUB_LOGIN) return null;
  return session;
}
function concatBytes(...arrays) {
  const size = arrays.reduce((n, a) => n + a.length, 0);
  const out = new Uint8Array(size);
  let offset = 0;
  for (const a of arrays) { out.set(a, offset); offset += a.length; }
  return out;
}
function der(tag, content) {
  let length;
  if (content.length < 128) length = Uint8Array.of(content.length);
  else {
    const bytes = [];
    let n = content.length;
    while (n) { bytes.unshift(n & 255); n >>>= 8; }
    length = Uint8Array.of(0x80 | bytes.length, ...bytes);
  }
  return concatBytes(Uint8Array.of(tag), length, content);
}
function pkcs8KeyBytes(pem) {
  if (typeof pem !== "string" || !pem.trim()) {
    throw new Error("Missing Worker secret GITHUB_APP_PRIVATE_KEY in the Production environment.");
  }
  const clean = pem.replace(/\\n/g, "\n").trim();
  const body = clean.replace(/-----BEGIN [^-]+-----|-----END [^-]+-----|\s/g, "");
  const raw = Uint8Array.from(atob(body), c => c.charCodeAt(0));
  if (clean.includes("BEGIN PRIVATE KEY")) return raw;
  if (!clean.includes("BEGIN RSA PRIVATE KEY")) throw new Error("GitHub App key must be an RSA PEM private key.");
  const algorithm = Uint8Array.from([0x30,0x0d,0x06,0x09,0x2a,0x86,0x48,0x86,0xf7,0x0d,0x01,0x01,0x01,0x05,0x00]);
  const version = Uint8Array.from([0x02,0x01,0x00]);
  return der(0x30, concatBytes(version, algorithm, der(0x04, raw)));
}
function base64Utf8(value) {
  const bytes = new TextEncoder().encode(value);
  let binary = "";
  for (const byte of bytes) binary += String.fromCharCode(byte);
  return btoa(binary);
}
async function githubAppToken(env) {
  const now = Math.floor(Date.now() / 1000);
  const header = b64url(JSON.stringify({ alg: "RS256", typ: "JWT" }));
  const payload = b64url(JSON.stringify({ iat: now - 30, exp: now + 540, iss: env.GITHUB_APP_ID }));
  const keyDer = pkcs8KeyBytes(env.GITHUB_APP_PRIVATE_KEY);
  const key = await crypto.subtle.importKey("pkcs8", keyDer, { name: "RSASSA-PKCS1-v1_5", hash: "SHA-256" }, false, ["sign"]);
  const signature = await crypto.subtle.sign("RSASSA-PKCS1-v1_5", key, new TextEncoder().encode(header + "." + payload));
  const jwt = header + "." + payload + "." + b64url(signature);
  const r = await fetch(API + "/app/installations/" + env.GITHUB_INSTALLATION_ID + "/access_tokens", {
    method: "POST", headers: { Authorization: "Bearer " + jwt, Accept: "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "PlanKover-Admin" }
  });
  if (!r.ok) {
    const detail = await r.text();
    throw new Error("GitHub App token error: " + r.status + " — " + detail.slice(0, 500));
  }
  const tokenData = await r.json();
  if (!tokenData.token) throw new Error("GitHub App token response did not contain an access token.");
  return tokenData.token;
}
async function gh(env, path, options = {}) {
  const token = await githubAppToken(env);
  const r = await fetch(API + path, { ...options, headers: {
    Authorization: "Bearer " + token, Accept: "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "PlanKover-Admin", "Content-Type": "application/json", ...(options.headers || {})
  }});
  const body = await r.text();
  if (!r.ok) throw new Error("GitHub API " + r.status + ": " + body.slice(0, 400));
  return body ? JSON.parse(body) : null;
}
async function readRepoFile(env, path) {
  const file = await gh(env, "/repos/" + REPO + "/contents/" + path);
  if (!file || typeof file.content !== "string") {
    throw new Error("GitHub did not return file content for " + path + " (encoding: " + (file?.encoding || "unknown") + ").");
  }
  const bytes = Uint8Array.from(atob(file.content.replace(/\n/g, "")), c => c.charCodeAt(0));
  return { sha: file.sha, text: new TextDecoder().decode(bytes) };
}
async function writeRepoFile(env, path, content, sha, message) {
  return gh(env, "/repos/" + REPO + "/contents/" + path, {
    method: "PUT",
    body: JSON.stringify({ message, content: base64Utf8(content), ...(sha ? { sha } : {}), branch: "main" })
  });
}
async function audit(env, login, action, detail) {
  await env.DB.prepare("INSERT INTO audit_log (actor, action, detail, created_at) VALUES (?, ?, ?, ?)")
    .bind(login, action, JSON.stringify(detail || {}), new Date().toISOString()).run();
}
function normalizeName(v) { return String(v || "").toLocaleLowerCase("ru").replace(/[^а-яa-z0-9]/g, ""); }
function validateOverride(item) {
  if (!item || !["add", "remove", "update"].includes(item.action)) throw new Error("Неизвестный тип изменения.");
  if (item.action === "add") {
    const e = item.event || {};
    if (!String(e.name || "").trim()) throw new Error("Укажите название объекта.");
    if (!["full", "partial"].includes(e.type)) throw new Error("Выберите красный или жёлтый статус.");
    if (e.lat != null && (Number(e.lat) < -90 || Number(e.lat) > 90)) throw new Error("Некорректная широта.");
    if (e.lon != null && (Number(e.lon) < -180 || Number(e.lon) > 180)) throw new Error("Некорректная долгота.");
    if (e.radiusKm != null && (Number(e.radiusKm) <= 0 || Number(e.radiusKm) > 1000)) throw new Error("Радиус должен быть от 0 до 1000 км.");
  }
  if (item.action === "update") {
    const p = item.patch || {};
    if (p.lat != null && (!Number.isFinite(Number(p.lat)) || Number(p.lat) < -90 || Number(p.lat) > 90)) throw new Error("Некорректная широта центра.");
    if (p.lon != null && (!Number.isFinite(Number(p.lon)) || Number(p.lon) < -180 || Number(p.lon) > 180)) throw new Error("Некорректная долгота центра.");
    if ((p.lat != null) !== (p.lon != null)) throw new Error("Для переноса центра нужны обе координаты.");
    if (p.radiusKm != null && (!Number.isFinite(Number(p.radiusKm)) || Number(p.radiusKm) <= 0 || Number(p.radiusKm) > 1000)) throw new Error("Радиус должен быть от 0 до 1000 км.");
  }
  if (item.action !== "add" && !(item.target && (item.target.id || item.target.icao || item.target.name))) throw new Error("Не указан объект для изменения.");
}
async function apiRoute(request, env, path, session) {
  if (path === "/api/me" && request.method === "GET") return json({ login: session.login });
  if (path === "/api/dashboard" && request.method === "GET") {
    const [dataFile, runs, auditRows] = await Promise.all([
      readRepoFile(env, DATA_PATH),
      gh(env, "/repos/" + REPO + "/actions/runs?per_page=12"),
      env.DB.prepare("SELECT actor, action, detail, created_at FROM audit_log ORDER BY id DESC LIMIT 20").all()
    ]);
    const data = JSON.parse(dataFile.text);
    return json({
      updatedAt: data.updatedAt || null, restrictions: (data.restrictions || []).length, restrictionItems: data.restrictions || [],
      forecasts: (data.forecasts || []).length,
      runs: (runs.workflow_runs || []).map(x => ({ id: x.id, name: x.name, event: x.event, status: x.status, conclusion: x.conclusion, createdAt: x.created_at, url: x.html_url })),
      audit: auditRows.results || []
    });
  }
  if (path === "/api/overrides" && request.method === "GET") {
    try { return json(JSON.parse((await readRepoFile(env, OVERRIDES_PATH)).text)); }
    catch (e) { if (String(e).includes("GitHub API 404")) return json({ version: 1, items: [] }); throw e; }
  }
  if (path === "/api/overrides" && request.method === "POST") {
    const body = await request.json();
    if (!Array.isArray(body.items) || body.items.length > 500) return json({ error: "Некорректный список изменений." }, 400, cors(env));
    body.items.forEach(validateOverride);
    let sha = null;
    try { sha = (await readRepoFile(env, OVERRIDES_PATH)).sha; } catch (e) { if (!String(e).includes("GitHub API 404")) throw e; }
    const content = JSON.stringify({ version: 1, updatedAt: new Date().toISOString(), items: body.items }, null, 2) + "\n";
    await writeRepoFile(env, OVERRIDES_PATH, content, sha, "Admin: update map overrides");
    await audit(env, session.login, "overrides.updated", { count: body.items.length });
    return json({ ok: true, count: body.items.length });
  }
  if (path === "/api/dispatch" && request.method === "POST") {
    await gh(env, "/repos/" + REPO + "/actions/workflows/" + WORKFLOW + "/dispatches", {
      method: "POST", body: JSON.stringify({ ref: "main" })
    });
    await audit(env, session.login, "collector.dispatched", {});
    return json({ ok: true });
  }
  return json({ error: "Not found" }, 404, cors(env));
}
export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    const origin = request.headers.get("Origin");
    const headers = cors(env, origin || env.CORS_ORIGIN);
    if (request.method === "OPTIONS") {
      if (origin && !allowedOrigin(origin, env)) return json({ error: "Origin not allowed" }, 403);
      return new Response(null, { status: 204, headers });
    }
    if (origin && !allowedOrigin(origin, env)) return json({ error: "Origin not allowed" }, 403);
    try {
      if (url.pathname === "/admin") {
        return new Response(null, { status: 302, headers: { Location: env.ADMIN_URL, "Cache-Control": "no-store" } });
      }
      if (url.pathname === "/admin/") {
        const page = await fetch("https://raw.githubusercontent.com/" + REPO + "/main/admin/index.html", { cf: { cacheTtl: 60, cacheEverything: true } });
        if (!page.ok) return new Response("Admin interface unavailable", { status: 502 });
        return new Response(page.body, { status: 200, headers: { "Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store" } });
      }
      if (url.pathname === "/api/public-refresh") {
        if (origin !== SITE_ORIGIN) return json({ error: "Origin not allowed" }, 403, headers);
        if (request.method === "POST" && !request.headers.get("Content-Type")?.toLowerCase().startsWith("application/json")) {
          return json({ error: "JSON required" }, 415, headers);
        }
        const result = await publicRefreshRoute(request, env);
        const merged = new Headers(result.headers);
        for (const [k, v] of Object.entries(headers)) merged.set(k, v);
        return new Response(result.body, { status: result.status, headers: merged });
      }
      if (url.pathname === "/auth/login") {
        const state = b64url(crypto.getRandomValues(new Uint8Array(24)));
        const signedState = await signed({ state, exp: Date.now() + 600000 }, env.SESSION_SECRET);
        const redirect = "https://github.com/login/oauth/authorize?client_id=" + encodeURIComponent(env.OAUTH_CLIENT_ID) +
          "&redirect_uri=" + encodeURIComponent(env.OAUTH_CALLBACK_URL) + "&scope=read:user&state=" + state;
        return new Response(null, { status: 302, headers: { Location: redirect, "Set-Cookie": cookie(STATE_COOKIE, signedState, 600), "Cache-Control": "no-store" } });
      }
      if (url.pathname === "/auth/callback") {
        const state = await verifySigned(cookies(request)[STATE_COOKIE], env.SESSION_SECRET);
        if (!state || state.exp < Date.now() || state.state !== url.searchParams.get("state")) return new Response("OAuth state invalid", { status: 400 });
        const exchange = await fetch("https://github.com/login/oauth/access_token", {
          method: "POST", headers: { Accept: "application/json", "Content-Type": "application/json" },
          body: JSON.stringify({ client_id: env.OAUTH_CLIENT_ID, client_secret: env.OAUTH_CLIENT_SECRET, code: url.searchParams.get("code"), redirect_uri: env.OAUTH_CALLBACK_URL })
        });
        const tokenData = await exchange.json();
        if (!tokenData.access_token) return new Response("GitHub OAuth failed", { status: 401 });
        const userResponse = await fetch("https://api.github.com/user", { headers: { Authorization: "Bearer " + tokenData.access_token, Accept: "application/vnd.github+json", "User-Agent": "PlanKover-Admin" } });
        const user = await userResponse.json();
        if (!user.login || user.login.toLowerCase() !== env.ADMIN_GITHUB_LOGIN.toLowerCase()) return new Response("Доступ запрещён: этот GitHub-аккаунт не является администратором.", { status: 403 });
        const session = await signed({ login: user.login, exp: Date.now() + 8 * 60 * 60 * 1000 }, env.SESSION_SECRET);
        const headers = new Headers({ Location: env.ADMIN_URL, "Cache-Control": "no-store" });
        headers.append("Set-Cookie", cookie(COOKIE, session, 28800));
        headers.append("Set-Cookie", cookie(STATE_COOKIE, "", 0));
        return new Response(null, { status: 302, headers });
      }
      if (url.pathname === "/auth/logout") return new Response(null, { status: 302, headers: { Location: env.ADMIN_URL, "Set-Cookie": cookie(COOKIE, "", 0) } });
      if (url.pathname.startsWith("/api/")) {
        if (request.method !== "GET" && origin !== env.CORS_ORIGIN) return json({ error: "Origin not allowed" }, 403, headers);
        if (request.method !== "GET" && !request.headers.get("Content-Type")?.toLowerCase().startsWith("application/json")) return json({ error: "JSON required" }, 415, headers);
        const session = await requireAdmin(request, env);
        if (!session) return json({ error: "Требуется вход через GitHub." }, 401, headers);
        const result = await apiRoute(request, env, url.pathname, session);
        const merged = new Headers(result.headers);
        for (const [k, v] of Object.entries(headers)) merged.set(k, v);
        return new Response(result.body, { status: result.status, headers: merged });
      }
      return new Response("Plan Kover admin API", { status: 200 });
    } catch (error) {
      return json({ error: error.message || "Internal error" }, 500, headers);
    }
  }
};
