/* #479 PR-4A: pure world/terrain math for the opt-in 3D island.
   No DOM, no three.js import — unit-testable in Node (tests/m479).

   The heightfield formula (rad / H / dock / floor / trail) is a selective
   port of the Reineke-Harbor prototype's `src/terrain.js` (same workspace,
   three@0.180.0 era). Only the math technique is ported — no Harbor assets,
   scenes, session/navigation authority or global UI. The formulas are kept
   numerically identical so the 4A terrain matches the reference heightfield
   (pinned values in tests/m479). */

const { sin, cos, hypot, abs, min, max } = Math;
const clamp = (x, l, h) => max(l, min(h, x));

/* Authored transform: the server's /locations x/y percentages (0..100,
   the same pair the DOM Living Map projects) map linearly onto a bounded
   rectangle of the Harbor island plateau/village area. SERVER COORDS STAY
   AUTHORITATIVE — this is a presentation projection only, documented here
   and pinned in tests. Missing/non-numeric axes return null (never zero). */
export const MAP_BOUNDS = Object.freeze({
  minX: -40, maxX: 10, minZ: -24, maxZ: 24,
});
/* Full heightfield mesh extent (Harbor plane 118 x 126 centred at -33, 0). */
export const ISLAND_PLANE = Object.freeze({
  w: 118, h: 126, cx: -33, cz: 0, segments: 104,
});

export function terrain({}) {
  const rad = (x, z) => 0.112 * Math.exp(-((z - 2) ** 2) / 41) * clamp((x + 1) / 7, 0, 1) + hypot((x + 33) / 47, z / 53) + 0.037 * sin(z * 0.29) + 0.026 * sin(x * 0.37 + z * 0.13) + 0.014 * cos(x + z * 0.5);

  function H(x, z) {
    let e = 1 - rad(x, z);
    return min(0.84 + max(0, -x - 21) * 0.017 * (5 + sin(x * 0.15) * 3 + cos(z * 0.34)) + max(0, abs(z) - 22) * 0.16, e * 13 + 0.17);
  }
  let dock = (x, z) => x > 7 && x < 31.6 && abs(z + 6) < 2, floor = (x, z) => dock(x, z) ? 0.94 : H(x, z);
  let roads = [[[-52, 28], [-29, 19], [-21, 12], [-12, 10], [-5, 4], [1, 1], [7, -6], [13, -6]], [[-29, -35], [-24, -19], [-21, -7], [-12, 10], [-7, 21], [4, 28]], [[-40, -7], [-21, -7], [-12, -11], [-3, -10], [7, -6]], [[-5, 4], [-3, -10], [0, -21], [-9, -33]]];
  let seg = roads.flatMap((a) => a.slice(1).map(([x, z], i) => {
    let [u, v] = a[i];
    return [x, z, u - x, v - z, (u - x) ** 2 + (v - z) ** 2];
  }));

  function trail(x, z) {
    let d = 1e5;
    for (let [u, v, a, b, k] of seg) {
      let t = clamp(((x - u) * a + (z - v) * b) / k, 0, 1);
      d = min(d, (x - u - a * t) ** 2 + (z - v - b * t) ** 2);
    }
    return Math.sqrt(d);
  }
  return { rad, H, dock, floor, trail };
}

/* Same completeness rule as the DOM map: BOTH axes must be finite numbers
   (0 is a valid coordinate, missing/absent/non-numeric is not). */
export function mapHasCoords(loc) {
  if (!loc || loc.x === null || loc.x === undefined || loc.y === null || loc.y === undefined) return false;
  return Number.isFinite(Number(loc.x)) && Number.isFinite(Number(loc.y));
}

/* Location x/y percent → terrain X/Z (bounded, deterministic). */
export function locationToTerrain(loc) {
  if (!mapHasCoords(loc)) return null;
  const px = clamp(Number(loc.x), 0, 100) / 100;
  const py = clamp(Number(loc.y), 0, 100) / 100;
  return {
    x: MAP_BOUNDS.minX + px * (MAP_BOUNDS.maxX - MAP_BOUNDS.minX),
    z: MAP_BOUNDS.minZ + py * (MAP_BOUNDS.maxZ - MAP_BOUNDS.minZ),
  };
}

/* Authoritative own-character pose on the terrain. Interpolates along the
   first ACTIVE MOVE task exactly like the DOM Living Map: fraction clamped
   to [0,1] over started_at..ends_at; otherwise stands at location_id. */
export function heroPose(self, locations, tasksData, gameTimestamp, position = locationToTerrain) {
  if (!self || !Array.isArray(locations)) return null;
  const startLoc = locations.find((l) => l.id === self.location_id) || null;
  const base = startLoc ? position(startLoc) : null;
  if (!base) return null;
  const pose = {
    x: base.x, z: base.z, locId: startLoc.id, moving: false,
    targetId: startLoc.id, progress: 1,
  };
  const active = tasksData && Array.isArray(tasksData.active) ? tasksData.active[0] : null;
  if (!active || active.task_type !== "MOVE") return pose;
  const params = active.parameters || {};
  const pathIds = Array.isArray(params.path) && params.path.length ? params.path : null;
  const targetId = pathIds ? pathIds[pathIds.length - 1] : params.location_id;
  const targetLoc = locations.find((l) => l.id == targetId);
  const started = Number(active.started_at);
  const ends = Number(active.ends_at);
  const ts = Number(gameTimestamp);
  if (base === null || !Number.isFinite(started) || !Number.isFinite(ends)
      || !Number.isFinite(ts) || ends <= started) return pose;
  const f = clamp((ts - started) / (ends - started), 0, 1);
  // #479 PR-4E: multi-waypoint quote path — the hero walks the polyline
  // through every intermediate location (client-side visual only). The
  // 1–2 waypoint legacy path keeps its exact linear behavior and pinned shape.
  if (pathIds && pathIds.length > 2) {
    // The task path normally already starts at the origin location — only
    // prepend the base pose when the first waypoint is a different location.
    const startsAtBase = String(pathIds[0]) === String(startLoc.id);
    const waypoints = startsAtBase ? [] : [base];
    for (const id of pathIds) {
      const loc = locations.find((l) => l.id == id);
      const point = loc ? position(loc) : null;
      // An incomplete waypoint chain never fabricates a trajectory.
      if (!point) return pose;
      waypoints.push(point);
    }
    if (waypoints.length < 2) return pose;
    const spans = [];
    let total = 0;
    for (let i = 1; i < waypoints.length; i += 1) {
      const length = hypot(waypoints[i].x - waypoints[i - 1].x,
        waypoints[i].z - waypoints[i - 1].z);
      spans.push(length);
      total += length;
    }
    let x = waypoints[waypoints.length - 1].x;
    let z = waypoints[waypoints.length - 1].z;
    if (total > 0) {
      let remaining = f * total;
      x = waypoints[0].x;
      z = waypoints[0].z;
      for (let i = 0; i < spans.length; i += 1) {
        const span = spans[i];
        if (remaining <= span || i === spans.length - 1) {
          const ratio = span > 0 ? clamp(remaining / span, 0, 1) : 1;
          x = waypoints[i].x + (waypoints[i + 1].x - waypoints[i].x) * ratio;
          z = waypoints[i].z + (waypoints[i + 1].z - waypoints[i].z) * ratio;
          break;
        }
        remaining -= span;
      }
    }
    return {
      x,
      z,
      locId: startLoc.id,
      moving: f < 1,
      targetId: targetLoc ? targetLoc.id : pathIds[pathIds.length - 1],
      progress: f,
    };
  }
  const to = targetLoc ? position(targetLoc) : null;
  if (!to) return pose;
  return {
    x: base.x + (to.x - base.x) * f,
    z: base.z + (to.z - base.z) * f,
    locId: startLoc.id,
    moving: f < 1,
    targetId: targetLoc.id,
    progress: f,
  };
}

/* Settlement hint clusters: root locations (parent_id null/missing/unknown)
   with their coordinate-bearing children. Renderer turns each into a
   simple mass (4A art detail is a later PR). Deterministic order by input. */
export function anchorClusters(locations) {
  const list = (Array.isArray(locations) ? locations : []).filter((l) => mapHasCoords(l));
  const ids = new Set(list.map((l) => String(l.id)));
  const roots = list.filter((l) => l.parent_id === null || l.parent_id === undefined
    || !ids.has(String(l.parent_id)));
  return roots.map((root) => {
    const members = [root, ...list.filter((l) => String(l.parent_id) === String(root.id))];
    const t = locationToTerrain(root);
    return {
      id: root.id,
      name: root.name || "",
      x: t.x,
      z: t.z,
      size: Math.min(4, 1.4 + 0.6 * members.length),
      members: members.map((m) => m.id),
      types: members.map((m) => m.type),
    };
  });
}
