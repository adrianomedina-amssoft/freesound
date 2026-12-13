import { DurableObject } from "cloudflare:workers";
import { DAY, quota } from "./quota.mjs";
import { transition } from "./account.mjs";

const COOKIE = "__Secure-vs-transfer";
const LEGACY_COOKIE = "__Host-vs-transfer";
const RATE = 2_000_000;
const encoder = new TextEncoder();
const decoder = new TextDecoder();
const b64 = bytes => btoa(String.fromCharCode(...bytes)).replaceAll("+", "-").replaceAll("/", "_").replaceAll("=", "");
const unb64 = text => Uint8Array.from(atob(text.replaceAll("-", "+").replaceAll("_", "/")), c => c.charCodeAt(0));

export class Account extends DurableObject {
  availableAt() {
    const now = Date.now();
    const active = this.ctx.storage.kv.get("active");
    const at = quota(this.ctx.storage.kv.get("quota") || {}, now);
    return { at: at || (active?.until > now ? active.until : 0), quota: Boolean(at) };
  }

  transition(action, id, token, options) {
    return this.ctx.storage.transactionSync(() => transition(this.ctx.storage.kv, Date.now(), action, id, token, options));
  }
}

async function cookieKey(env) {
  return crypto.subtle.importKey("raw", encoder.encode(env.EDGE_SECRET), { name: "HMAC", hash: "SHA-256" },
    false, ["sign", "verify"]);
}

async function seal(grant, env) {
  const payload = b64(encoder.encode(JSON.stringify(grant)));
  const sig = await crypto.subtle.sign("HMAC", await cookieKey(env), encoder.encode(payload));
  return payload + "." + b64(new Uint8Array(sig));
}

async function open(request, id, env) {
  const cookies = request.headers.get("Cookie")?.split(/;\s*/) || [];
  const cookie = cookies.find(pair => pair.startsWith(COOKIE + "=")) ||
    cookies.find(pair => pair.startsWith(LEGACY_COOKIE + "="));
  if (!cookie) return null;
  try {
    const [body, sig] = cookie.slice(cookie.indexOf("=") + 1).split(".");
    if (!await crypto.subtle.verify("HMAC", await cookieKey(env), unb64(sig), encoder.encode(body))) return null;
    const value = JSON.parse(decoder.decode(unb64(body)));
    return value.id === id && value.until > Date.now() ? value : null;
  } catch {
    return null;
  }
}

async function control(env, action, id) {
  try {
    return await fetch(new URL("/vs/internal/edge-download/", env.DJANGO_ORIGIN), {
      method: "POST", redirect: "manual",
      signal: AbortSignal.timeout(8000),
      headers: { "Authorization": "Bearer " + env.EDGE_SECRET, "Content-Type": "application/json" },
      body: JSON.stringify({ action, id }),
    });
  } catch {
    return new Response(null, { status: 503 });
  }
}

async function streamStep(operation) {
  const timer = new AbortController();
  try {
    return await Promise.race([operation, scheduler.wait(25_000, { signal: timer.signal }).then(() => {
      throw new Error("Download stream idle");
    })]);
  } finally {
    timer.abort();
  }
}

function rangeFor(request, meta) {
  const validator = request.headers.get("If-Range");
  if (validator && validator !== meta.httpEtag) return null;
  const match = /^bytes=(\d{0,15})-(\d{0,15})$/.exec(request.headers.get("Range") || "");
  if (!match || !(match[1] || match[2])) return null;
  const start = match[1] ? +match[1] : Math.max(0, meta.size - +match[2]);
  const end = match[1] && match[2] ? Math.min(+match[2], meta.size - 1) : meta.size - 1;
  return start > end ? false : { offset: start, length: end - start + 1 };
}

export default {
  async fetch(request, env, ctx) {
    if (!env.EDGE_SECRET) return new Response(null, { status: 503 });
    const status = /^\/status\/([0-9]{1,18})$/.exec(new URL(request.url).pathname);
    if (status && request.method === "GET" && request.headers.get("Authorization") === "Bearer " + env.EDGE_SECRET) {
      const { at, quota } = await env.ACCOUNTS.getByName(status[1]).availableAt();
      return Response.json({ availableAt: quota ? new Date(at).toISOString() : null }, {
        status: at ? 429 : 200, headers: { "Cache-Control": "private, no-store" },
      });
    }
    const id = /^\/start\/([A-Za-z0-9_-]{32})$/.exec(new URL(request.url).pathname)?.[1];
    if (!id || request.method !== "GET") return new Response(null, { status: 404 });
    const previous = await open(request, id, env);
    if (previous) {
      const authorization = await control(env, "resume", id);
      if (!authorization.ok) return new Response(null, { status: authorization.status });
    }
    const result = previous ? null : await control(env, "redeem", id);
    if (result && !result.ok) return new Response(null, { status: result.status });
    const grant = previous || { ...await result.json(), until: Date.now() + DAY };
    let meta;
    try {
      meta = await streamStep(env.MEDIA.head(grant.key));
    } catch {
      return new Response(null, { status: 503, headers: { "Cache-Control": "private, no-store" } });
    }
    if (!meta) return new Response(null, { status: 404 });
    const range = rangeFor(request, meta);
    if (range === false) return new Response(null, { status: 416, headers: { "Content-Range": "bytes */" + meta.size } });
    if (previous && !range) return new Response(null, { status: 409 });
    const account = env.ACCOUNTS.getByName(String(grant.account));
    const token = crypto.randomUUID();
    const reservation = await account.transition("reserve", id, token, {
      resume: Boolean(previous), etag: meta.httpEtag, offset: range?.offset,
    });
    if (reservation.retry) {
      return Response.json({ availableAt: new Date(reservation.retry).toISOString() }, {
        status: 429, headers: { "Retry-After": String(Math.max(1, Math.ceil((reservation.retry - Date.now()) / 1000))),
          "Cache-Control": "private, no-store" },
      });
    }
    if (!reservation.ok) return new Response(null, { status: reservation.error });
    let reader, first, failure = 503;
    try {
      const object = await streamStep(env.MEDIA.get(grant.key, range ? { range } : {}));
      if (!object) throw new Error("Object missing");
      reader = object.body.getReader();
      if (object.httpEtag !== meta.httpEtag) throw new Error("Object changed during download preparation");
      first = await streamStep(reader.read());
      if (first.done) throw new Error("Empty download");
      if (!(await account.transition("renew", id, token)).ok) throw new Error("Lease expired");
      if (!previous) {
        const started = await control(env, "started", id);
        if (!started.ok) {
          if ([404, 409].includes(started.status)) failure = started.status;
          throw new Error("Start rejected");
        }
      }
      if (!(await account.transition("start", id, token, { etag: meta.httpEtag })).ok) throw new Error("Lease expired");
    } catch {
      await reader?.cancel().catch(() => {});
      await account.transition("release", id, token);
      return new Response(null, { status: failure });
    }
    const size = range?.length ?? meta.size;
    const { readable, writable } = new FixedLengthStream(size);
    const writer = writable.getWriter();
    ctx.waitUntil((async () => {
      let closed = false;
      let sent = 0;
      let renewAt = Date.now() + 30_000;
      try {
        for (let chunk = first; !chunk.done; chunk = await streamStep(reader.read())) {
          for (let offset = 0; offset < chunk.value.length; offset += 64 * 1024) {
            const part = chunk.value.subarray(offset, offset + 64 * 1024);
            await scheduler.wait(Math.ceil(part.length * 1000 / RATE), { signal: request.signal });
            if (Date.now() >= renewAt) {
              if (!(await account.transition("renew", id, token)).ok) throw new Error("Lease expired");
              renewAt = Date.now() + 30_000;
            }
            await streamStep(writer.write(part));
            sent += part.length;
          }
        }
        await streamStep(writer.close());
        closed = true;
      } catch (error) {
        await writer.abort(error).catch(() => {});
        await reader.cancel().catch(() => {});
      } finally {
        await account.transition("finish", id, token, {
          offset: range?.offset ?? 0, length: sent, size: meta.size, closed,
        });
      }
    })());
    const headers = {
      "Content-Type": "application/zip", "Accept-Ranges": "bytes", "ETag": meta.httpEtag,
      "Content-Disposition": "attachment; filename*=UTF-8''" + encodeURIComponent(grant.filename),
      "Set-Cookie": COOKIE + "=" + await seal(grant, env) + `; Path=/start/${id}; Secure; HttpOnly; SameSite=Lax; Max-Age=${Math.max(0, Math.floor((grant.until - Date.now()) / 1000))}`,
      "Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer",
    };
    if (range) headers["Content-Range"] = `bytes ${range.offset}-${range.offset + range.length - 1}/${meta.size}`;
    return new Response(readable, { status: range ? 206 : 200, headers });
  },
};
