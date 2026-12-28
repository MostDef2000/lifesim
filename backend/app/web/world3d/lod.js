/* #479 PR-4B: camera-distance LOD bands with hysteresis + debounce.
   Pure state machine — no DOM, no three.js — unit-testable in Node.

   Bands:
     far  — anchors + clusters / pier (no props)
     mid  — + settlement houses / props
     near — + character detail / prop detail

   Hysteresis: entering a closer band uses a smaller threshold than leaving
   it (nearEnter 36 < nearExit 42; midEnter 78 < midExit 88), so a distance
   hovering on a boundary cannot flap. Debounce (120 ms) settles rapid zoom
   gestures; 4B loads are procedural, so a band change never cancels an
   in-flight network load — camera and anchors are never reset. */

export const BANDS = Object.freeze(["far", "mid", "near"]);

export const THRESHOLDS = Object.freeze({
  nearEnter: 36,
  nearExit: 42,
  midEnter: 78,
  midExit: 88,
});

export const DEBOUNCE_MS = 120;

/* One step of the hysteresis state machine. */
export function stepBand(current, distance, thresholds = THRESHOLDS) {
  if (!Number.isFinite(distance)) return current;
  const t = thresholds;
  if (current === "near") {
    if (distance <= t.nearExit) return "near";
    return distance > t.midExit ? "far" : "mid";
  }
  if (current === "mid") {
    if (distance < t.nearEnter) return "near";
    if (distance > t.midExit) return "far";
    return "mid";
  }
  // current === "far" (or unknown)
  if (distance < t.nearEnter) return "near";
  if (distance < t.midEnter) return "mid";
  return "far";
}

/* Visibility flags a renderer applies for a band. */
export function bandVisibility(band) {
  const isFar = band === "far";
  const isNear = band === "near";
  return {
    anchors: true,
    clusters: true,
    houses: !isFar,
    props: !isFar,
    characterDetail: isNear,
    objectDetail: isNear,
  };
}

export function createLod(options = {}) {
  const thresholds = options.thresholds || THRESHOLDS;
  const debounceMs = Number.isFinite(options.debounceMs)
    ? options.debounceMs : DEBOUNCE_MS;
  let band = options.initial && BANDS.includes(options.initial)
    ? options.initial : "far";
  let pending = null;
  let pendingSince = 0;

  function update(distance, now = 0) {
    const candidate = stepBand(pending || band, distance, thresholds);
    if (candidate === band) {
      pending = null;
      return band;
    }
    if (candidate !== pending) {
      pending = candidate;
      pendingSince = now;
    }
    if (now - pendingSince >= debounceMs) {
      band = candidate;
      pending = null;
    }
    return band;
  }

  return {
    get band() { return band; },
    get pending() { return pending; },
    update,
    force(next) {
      if (BANDS.includes(next)) {
        band = next;
        pending = null;
      }
      return band;
    },
    reset() {
      band = "far";
      pending = null;
      pendingSince = 0;
    },
  };
}
