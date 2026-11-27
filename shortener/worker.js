/**
 * meshlinks — short links for alert messages.
 *
 * Routes:
 *   POST /api/link   { "key": "q:ci41363495", "url": "https://..." }   (Bearer LINK_TOKEN)
 *   GET  /q/<slug>   302 -> stored URL
 *   GET  /f/<slug>   302 -> stored URL
 *   GET  /healthz    200 "ok"
 *   GET  /           302 -> env.ROOT_REDIRECT
 *
 * Bindings:
 *   LINKS          KV namespace
 *   LINK_TOKEN     secret used by POST /api/link
 *   ROOT_REDIRECT  optional; where non-link paths go (default https://example.com/)
 */

const KEY_RE = /^(q|f):([a-z0-9][a-z0-9_-]{0,63})$/;
const PATH_RE = /^\/(q|f)\/([A-Za-z0-9_-]{1,64})\/?$/;
const ONE_YEAR = 60 * 60 * 24 * 365;
const DEFAULT_REDIRECT = "https://example.com/";

function json(body, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json", "cache-control": "no-store" },
  });
}

function isAuthorized(req, env) {
  if (!env.LINK_TOKEN) return false;
  const header = req.headers.get("authorization") || "";
  const expected = `Bearer ${env.LINK_TOKEN}`;
  if (header.length !== expected.length) return false;
  // constant-time compare
  let diff = 0;
  for (let i = 0; i < header.length; i++) diff |= header.charCodeAt(i) ^ expected.charCodeAt(i);
  return diff === 0;
}

function redirectHome(env) {
  return Response.redirect(env.ROOT_REDIRECT || DEFAULT_REDIRECT, 302);
}

async function createLink(req, env) {
  if (!isAuthorized(req, env)) return json({ error: "unauthorized" }, 401);

  let body;
  try {
    body = await req.json();
  } catch {
    return json({ error: "bad json" }, 400);
  }

  const key = String(body?.key ?? "");
  const target = String(body?.url ?? "");
  const match = KEY_RE.exec(key);
  if (!match) return json({ error: "bad key" }, 400);

  let parsed;
  try {
    parsed = new URL(target);
  } catch {
    return json({ error: "bad url" }, 400);
  }
  if (parsed.protocol !== "https:") return json({ error: "https only" }, 400);

  await env.LINKS.put(key, target, { expirationTtl: ONE_YEAR });

  const origin = new URL(req.url).origin;
  return json({ ok: true, short: `${origin}/${match[1]}/${match[2]}` });
}

async function resolveLink(kind, slug, env) {
  const target = await env.LINKS.get(`${kind}:${slug}`, { cacheTtl: 60 });
  if (!target) {
    return new Response("link not found\n", {
      status: 404,
      headers: { "content-type": "text/plain;charset=utf-8", "cache-control": "no-store" },
    });
  }
  return new Response(null, {
    status: 302,
    headers: { location: target, "cache-control": "public, max-age=300" },
  });
}

export default {
  async fetch(req, env) {
    const url = new URL(req.url);
    const path = url.pathname;

    if (req.method === "POST" && path === "/api/link") {
      return createLink(req, env);
    }

    if ((req.method === "GET" || req.method === "HEAD") && path !== "/") {
      const match = PATH_RE.exec(path);
      if (match) return resolveLink(match[1], match[2], env);
    }

    if (path === "/healthz") {
      return new Response("ok\n", { headers: { "content-type": "text/plain;charset=utf-8" } });
    }

    if (req.method === "GET" || req.method === "HEAD") {
      return redirectHome(env);
    }

    return new Response("not found\n", {
      status: 404,
      headers: { "content-type": "text/plain;charset=utf-8" },
    });
  },
};