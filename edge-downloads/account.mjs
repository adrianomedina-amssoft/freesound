import { DAY, quota } from "./quota.mjs";

export const LEASE = 90_000;
const MAX_RANGES = 32;

function recordRange(receipt, { offset, length, size, closed }) {
  const ranges = [...(receipt.ranges || []), [offset, offset + length]].sort((a, b) => a[0] - b[0]);
  const merged = [];
  for (const [start, end] of ranges) {
    const last = merged.at(-1);
    if (last && start <= last[1]) last[1] = Math.max(last[1], end);
    else merged.push([start, end]);
  }
  const complete = closed && merged.length === 1 && merged[0][0] === 0 && merged[0][1] === size;
  return { ...receipt, complete, ranges: complete ? [] : merged };
}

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
    if (resume) {
      const { ranges } = receipt;
      const { offset } = options;
      if (offset === 0 && (!ranges || ranges[0]?.[0] === 0)) return { error: 409 };
      // Leave room for the prefix. A new isolated read may stop before it joins the next range.
      const limit = ranges?.[0]?.[0] > 0 ? MAX_RANGES - 1 : MAX_RANGES;
      if (offset > 0 && ranges?.length >= limit && !ranges.some(([a, b]) => a <= offset && offset <= b)) {
        return { error: 409 };
      }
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
      ranges: active.resume ? receipt.ranges : [],
    };
    storage.put("receipts", current);
    if (legacy) storage.delete("receipt");
    storage.put("active", { ...active, started: true, until: now + LEASE });
  } else if (action === "release" || action === "finish") {
    if (action === "finish" && active.started && receipt && options.length > 0) {
      storage.put("receipts", { ...receipts, [id]: recordRange(receipt, options) });
      if (legacy) storage.delete("receipt");
    }
    storage.delete("active");
  } else {
    storage.put("active", { ...active, until: now + LEASE });
  }
  return { ok: true };
}
