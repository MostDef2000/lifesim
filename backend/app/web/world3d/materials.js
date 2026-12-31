/* #479 PR-4B: ink-and-gold material palette, procedural textures and
   deterministic decorative scatter for the living island.

   Pure data/math at the top (Node-testable, no three.js import). The three.js
   factory takes the T namespace from the caller so this module never becomes
   a second renderer import. Procedural canvas textures adapt the Reineke-
   Harbor paint.js technique (flat wash + deterministic ink strokes) — NO
   Harbor generated illustrations and NO external assets. */

import { PIER_LENGTH, eastShoreX, layoutPosition } from "./layout.js";

export const PALETTE = Object.freeze({
  ink: 0x141b21,
  inkSoft: 0x2a333c,
  gold: 0xffc972,
  goldDeep: 0xd99a45,
  piling: 0xc79a5f,
  clay: 0x9a6442,
  clayDark: 0x7a3f2d,
  plaster: 0xe6d8b8,
  plasterWarm: 0xd9c59d,
  wood: 0x6b4a32,
  woodDark: 0x4a3222,
  dock: 0xd4aa70,
  teal: 0x30b4ae,
  stone: 0x8d8f86,
  leaf: 0x3f6b4a,
  leafDark: 0x2f5238,
  water: 0x436a74,
  sand: 0xd8c48f,
  marker: 0xc8553d,
});

/* Deterministic PRNG (mulberry32) — stable scatter across reloads. */
export function seededRandom(seed = 479) {
  let a = (Number(seed) >>> 0) || 1;
  return function next() {
    a = (a + 0x6d2b79f5) >>> 0;
    let t = a;
    t = Math.imul(t ^ (t >>> 15), t | 1);
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

const clamp = (v, lo, hi) => Math.max(lo, Math.min(hi, v));

/* Deterministic decorative scatter (trees/rocks). Decorative only — these
   are batched by the renderer; interactive entities keep their own identity
   and hit proxies (no Harbor baked-batch trap). */
export function scatterItems(options = {}) {
  const seed = options.seed ?? 479;
  const count = Math.max(0, Math.floor(options.count ?? 36));
  const minX = options.minX ?? -46;
  const maxX = options.maxX ?? 4;
  const minZ = options.minZ ?? -26;
  const maxZ = options.maxZ ?? 26;
  const types = Array.isArray(options.types) && options.types.length
    ? options.types : ["tree", "rock"];
  const avoid = Array.isArray(options.avoid) ? options.avoid : [];
  const rng = seededRandom(seed);
  const items = [];
  let attempts = 0;
  while (items.length < count && attempts < count * 25) {
    attempts += 1;
    const x = clamp(minX + rng() * (maxX - minX), minX, maxX);
    const z = clamp(minZ + rng() * (maxZ - minZ), minZ, maxZ);
    const kind = types[Math.floor(rng() * types.length) % types.length];
    const scale = kind === "tree" ? 0.7 + rng() * 0.8 : 0.35 + rng() * 0.5;
    const rot = rng() * Math.PI * 2;
    if (avoid.some((a) => Math.hypot(x - a.x, z - a.z) < (a.r ?? 2))) continue;
    items.push({
      id: `${kind}-${items.length}`,
      kind, x, z, scale, rot,
    });
  }
  return items;
}

/* Simple settlement/pier form descriptors from the authored layout.
   Houses back onto -Z with a shortened setback: front wall sits 0.55 behind
   the POI anchor (center 1.2 behind, depth 1.3). If the footprint would cover
   another POI anchor or house, it shifts sideways first, then further north. */
export const HOUSE_SETBACK = 1.2;
const HOUSE_WIDTH = 1.55;
const HOUSE_DEPTH = 1.3;
const HOUSE_HEIGHT = 1.25;
const HOUSE_GAP = 0.05;
const HOUSE_X_SHIFTS = Object.freeze([0, -0.9, 0.9, -1.8, 1.8]);

export function formDescriptors(locations) {
  const forms = [];
  const list = Array.isArray(locations) ? locations : [];
  const settlements = new Set(list.filter(l => l.type === "settlement").map(l => String(l.id)));
  const anchors = list.map(loc => ({ loc, pos: layoutPosition(loc) })).filter(({ pos }) => pos);
  const jitter = seededRandom(479);
  const houses = [];
  const coversAnchor = (x, z) => anchors.find(({ pos: p }) =>
    Math.abs(p.x - x) <= HOUSE_WIDTH / 2 && Math.abs(p.z - z) <= HOUSE_DEPTH / 2);
  const overlapsHouse = (x, z) => houses.find((h) =>
    Math.abs(h.x - x) < HOUSE_WIDTH + HOUSE_GAP
    && Math.abs(h.z - z) < HOUSE_DEPTH + HOUSE_GAP);
  for (const { loc, pos } of anchors) {
    const placement = { locationId: loc.id, ...pos };
    if (loc.type === "pier") {
      const shore = eastShoreX(pos.x, pos.z);
      const length = Math.max(PIER_LENGTH, shore - pos.x + 2);
      forms.push({ kind: "pier", ...placement, length, width: 2.5, shore });
    } else if (loc.type === "settlement") {
      forms.push({ kind: "cluster", ...placement, width: 5, depth: 4, height: 0.28 });
    } else if (loc.type === "house" || settlements.has(String(loc.parent_id))) {
      // Keep the POI on the frontage, not under its building.
      const x0 = pos.x + (jitter() - 0.5) * 0.12;
      let chosen = null;
      for (const shift of HOUSE_X_SHIFTS) {
        const x = x0 + shift;
        const z = pos.z - HOUSE_SETBACK;
        if (coversAnchor(x, z) || overlapsHouse(x, z)) continue;
        chosen = { x, z };
        break;
      }
      if (!chosen) {
        // Crowded plot: retract north in bounded deterministic steps.
        let x = x0, z = pos.z - HOUSE_SETBACK;
        for (let i = 0; i < 8; i++) {
          const hit = coversAnchor(x, z);
          if (hit) { z = hit.pos.z - HOUSE_DEPTH / 2 - HOUSE_GAP; continue; }
          break;
        }
        for (let i = 0; i < 8; i++) {
          const other = overlapsHouse(x, z);
          if (!other) break;
          z = other.z - HOUSE_DEPTH - HOUSE_GAP;
        }
        chosen = { x, z };
      }
      houses.push(chosen);
      forms.push({ kind: "house", ...placement, x: chosen.x, z: chosen.z,
        width: HOUSE_WIDTH, depth: HOUSE_DEPTH, height: HOUSE_HEIGHT });
    }
  }
  return forms;
}

/* ---------- procedural canvas paint (browser only, guarded) ---------- */

/* Harbor paint.js technique adapted: flat base wash + deterministic ink
   strokes. Returns a canvas-like node or null when no document is present. */
export function paintTexture(doc, kind = "plaster", size = 64) {
  if (!doc || typeof doc.createElement !== "function") return null;
  const canvas = doc.createElement("canvas");
  if (!canvas || typeof canvas.getContext !== "function") return null;
  const px = Math.max(16, Math.floor(size));
  canvas.width = px;
  canvas.height = px;
  const ctx = canvas.getContext("2d");
  if (!ctx || typeof ctx.fillRect !== "function") return null;
  const base = {
    plaster: "#e6d8b8", wood: "#6b4a32", stone: "#8d8f86",
    ink: "#141b21", gold: "#ffc972", clay: "#9a6442", dock: "#d4aa70",
  }[kind] || "#e6d8b8";
  ctx.fillStyle = base;
  ctx.fillRect(0, 0, px, px);
  // #490 D1: pier deck planks — deterministic transverse seams + grain.
  if (kind === "dock") {
    const planks = 6;
    ctx.globalAlpha = 0.55;
    ctx.strokeStyle = "#6b4a32";
    ctx.lineWidth = Math.max(1, px / 64);
    for (let i = 1; i < planks; i++) {
      const y = (px * i) / planks;
      ctx.beginPath();
      ctx.moveTo(0, y);
      ctx.lineTo(px, y);
      ctx.stroke();
    }
    ctx.globalAlpha = 0.18;
    const grain = seededRandom(490);
    for (let i = 0; i < 14; i++) {
      const y = grain() * px;
      ctx.beginPath();
      ctx.moveTo(0, y);
      ctx.lineTo(px, y + (grain() - 0.5) * 4);
      ctx.stroke();
    }
    ctx.globalAlpha = 1;
    return canvas;
  }
  const rng = seededRandom(`${kind}:${px}`.split("").reduce((n, c) => n * 31 + c.charCodeAt(0), 7));
  ctx.strokeStyle = kind === "plaster" || kind === "stone" ? "#141b21" : "#e6d8b8";
  ctx.globalAlpha = 0.22;
  ctx.lineWidth = Math.max(1, px / 48);
  for (let i = 0; i < 9; i++) {
    const y = rng() * px;
    const x = rng() * px;
    const len = px * (0.25 + rng() * 0.5);
    ctx.beginPath();
    if (typeof ctx.moveTo === "function") {
      ctx.moveTo(x, y);
      ctx.lineTo(x + len, y + (rng() - 0.5) * px * 0.25);
      if (typeof ctx.stroke === "function") ctx.stroke();
    }
  }
  ctx.globalAlpha = 1;
  return canvas;
}

/* Build the three.js material set from the palette. T is the vendored three
   namespace; doc is optional (procedural canvas maps only when available). */
export function createMaterialPalette(T, { document: doc = null } = {}) {
  const texture = (kind) => {
    const canvas = paintTexture(doc, kind);
    if (!canvas || typeof T.CanvasTexture !== "function") return null;
    const tex = new T.CanvasTexture(canvas);
    if (T.SRGBColorSpace !== undefined) tex.colorSpace = T.SRGBColorSpace;
    return tex;
  };
  const make = (color, extra = {}) => new T.MeshStandardMaterial({ color, ...extra });
  const plasterMap = texture("plaster");
  const woodMap = texture("wood");
  const dockMap = texture("dock");
  const lit = (color, extra = {}) => make(color, { emissive: color, emissiveIntensity: 0.16, ...extra });
  const materials = {
    ground: make(PALETTE.leafDark),
    plaster: lit(PALETTE.plaster, plasterMap ? { map: plasterMap } : {}),
    clay: make(PALETTE.clay),
    roof: lit(PALETTE.clayDark),
    wood: make(PALETTE.wood, woodMap ? { map: woodMap } : {}),
    woodDark: make(PALETTE.woodDark),
    piling: lit(PALETTE.piling),
    dock: lit(PALETTE.dock, dockMap ? { map: dockMap } : {}),
    // #490 D1: warm emissive windows + pier lantern (intensity driven by
    // the accepted snapshot phase in the renderer).
    window: make(0xffd9a0, { emissive: 0xffb45e, emissiveIntensity: 0.25 }),
    lantern: make(0xffe2b0, { emissive: 0xffc06a, emissiveIntensity: 0.4 }),
    stone: make(PALETTE.stone),
    leaf: make(PALETTE.leaf),
    leafDark: make(PALETTE.leafDark),
    gold: make(PALETTE.gold, { emissive: PALETTE.goldDeep, emissiveIntensity: 0.25 }),
    ink: make(PALETTE.ink),
    marker: make(PALETTE.marker),
    character: lit(PALETTE.teal),
    npc: lit(PALETTE.plaster),
    bread: lit(0xe2a55d),
    crate: lit(0xb98752),
    object: lit(0xc0ad98),
  };
  const textures = [plasterMap, woodMap, dockMap].filter(Boolean);
  return {
    materials,
    textures,
    dispose() {
      for (const m of Object.values(materials)) m.dispose();
      for (const tex of textures) tex.dispose();
    },
  };
}
