export const HOUR = 3_600_000;
export const DAY = 24 * HOUR;

export function quota(state, now, consume = false) {
  if (state.restrictedUntil && now >= state.restrictedUntil) {
    Object.assign(state, { restrictedUntil: 0, blocks: 0, lastBlock: 0, pauseUntil: 0, starts: [], next: 0 });
  }
  if (now < (state.pauseUntil || 0)) return state.pauseUntil;
  if (state.restrictedUntil) {
    if (now < (state.next || 0)) return Math.min(state.next, state.restrictedUntil);
    if (consume) state.next = now + HOUR;
    return 0;
  }
  if (state.lastBlock && now - state.lastBlock >= DAY) {
    state.blocks = 0;
    state.lastBlock = 0;
  }
  state.starts = (state.starts || []).filter(at => now - at < HOUR);
  if (consume) {
    state.starts.push(now);
    if (state.starts.length === 5) {
      state.blocks = (state.blocks || 0) + 1;
      state.lastBlock = now;
      state.pauseUntil = now + HOUR;
      state.starts = [];
      if (state.blocks === 3) state.restrictedUntil = state.pauseUntil + DAY;
    }
  }
  return 0;
}
