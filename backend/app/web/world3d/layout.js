/* #479 PR-4B: versioned authored visual layout for the 3D island.
   Pure math — no DOM, no three.js import — unit-testable in Node.

   The server's /locations x/y pair stays authoritative: terrain.js maps it
   onto the island (locationToTerrain); visual offsets compose settlements
   and the pier is projected to the shore at its authored latitude.
   Layout changes are presentation-only,
   deterministic, bounded to MAP_BOUNDS and never bound by location name.
   Bumping a value means bumping LAYOUT_VERSION (tests pin determinism). */

import { ISLAND_PLANE, MAP_BOUNDS, anchorClusters, locationToTerrain, terrain } from "./terrain.js";

// v3: use the east shoreline instead of translating every pier to one dock.
export const LAYOUT_VERSION = 3;
export const PIER_LENGTH = 6;

const ZERO = Object.freeze([0, 0]);
const clamp = (v, lo, hi) => Math.max(lo, Math.min(hi, v));
const { H } = terrain({});
const shoreStep = 0.25;
const eastLimit = ISLAND_PLANE.cx + ISLAND_PLANE.w / 2;

/* Find the land side of the waterline on this latitude. If the supplied
   coordinate is already offshore, start the eastward scan on nearby land. */
export function eastShoreX(x, z) {
  while (x > MAP_BOUNDS.minX && H(x, z) < 0.2) {
    x = Math.max(MAP_BOUNDS.minX, x - shoreStep);
  }
  while (x < eastLimit && H(x + shoreStep, z) >= 0.2) x += shoreStep;
  let water = x + shoreStep;
  for (let i = 0; i < 6; i++) {
    const mid = (x + water) / 2;
    if (H(mid, z) >= 0.2) x = mid;
    else water = mid;
  }
  return x;
}

/* Authored type offsets (terrain units). Keys are server location types. */
export const TYPE_OFFSETS = Object.freeze({
  island: [0, 0],
  settlement: [0, 0],
  shop: [-1.6, 1.1],
  workshop: [1.5, -1.3],
  kitchen: [1.2, 1.4],
  storage: [-1.9, -1.0],
  well: [0.8, -1.7],
  house: [0, 0],
});

/* Optional per-location-id overrides (stable server ids only, never names).
   Empty at version 3: the type table composes the current world; a later
   layout pass may pin specific server ids here. */
export const ID_OFFSETS = Object.freeze({});

export const LAYOUT = Object.freeze({
  version: LAYOUT_VERSION,
  typeOffsets: TYPE_OFFSETS,
  idOffsets: ID_OFFSETS,
});

function validOffset(pair) {
  return Array.isArray(pair) && pair.length === 2
    && Number.isFinite(pair[0]) && Number.isFinite(pair[1]);
}

/* Authored offset for a location: id override first, then its type, else 0. */
export function locationOffset(loc, layout = LAYOUT) {
  if (!loc) return ZERO;
  const typeTable = layout?.typeOffsets || {};
  const idTable = layout?.idOffsets || {};
  const byId = loc.id === null || loc.id === undefined
    ? undefined : idTable[String(loc.id)];
  if (validOffset(byId)) return [byId[0], byId[1]];
  const byType = typeTable[String(loc.type)];
  return validOffset(byType) ? [byType[0], byType[1]] : ZERO;
}

/* Server coords -> terrain -> authored offset, clamped to the island bounds.
   Missing/non-numeric server coords stay null (never an offset-only point). */
export function layoutPosition(loc, layout = LAYOUT) {
  const base = locationToTerrain(loc);
  if (!base) return null;
  const [dx, dz] = locationOffset(loc, layout);
  const z = clamp(base.z + dz, MAP_BOUNDS.minZ, MAP_BOUNDS.maxZ);
  let x = clamp(base.x + dx, MAP_BOUNDS.minX, MAP_BOUNDS.maxX);
  if (loc.type === "pier") x = clamp(eastShoreX(x, z) - 0.3, MAP_BOUNDS.minX, MAP_BOUNDS.maxX);
  return { x, z };
}

/* Every coordinate-bearing location as a placed anchor (deterministic input
   order). Includes its authored offset so tests can pin the composition. */
export function layoutAnchors(locations, layout = LAYOUT) {
  const out = [];
  for (const loc of Array.isArray(locations) ? locations : []) {
    const pos = layoutPosition(loc, layout);
    if (!pos) continue;
    const base = loc.type === "pier" ? locationToTerrain(loc) : null;
    out.push({
      id: loc.id,
      name: loc.name || "",
      type: loc.type || "",
      x: pos.x,
      z: pos.z,
      offset: base ? [pos.x - base.x, pos.z - base.z] : locationOffset(loc, layout),
    });
  }
  return out;
}

/* Settlement clusters from terrain.anchorClusters with the authored root
   offset applied to the cluster center (member list/types unchanged). */
export function layoutClusters(locations, layout = LAYOUT) {
  const byId = new Map(
    (Array.isArray(locations) ? locations : []).map((l) => [String(l.id), l]));
  return anchorClusters(locations).map((cluster) => {
    const root = byId.get(String(cluster.id));
    const pos = root ? layoutPosition(root, layout) : { x: cluster.x, z: cluster.z };
    return { ...cluster, x: pos.x, z: pos.z };
  });
}
