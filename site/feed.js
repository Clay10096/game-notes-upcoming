// A single bounded in-memory entry per storefront. Never replace good data with
// a failed, invalid or older response, including during a CDN rollout.
const FRESH_MS = 5 * 60_000;
const RETRY_MS = 60_000;

export async function fetchJson(path, optional = false, timeoutMs = 15_000) {
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const response = await fetch(path, { cache: "no-cache", signal: controller.signal });
    if (!response.ok) throw new Error("HTTP " + response.status);
    return await response.json();
  } catch (error) {
    if (optional) return null;
    throw error;
  } finally {
    clearTimeout(timeout);
  }
}

export function createFeed(read = fetchJson, now = Date.now) {
  const entries = new Map();
  function load(stem, validate, force = false) {
    if (!entries.has(stem)) entries.set(stem, { due: 0 });
    const entry = entries.get(stem);
    if (entry.pending) return entry.pending;
    if (!force && entry.good && now() < entry.due) return Promise.resolve(entry.good);
    entry.pending = Promise.all([
      read("./data/" + stem + ".json"), read("./data/" + stem + ".status.json", true)
    ]).then(([data, state]) => {
      const updated = Date.parse(data?.updatedAt);
      if (!validate(data) || !Number.isFinite(updated) || updated > now() + 300_000 ||
          (entry.good && updated < Date.parse(entry.good.data.updatedAt))) {
        throw new Error("清单无效或版本较旧");
      }
      const mismatch = !state || Date.parse(state.lastSuccessAt) !== updated ||
        state.region !== data.region || (state.store && state.store !== data.store);
      entry.due = now() + (mismatch ? RETRY_MS : FRESH_MS);
      entry.good = { data, state: mismatch ? null : state, mismatch, fallback: false };
      return entry.good;
    }).catch(error => {
      entry.due = now() + RETRY_MS;
      if (!entry.good) throw error;
      entry.good = { ...entry.good, fallback: true };
      return entry.good;
    }).finally(() => { entry.pending = null; });
    return entry.pending;
  }
  function due(stem) {
    const entry = entries.get(stem);
    return !entry?.pending && now() >= (entry?.due || 0);
  }
  return { load, due };
}

export function watchFeed(feed, currentStem, refresh) {
  const check = () => {
    if (!document.hidden && feed.due(currentStem())) refresh();
  };
  document.addEventListener("visibilitychange", check);
  window.addEventListener("pageshow", check);
  window.addEventListener("online", () => { if (!document.hidden) refresh(); });
  setInterval(check, 60_000);
}
