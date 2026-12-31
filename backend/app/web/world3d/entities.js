/* #479 PR-4B: pure entity registry for the living island.
   No DOM, no three.js — unit-testable in Node.

   Keys are stable presentation identities:
     location:<server id>
     character:<server id>
     object:<visual_instance_id>  (falls back to object:<server id> when a
                                   legacy row has no visual_instance_id)
   Local placement is visual-only and deterministic (occupant ring and
   frontage rows for objects at each location anchor). Server coords stay
   authoritative; a change in appearance_version marks the SAME entity as
   rebuild (geometry swap, identity preserved). Entities absent from the next
   snapshot are removed (despawn); camera state is never touched here. */

import { PIER_LENGTH, layoutClusters, layoutPosition } from "./layout.js";
import { formDescriptors } from "./materials.js";

/* Frontage convention (#479 PR-4B): buildings back onto -Z; occupants stand
   +0.9..1.6 and objects +1.85 in front of their own POI anchor. A deterministic
   clearance pass keeps every occupant, object and the hero >= 0.8 apart. */
export const FRONTAGE = Object.freeze({
  occupantMinZ: 0.9,
  occupantMaxZ: 1.6,
  objectZ: 1.85,
  minClearance: 0.8,
  maxPlotRadius: 2.5,
  nudgeStep: 0.4,
  maxNudges: 12,
});
const HOUSE_PAD = Object.freeze({ character: 0.2, object: 0.2 });

/* Same criticality vocabulary as the DOM Living Map (#289): derived from the
   event type, with the payload.critical hook honored. */
export const CRITICAL_EVENT_TYPES = new Set([
  "CHARACTER_DIED", "OBJECT_BURNING", "OBJECT_BURNED", "OBJECT_DESTROYED",
  "CRIME_COMMITED", "ARRESTED", "POWER_OUTAGE", "TASK_FAILED",
]);
export function isCriticalEvent(ev) {
  return Boolean(ev) && (CRITICAL_EVENT_TYPES.has(ev.event_type)
    || (!!ev.payload && ev.payload.critical === true));
}

/* Event markers grouped by mappable location, deduped by event id (generic
   feed envelope only — no fabricated cargo entities). Deterministic order. */
export function eventMarkers(events, locations) {
  const byId = new Map();
  for (const loc of Array.isArray(locations) ? locations : []) {
    if (loc && loc.id !== null && loc.id !== undefined) byId.set(String(loc.id), loc);
  }
  const unique = [];
  const seen = new Set();
  const list = Array.isArray(events) ? events : [];
  for (let i = 0; i < list.length; i++) {
    const ev = list[i];
    if (!ev) continue;
    const token = ev.id !== undefined && ev.id !== null ? `id:${ev.id}` : `i:${i}`;
    if (seen.has(token)) continue;
    seen.add(token);
    unique.push(ev);
  }
  const grouped = new Map();
  for (const ev of unique) {
    if (ev.location_id === null || ev.location_id === undefined) continue;
    const loc = byId.get(String(ev.location_id));
    if (!loc) continue;
    const pos = layoutPosition(loc);
    if (!pos) continue;
    const key = String(ev.location_id);
    const group = grouped.get(key) || {
      locationId: ev.location_id, x: pos.x, z: pos.z, count: 0,
      critical: false, lastEventId: null, title: "",
    };
    group.count += 1;
    group.critical = group.critical || isCriticalEvent(ev);
    group.lastEventId = ev.id ?? group.lastEventId;
    group.title = String(ev.text || ev.event_type || "Событие");
    grouped.set(key, group);
  }
  return [...grouped.values()].sort((a, b) => String(a.locationId).localeCompare(String(b.locationId)));
}

/* Deterministic frontage fan: alternating x sides along the frontage line,
   all dz inside the +0.9..1.6 band behind the pin. */
export function arrangementOffset(index, radius = 1.2) {
  const i = Number.isFinite(index) && index > 0 ? Math.floor(index) : 0;
  const side = i % 2 === 0 ? 1 : -1;
  const slot = Math.floor(i / 2);
  return [side * radius * (0.7 + slot * 0.6), slot % 2 === 0 ? 1.05 : 1.5];
}

/* Object frontage offsets: pier crates run along the deck; shop goods sit
   between the shop front wall (anchor z - 0.55) and its pin, beside the pin;
   every other location keeps the +1.85 frontage row. */
export function objectOffset(locationType, index, total = 1) {
  const i = Number.isFinite(index) && index > 0 ? Math.floor(index) : 0;
  if (locationType === "pier") {
    const columns = Math.ceil(Math.max(1, Number(total) || 1) / 2);
    const dx = 0.85 + (i % columns) * (PIER_LENGTH - 1.7) / Math.max(1, columns - 1);
    return [dx, [-0.48, 0.48][Math.floor(i / columns)] ?? 0.48];
  }
  if (locationType === "shop") {
    const side = i % 2 === 0 ? 1 : -1;
    const slot = Math.floor(i / 2);
    return [side * (0.95 + slot * 0.9), -0.15 - slot * 0.25];
  }
  return [[0, -0.92, 0.92][i % 3], FRONTAGE.objectZ + Math.floor(i / 3) * 0.9];
}

function houseBoxesFor(locations) {
  return formDescriptors(locations).filter((f) => f.kind === "house").map((f) => ({
    x: f.x, z: f.z, halfW: f.width / 2, halfD: f.depth / 2,
  }));
}

function inHouse(x, z, pad, houses) {
  return houses.some((h) => Math.abs(x - h.x) < h.halfW + pad
    && Math.abs(z - h.z) < h.halfD + pad);
}

function clearHouse(x, z, pad, houses, anchor, maxRadius) {
  if (!inHouse(x, z, pad, houses)) return { x, z };
  const exits = [];
  for (const h of houses) {
    const lx = h.halfW + pad, lz = h.halfD + pad;
    if (Math.abs(x - h.x) >= lx || Math.abs(z - h.z) >= lz) continue;
    exits.push({ x, z: h.z + lz }, { x, z: h.z - lz },
      { x: h.x + lx, z }, { x: h.x - lx, z });
  }
  let best = null;
  for (const c of exits) {
    if (inHouse(c.x, c.z, pad, houses)) continue;
    if (Math.hypot(c.x - anchor.x, c.z - anchor.z) > maxRadius + 1e-9) continue;
    const d = Math.hypot(c.x - x, c.z - z);
    if (!best || d < best.d - 1e-9
        || (Math.abs(d - best.d) <= 1e-9
          && (c.x < best.x || (c.x === best.x && c.z < best.z)))) {
      best = { x: c.x, z: c.z, d };
    }
  }
  if (best) return { x: best.x, z: best.z };
  let cz = z;
  for (let i = 0; i < 8; i++) {
    const hit = houses.find((h) => Math.abs(x - h.x) < h.halfW + pad
      && Math.abs(cz - h.z) < h.halfD + pad);
    if (!hit) return { x, z: cz };
    cz = hit.z - hit.halfD - pad - 0.01;
  }
  return { x, z: cz };
}

function resolvePlacement(baseX, baseZ, anchor, pad, houses, maxRadius, obstacles) {
  const clear = (x, z) => obstacles.every((o) =>
    Math.hypot(x - o.x, z - o.z) >= FRONTAGE.minClearance - 1e-9);
  for (let k = 0; k <= FRONTAGE.maxNudges; k++) {
    const offset = k === 0 ? 0
      : (k % 2 === 1 ? 1 : -1) * Math.ceil(k / 2) * FRONTAGE.nudgeStep;
    const cx = baseX + offset;
    if (Math.hypot(cx - anchor.x, baseZ - anchor.z) > maxRadius + 1e-9) continue;
    const p = clearHouse(cx, baseZ, pad, houses, anchor, maxRadius);
    if (Math.hypot(p.x - anchor.x, p.z - anchor.z) > maxRadius + 1e-9) continue;
    if (inHouse(p.x, p.z, pad, houses) || !clear(p.x, p.z)) continue;
    return p;
  }
  const fallback = clearHouse(baseX, baseZ, pad, houses, anchor, maxRadius);
  return fallback;
}

/* #477 PR-6: resident creature footprint radius (body + head + tail) and the
   deterministic candidate ring searched around her location anchor; the
   first candidate whose full footprint clears house boxes and the hero wins. */
export const EXILA_PAD = 1.5;
const EXILA_RADII = Object.freeze([2.0, 2.2, 2.4, 2.6]);
const EXILA_ANGLES = Object.freeze([
  0, Math.PI / 4, -Math.PI / 4, Math.PI / 2, -Math.PI / 2,
  3 * Math.PI / 4, -3 * Math.PI / 4, Math.PI,
]);

/* #490 D3: deterministic pier work slots for the projected resident
   activity. Offsets are relative to the pier anchor (deck runs +X from
   the anchor, width 2.5): dry mooring checks stand on the water-side
   frontage row; rain sorting stands at the sheltered landward workbench
   row. The slot is reserved BEFORE any viewer-dependent clearance, so
   both clients place the resident identically regardless of hero. */
export const PIER_ACTIVITY_SLOTS = Object.freeze({
  checking_moorings: Object.freeze({ slot: "frontage", dx: 2.2, dz: 0.48 }),
  sorting_under_cover: Object.freeze({ slot: "workbench", dx: 0.4, dz: -0.48 }),
});

export function pierActivitySlot(activity) {
  const spec = PIER_ACTIVITY_SLOTS[String(activity || "")];
  return spec ? { activity: String(activity), slot: spec.slot, dx: spec.dx, dz: spec.dz } : null;
}

export function entityKeyForLocation(id) { return `location:${id}`; }
export function entityKeyForCharacter(id) { return `character:${id}`; }
export function entityKeyForCreature(id) { return `creature:${id}`; }
export function entityKeyForObject(obj) {
  const token = obj && obj.visual_instance_id;
  return `object:${token || (obj && obj.id)}`;
}

function signatureOf(data) {
  return JSON.stringify(data);
}

function makeEntity(key, kind, data) {
  return { key, kind, data, signature: signatureOf(data) };
}

export function createEntityRegistry() {
  let current = new Map();

  function reconcile(snapshot = {}) {
    const locations = Array.isArray(snapshot.locations) ? snapshot.locations : [];
    const next = new Map();

    const locPos = new Map();
    for (const loc of locations) {
      const pos = layoutPosition(loc);
      if (pos) locPos.set(String(loc.id), { ...pos, type: loc.type });
    }
    const clusterByRoot = new Map();
    const clusterOfMember = new Map();
    for (const cluster of layoutClusters(locations)) {
      clusterByRoot.set(String(cluster.id), cluster);
      for (const memberId of cluster.members || []) {
        clusterOfMember.set(String(memberId), String(cluster.id));
      }
    }
    const houses = houseBoxesFor(locations);

    // 1. Locations (anchors + cluster membership).
    for (const loc of locations) {
      const key = entityKeyForLocation(loc.id);
      const pos = locPos.get(String(loc.id));
      if (!pos) continue;
      const cluster = clusterByRoot.get(String(loc.id)) || null;
      next.set(key, makeEntity(key, "location", {
        kind: "location",
        id: loc.id,
        name: loc.name || "",
        type: loc.type || "",
        parentId: loc.parent_id ?? null,
        x: pos.x,
        z: pos.z,
        clusterRoot: cluster ? true : clusterOfMember.get(String(loc.id)) || null,
        clusterSize: cluster ? cluster.size : null,
        clusterMembers: cluster ? cluster.members.map(String) : null,
      }));
    }

    // 2. Occupants: NPCs AND players (kind=player), deterministic frontage fan.
    const hero = snapshot.hero && Number.isFinite(snapshot.hero.x)
      && Number.isFinite(snapshot.hero.z) ? snapshot.hero : null;
    const heroId = hero && hero.id !== null && hero.id !== undefined
      ? String(hero.id) : null;
    // #490 D3: the pier activity projection joins by verified character +
    // location id. Its slot is computed from the pier anchor alone and
    // reserved before the hero obstacle exists, so placement never depends
    // on which player is the hero (or on camera/object cache state).
    const pierActivity = snapshot.pierActivity && typeof snapshot.pierActivity === "object"
      ? snapshot.pierActivity : null;
    const activitySlot = pierActivity ? pierActivitySlot(pierActivity.activity) : null;
    const activityReserved = new Map(); // character key -> {x,z,activity,slot}
    if (activitySlot && pierActivity.character_id != null
        && pierActivity.location_id != null) {
      const base = locPos.get(String(pierActivity.location_id));
      const loc = locations.find((l) => String(l.id) === String(pierActivity.location_id));
      if (base && loc && loc.type === "pier") {
        activityReserved.set(entityKeyForCharacter(pierActivity.character_id), {
          x: base.x + activitySlot.dx,
          z: base.z + activitySlot.dz,
          activity: activitySlot.activity,
          slot: activitySlot.slot,
        });
      }
    }
    // Hero pose is server-authoritative and fixed; every other entity clears it.
    const obstacles = [];
    for (const reserved of activityReserved.values()) obstacles.push({ x: reserved.x, z: reserved.z });
    if (hero) obstacles.push({ x: hero.x, z: hero.z });
    for (const loc of locations) {
      const base = locPos.get(String(loc.id));
      if (!base) continue;
      const occupants = (Array.isArray(loc.occupants) ? loc.occupants : [])
        .filter((o) => o && o.id !== null && o.id !== undefined
          && String(o.id) !== heroId)
        .slice()
        .sort((a, b) => String(a.id).localeCompare(String(b.id)));
      occupants.forEach((occ, index) => {
        const key = entityKeyForCharacter(occ.id);
        const [dx, dz] = arrangementOffset(index);
        const anchor = { x: base.x, z: base.z };
        // #490 D3: a reserved work slot wins verbatim (house clearance only,
        // never the hero/obstacle nudge) and joins the signature via data.
        const reserved = activityReserved.get(key);
        let placed;
        if (reserved && String(loc.id) === String(pierActivity.location_id)) {
          placed = clearHouse(reserved.x, reserved.z, HOUSE_PAD.character, houses, anchor, Infinity);
        } else {
          placed = resolvePlacement(base.x + dx, base.z + dz, anchor,
            HOUSE_PAD.character, houses, FRONTAGE.maxPlotRadius, obstacles);
          obstacles.push(placed);
        }
        next.set(key, makeEntity(key, "character", {
          kind: "character",
          id: occ.id,
          name: occ.name || "",
          role: occ.kind === "player" ? "player" : "npc",
          locationId: loc.id,
          anchorX: anchor.x,
          anchorZ: anchor.z,
          x: placed.x,
          z: placed.z,
          appearanceVersion: occ.appearance_version ?? null,
          ...(reserved ? { activity: reserved.activity, slot: reserved.slot } : {}),
        }));
      });
    }

    // 3. Hero (server-authoritative pose, existing interpolation upstream).
    if (hero) {
      const key = entityKeyForCharacter(hero.id);
      next.set(key, makeEntity(key, "character", {
        kind: "character",
        id: hero.id,
        name: hero.name || "",
        role: "hero",
        locationId: hero.locationId ?? null,
        x: hero.x,
        z: hero.z,
        moving: Boolean(hero.moving),
        appearanceVersion: hero.appearanceVersion ?? null,
      }));
    }

    // 3b. Resident creatures (#477 PR-6): from the creatures payload only
    // (never the occupant ring). Present at a location → one entity placed at
    // a fixed frontage slot; absent (boat_away / null location) → no entity.
    const creatures = Array.isArray(snapshot.creatures) ? snapshot.creatures : [];
    const orderedCreatures = creatures
      .filter((c) => c && c.id !== null && c.id !== undefined
        && c.location_id !== null && c.location_id !== undefined
        && c.state !== "boat_away")
      .slice()
      .sort((a, b) => String(a.id).localeCompare(String(b.id)));
    for (const creature of orderedCreatures) {
      const base = locPos.get(String(creature.location_id));
      if (!base) continue;
      const key = entityKeyForCreature(creature.id);
      const anchor = { x: base.x, z: base.z };
      let placed = null;
      for (const radius of EXILA_RADII) {
        for (const angle of EXILA_ANGLES) {
          const cx = base.x + Math.sin(angle) * radius;
          const cz = base.z + Math.cos(angle) * radius;
          if (inHouse(cx, cz, EXILA_PAD, houses)) continue;
          if (hero && Math.hypot(cx - hero.x, cz - hero.z) < EXILA_PAD + 0.5) continue;
          placed = { x: cx, z: cz };
          break;
        }
        if (placed) break;
      }
      if (!placed) {
        placed = { x: base.x, z: base.z + EXILA_RADII[EXILA_RADII.length - 1] };
      }
      // Reserve the whole footprint from later object placement.
      for (const [ox, oz] of [[0, 0], [1.1, 0], [-1.1, 0], [0, 1.0], [0, -1.0]]) {
        obstacles.push({ x: placed.x + ox, z: placed.z + oz });
      }
      next.set(key, makeEntity(key, "creature", {
        kind: "creature",
        id: creature.id,
        name: creature.name || "Эксила",
        role: creature.kind === "exila" ? "exila" : String(creature.kind || "creature"),
        locationId: creature.location_id,
        state: creature.state || "",
        anchorX: anchor.x,
        anchorZ: anchor.z,
        x: placed.x,
        z: placed.z,
      }));
    }

    // 4. Objects at visible locations (lazily fetched projection).
    const objectsByLocation = snapshot.objectsByLocation || {};
    const entries = objectsByLocation instanceof Map
      ? [...objectsByLocation.entries()]
      : Object.entries(objectsByLocation);
    entries.sort((a, b) => String(a[0]).localeCompare(String(b[0])));
    for (const [rawLocId, objects] of entries) {
      const base = locPos.get(String(rawLocId));
      if (!base || !Array.isArray(objects)) continue;
      const list = objects.slice().sort((a, b) => Number(a.id) - Number(b.id));
      list.forEach((obj, index) => {
        if (!obj) return;
        const key = entityKeyForObject(obj);
        const [dx, dz] = objectOffset(base.type, index, list.length);
        const anchor = { x: base.x, z: base.z };
        const radius = base.type === "pier" ? Infinity : FRONTAGE.maxPlotRadius;
        const placed = resolvePlacement(base.x + dx, base.z + dz, anchor,
          HOUSE_PAD.object, houses, radius, obstacles);
        obstacles.push(placed);
        const appearanceVersion = Number(obj.appearance_version ?? obj.appearanceVersion ?? 1);
        next.set(key, makeEntity(key, "object", {
          kind: "object",
          id: obj.id,
          locationId: Number(rawLocId),
          objectType: obj.object_type ?? obj.objectType ?? "",
          name: obj.name || "",
          visualInstanceId: obj.visual_instance_id ?? null,
          appearanceVersion: Number.isFinite(appearanceVersion) ? appearanceVersion : 1,
          anchorX: anchor.x,
          anchorZ: anchor.z,
          x: placed.x,
          z: placed.z,
        }));
      });
    }

    // 5. Diff against the previous registry.
    const ops = [];
    for (const [key, old] of current) {
      if (!next.has(key)) ops.push({ op: "remove", key, entity: old });
    }
    for (const [key, fresh] of next) {
      const old = current.get(key);
      if (!old) {
        ops.push({ op: "add", key, entity: fresh });
        continue;
      }
      const oldVersion = old.data.appearanceVersion ?? null;
      const newVersion = fresh.data.appearanceVersion ?? null;
      if (oldVersion !== null && newVersion !== null && oldVersion !== newVersion) {
        ops.push({ op: "rebuild", key, entity: fresh, previous: old });
      } else if (old.signature !== fresh.signature) {
        ops.push({ op: "update", key, entity: fresh, previous: old });
      }
    }
    ops.sort((a, b) => a.key.localeCompare(b.key) || a.op.localeCompare(b.op));
    current = next;
    return { ops, entities: [...current.values()] };
  }

  return {
    reconcile,
    get: (key) => current.get(key),
    has: (key) => current.has(key),
    list: () => [...current.values()],
    keys: () => [...current.keys()],
    get size() { return current.size; },
    reset() { current = new Map(); },
  };
}
