import { DurableObject } from "cloudflare:workers";
import { DAY, quota } from "./quota.mjs";

const LEASE = 90_000;
const COOKIE = "__Host-vs-transfer";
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

  transition(action, id, token, resume = false) {
    return this.ctx.storage.transactionSync(() => {
      const now = Date.now();
      const state = this.ctx.storage.kv.get("quota") || {};
      let active = this.ctx.storage.kv.get("active");
      const receipt = this.ctx.storage.kv.get("receipt");
      if (active?.until <= now) active = null;
      if (action === "reserve") {
        if (active) return { retry: active.until };
        const valid = resume && receipt?.id === id && !receipt.complete && receipt.until > now;
        if (resume && !valid) return { error: 404 };
        const retry = valid ? 0 : quota(state, now);
        if (retry) return { retry };
        this.ctx.storage.kv.put("active", { id, token, until: now + LEASE, resume: valid });
        return { ok: true };
      }
      if (active?.token !== token) return { error: 409 };
      if (action === "start") {
        if (!active.resume) quota(state, now, true);
        this.ctx.storage.kv.put("quota", state);
        this.ctx.storage.kv.put("receipt", { id, until: now + DAY, complete: false });
      }
      if (action === "release" || action === "complete") {
        if (action === "complete" && receipt?.id === id) {
          this.ctx.storage.kv.put("receipt", { ...receipt, complete: true });
        }
        this.ctx.storage.kv.delete("active");
      } else {
        this.ctx.storage.kv.put("active", { ...active, until: now + LEASE });
      }
      return { ok: true };
    });
  }
}

async function cookieKey(env) {
  return crypto.subtle.importKey("raw", encoder.encode(env.EDGE_SECRET), { name: "HMAC", hash: "SHA-256" },
    false, ["sign", "verify"]);
}

async function seal(grant, env) {
  const payload = b64(encoder.encode(JSON.stringify({ ...grant, until: Date.now() + DAY })));
  const sig = await crypto.subtle.sign("HMAC", await cookieKey(env), encoder.encode(payload));
  return payload + "." + b64(new Uint8Array(sig));
}

async function open(request, id, env) {
  const cookie = request.headers.get("Cookie")?.split(/;\s*/).find(pair => pair.startsWith(COOKIE + "="));
  if (!cookie) return null;
  try {
    const [body, sig] = cookie.slice(COOKIE.length + 1).split(".");
    if (!await crypto.subtle.verify("HMAC", await cookieKey(env), unb64(sig), encoder.encode(body))) return null;
    const value = JSON.parse(decoder.decode(unb64(body)));
    return value.id === id && value.until > Date.now() ? value : null;
  } catch {
    return null;
  }
}

function control(env, action, id) {
  return fetch(new URL("/vs/internal/edge-download/", env.DJANGO_ORIGIN), {
    method: "POST", redirect: "manual",
    headers: { "Authorization": "Bearer " + env.EDGE_SECRET, "Content-Type": "application/json" },
    body: JSON.stringify({ action, id }),
  });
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
    if (previous && !(await control(env, "resume", id)).ok) return new Response(null, { status: 404 });
    const result = previous ? null : await control(env, "redeem", id);
    if (result && !result.ok) return new Response(null, { status: result.status });
    const grant = previous || await result.json();
    const meta = await env.MEDIA.head(grant.key);
    if (!meta) return new Response(null, { status: 404 });
    const range = rangeFor(request, meta);
    if (range === false) return new Response(null, { status: 416, headers: { "Content-Range": "bytes */" + meta.size } });
    if (previous && (!range || range.offset === 0)) return new Response(null, { status: 409 });
    const account = env.ACCOUNTS.getByName(String(grant.account));
    const token = crypto.randomUUID();
    const reservation = await account.transition("reserve", id, token, Boolean(previous));
    if (reservation.retry) {
      return Response.json({ availableAt: new Date(reservation.retry).toISOString() }, {
        status: 429, headers: { "Retry-After": String(Math.max(1, Math.ceil((reservation.retry - Date.now()) / 1000))),
          "Cache-Control": "private, no-store" },
      });
    }
    if (!reservation.ok) return new Response(null, { status: reservation.error });
    let reader, first;
    try {
      const object = await env.MEDIA.get(grant.key, range ? { range } : {});
      if (!object) throw new Error("Object missing");
      reader = object.body.getReader();
      first = await reader.read();
      if (first.done) throw new Error("Empty download");
      if (!previous && !(await control(env, "started", id)).ok) throw new Error("Start rejected");
      if (!(await account.transition("start", id, token)).ok) throw new Error("Lease expired");
    } catch {
      await reader?.cancel().catch(() => {});
      await account.transition("release", id, token);
      return new Response(null, { status: 503 });
    }
    const size = range?.length ?? meta.size;
    const { readable, writable } = new FixedLengthStream(size);
    const writer = writable.getWriter();
    ctx.waitUntil((async () => {
      let completed = false;
      let renewAt = Date.now() + 30_000;
      try {
        for (let chunk = first; !chunk.done; chunk = await reader.read()) {
          for (let offset = 0; offset < chunk.value.length; offset += 64 * 1024) {
            const part = chunk.value.subarray(offset, offset + 64 * 1024);
            await scheduler.wait(Math.ceil(part.length * 1000 / RATE), { signal: request.signal });
            if (Date.now() >= renewAt) {
              if (!(await account.transition("renew", id, token)).ok) throw new Error("Lease expired");
              renewAt = Date.now() + 30_000;
            }
            await writer.write(part);
          }
        }
        await writer.close();
        completed = !range || range.offset + range.length === meta.size;
      } catch (error) {
        await writer.abort(error).catch(() => {});
        await reader.cancel().catch(() => {});
      } finally {
        await account.transition(completed ? "complete" : "release", id, token);
      }
    })());
    const headers = {
      "Content-Type": "application/zip", "Accept-Ranges": "bytes", "ETag": meta.httpEtag,
      "Content-Disposition": "attachment; filename*=UTF-8''" + encodeURIComponent(grant.filename),
      "Set-Cookie": COOKIE + "=" + await seal(grant, env) + "; Path=/; Secure; HttpOnly; SameSite=Lax; Max-Age=86400",
      "Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer",
    };
    if (range) headers["Content-Range"] = `bytes ${range.offset}-${range.offset + range.length - 1}/${meta.size}`;
    return new Response(readable, { status: range ? 206 : 200, headers });
  },
};
