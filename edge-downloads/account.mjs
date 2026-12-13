import { DAY, quota } from "./quota.mjs";

export const LEASE = 90_000;

export function transition(storage, now, action, id, token, options = {}) {
  if (typeof options === "boolean") options = { resume: options };
  const state = storage.get("quota") || {};
  const existing = storage.get("active");
  const active = existing?.until > now ? existing : null;
  const legacy = storage.get("receipt");
  const receipts = storage.get("receipts") || (legacy ? { [legacy.id]: legacy } : {});
  const receipt = receipts[id];
  if (action === "reserve") {
    if (active) return { retry: active.until };
    const resume = options.resume && receipt && !receipt.complete && receipt.until > now;
    if (options.resume && (!resume || (receipt.etag && options.etag && receipt.etag !== options.etag))) {
      return { error: 404 };
    }
    const retry = resume ? 0 : quota(state, now);
    if (retry) return { retry };
    storage.put("active", { id, token, until: now + LEASE, resume: Boolean(resume) });
    return { ok: true };
  }
  if (!active || active.token !== token || active.id !== id) return { error: 409 };
  if (action === "start" && !active.started) {
    if (!active.resume) quota(state, now, true);
    storage.put("quota", state);
    const current = Object.fromEntries(Object.entries(receipts).filter(([, value]) => value.until > now));
    current[id] = {
      until: active.resume ? receipt.until : now + DAY, complete: false, etag: options.etag || receipt?.etag || "",
    };
    storage.put("receipts", current);
    if (legacy) storage.delete("receipt");
    storage.put("active", { ...active, started: true, until: now + LEASE });
  } else if (action === "release" || action === "complete") {
    if (action === "complete" && receipt) {
      storage.put("receipts", { ...receipts, [id]: { ...receipt, complete: true } });
      if (legacy) storage.delete("receipt");
    }
    storage.delete("active");
  } else {
    storage.put("active", { ...active, until: now + LEASE });
  }
  return { ok: true };
}
