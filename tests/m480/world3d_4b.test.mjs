import assert from "node:assert/strict";
import { test } from "node:test";
import {
  MAP_BOUNDS, anchorClusters, heroPose, locationToTerrain, terrain,
} from "../../backend/app/web/world3d/terrain.js";
import {
  LAYOUT_VERSION, TYPE_OFFSETS, eastShoreX, layoutAnchors, layoutClusters, layoutPosition,
  locationOffset,
} from "../../backend/app/web/world3d/layout.js";
import {
  FRONTAGE, arrangementOffset, createEntityRegistry, entityKeyForObject, eventMarkers,
  isCriticalEvent, objectOffset,
} from "../../backend/app/web/world3d/entities.js";
import {
  DEBOUNCE_MS, THRESHOLDS, bandVisibility, createLod, stepBand,
} from "../../backend/app/web/world3d/lod.js";
import {
  HOUSE_SETBACK, PALETTE, formDescriptors, paintTexture, scatterItems, seededRandom,
} from "../../backend/app/web/world3d/materials.js";

const close = (a, b) => assert.ok(Math.abs(a - b) < 1e-9, `${a} != ${b}`);

test("layout transform is deterministic, offset-only and bounded", () => {
  assert.equal(LAYOUT_VERSION, 3);
  const shop = { id: 2, type: "shop", x: 50, y: 50 };
  const base = locationToTerrain(shop);
  const first = layoutPosition(shop);
  const second = layoutPosition(shop);
  assert.deepEqual(first, second);
  assert.equal(first.x, base.x + TYPE_OFFSETS.shop[0]);
  assert.equal(first.z, base.z + TYPE_OFFSETS.shop[1]);
  assert.deepEqual(locationOffset({ id: 99, type: "unknown" }), [0, 0]);
  // Server coords stay authoritative: a missing axis still yields no point.
  assert.equal(layoutPosition({ x: 50, y: null, type: "shop" }), null);
  // Clamping keeps edge locations inside MAP_BOUNDS even with an offset.
  const edge = layoutPosition({ id: 1, type: "shop", x: 0, y: 0 });
  assert.ok(edge.x >= MAP_BOUNDS.minX && edge.z >= MAP_BOUNDS.minZ);
  // Id override table wins over the type table.
  const custom = {
    typeOffsets: { shop: [9, 9] }, idOffsets: { "2": [1, -2] },
  };
  assert.deepEqual(locationOffset(shop, custom), [1, -2]);
  const anchored = layoutPosition(shop, custom);
  assert.equal(anchored.x, base.x + 1);
  assert.equal(anchored.z, base.z - 2);
  const locs = [
    { id: 1, type: "settlement", x: 45, y: 50 },
    { id: 2, parent_id: 1, type: "shop", x: 50, y: 45 },
    { id: 7, type: "pier", x: 46, y: 91 },
  ];
  const anchors = layoutAnchors(locs);
  assert.deepEqual(anchors.map((a) => a.id), [1, 2, 7]);
  for (const a of anchors) {
    assert.ok(a.x >= MAP_BOUNDS.minX && a.x <= MAP_BOUNDS.maxX);
    assert.ok(a.z >= MAP_BOUNDS.minZ && a.z <= MAP_BOUNDS.maxZ);
  }
  assert.deepEqual(layoutAnchors(locs), anchors);
  const clusters = layoutClusters(locs);
  assert.deepEqual(clusters.map((c) => c.members).sort(), anchorClusters(locs).map((c) => c.members).sort());
  const clusterOne = clusters.find((c) => c.id === 1);
  assert.equal(clusterOne.x, anchors[0].x);
  assert.equal(clusterOne.z, anchors[0].z);
  // Layout v3 retains every pier's distinct server latitude and finds land
  // even when a server-transformed point starts slightly offshore.
  const { H } = terrain({});
  for (const pier of [locs[2], { type: "pier", x: 100, y: 100 }, { type: "pier", x: 70, y: 37.5 }]) {
    const p = layoutPosition(pier);
    close(p.z, locationToTerrain(pier).z);
    assert.ok(p.x <= MAP_BOUNDS.maxX && H(p.x, p.z) >= 0.2);
    const shore = eastShoreX(p.x, p.z);
    assert.ok(p.x < shore && H(shore, p.z) >= 0.2 && H(shore + 0.25, p.z) < 0.2);
  }
  const self = { location_id: shop.id };
  const pose = heroPose(self, [shop], null, 0, layoutPosition);
  assert.deepEqual([pose.x, pose.z], [first.x, first.z]);
});

test("entity registry reconciles add/update/remove, rebuilds on appearance version, despawns", () => {
  const locations = [
    { id: 1, type: "settlement", name: "Посёлок", x: 45, y: 50, parent_id: null,
      occupants: [{ id: "101", name: "Иван", kind: "npc" }, { id: "201", name: "Пётр", kind: "player" }] },
    { id: 2, type: "shop", name: "Магазин", x: 50, y: 45, parent_id: 1,
      occupants: [{ id: "1", name: "P", kind: "player" }] },
  ];
  const objects = {
    2: [{ id: 5, location_id: 2, object_type: "food_bread", name: "хлеб",
      visual_instance_id: "v-5", appearance_version: 1 }],
    1: [{ id: 6, location_id: 1, object_type: "shed", name: "сарай",
      visual_instance_id: null, appearance_version: 2 }],
  };
  const hero = { id: "1", name: "P", x: -17.5, z: 0, locationId: 1, moving: false };
  const registry = createEntityRegistry();
  const first = registry.reconcile({ locations, objectsByLocation: objects, hero });
  const keys = registry.keys().sort();
  assert.deepEqual(keys, [
    "character:1", "character:101", "character:201",
    "location:1", "location:2", "object:6", "object:v-5",
  ]);
  // Hero overrides the occupant carrying the same id; kinds stay distinct.
  const chars = first.entities.filter((e) => e.kind === "character");
  assert.deepEqual(chars.map((c) => [c.data.id, c.data.role]).sort(),
    [["1", "hero"], ["101", "npc"], ["201", "player"]]);
  assert.ok(entityKeyForObject({ id: 99, visual_instance_id: null }) === "object:99");
  // Local occupant placement is deterministic frontage (dz 0.9..1.6 from the
  // anchor), with a clearance pass against the hero and every other entity.
  const npc = registry.get("character:101").data;
  const player = registry.get("character:201").data;
  const loc1 = registry.get("location:1").data;
  const off0 = arrangementOffset(0);
  assert.ok(off0[0] > 0 && off0[1] > 0);
  assert.ok(off0[1] >= FRONTAGE.occupantMinZ && off0[1] <= FRONTAGE.occupantMaxZ);
  const off1 = arrangementOffset(1);
  close(npc.x, loc1.x + off0[0]);
  close(npc.z, loc1.z + off0[1]);
  close(player.x, loc1.x + off1[0]);
  close(player.z, loc1.z + off1[1]);
  for (let index = 0; index < 6; index += 1) {
    const [x, z] = arrangementOffset(index);
    assert.deepEqual(arrangementOffset(index), [x, z]);
    assert.ok(z >= FRONTAGE.occupantMinZ && z <= FRONTAGE.occupantMaxZ, `dz ${z}`);
    assert.notEqual(x, 0);
  }
  // Objects: the generic row keeps +1.85; shop goods sit beside the pin
  // between the front wall (-0.55) and pin (0); pier crates run along the deck.
  assert.equal(objectOffset("workshop", 0)[1], FRONTAGE.objectZ);
  const [shopDx, shopDz] = objectOffset("shop", 0, 1);
  assert.ok(shopDx > 0 && shopDz < 0 && shopDz > -0.55);
  const [pierDx, pierDz] = objectOffset("pier", 0, 1);
  assert.ok(pierDx > 0 && Math.abs(pierDz) < 0.6);
  for (const entity of first.entities.filter((e) => e.kind !== "location")) {
    if (entity.data.role === "hero") continue;
    const ax = entity.data.anchorX, az = entity.data.anchorZ;
    assert.ok(Number.isFinite(ax) && Number.isFinite(az));
    assert.ok(Math.hypot(entity.data.x - ax, entity.data.z - az) <= 2.5 + 1e-9);
    if (entity.kind === "character") {
      const dz = entity.data.z - az;
      assert.ok(dz >= FRONTAGE.occupantMinZ - 1e-9 && dz <= FRONTAGE.occupantMaxZ + 1e-9,
        `occupant dz ${dz}`);
    }
  }
  const breadEntity = registry.get("object:v-5").data;
  const shopAnchor = registry.get("location:2").data;
  assert.ok(breadEntity.z - shopAnchor.z > -0.55 && breadEntity.z - shopAnchor.z < 0);
  assert.ok(Math.hypot(breadEntity.x - shopAnchor.x, breadEntity.z - shopAnchor.z) <= 2.5);
  const shedEntity = registry.get("object:6").data;
  const shedAnchor = registry.get("location:1").data;
  close(shedEntity.z - shedAnchor.z, FRONTAGE.objectZ);
  const placed = first.entities.filter((e) => e.kind !== "location").map((e) => e.data);
  for (let i = 0; i < placed.length; i += 1) {
    for (let j = i + 1; j < placed.length; j += 1) {
      assert.ok(Math.hypot(placed[i].x - placed[j].x, placed[i].z - placed[j].z)
        >= FRONTAGE.minClearance - 1e-9, `clearance ${i}:${j}`);
    }
  }
  for (const house of formDescriptors(locations).filter((f) => f.kind === "house")) {
    for (const item of placed) {
      assert.ok(Math.abs(item.x - house.x) > house.width / 2
        || Math.abs(item.z - house.z) > house.depth / 2);
    }
  }
  // Unchanged snapshot yields no ops.
  const again = registry.reconcile({ locations, objectsByLocation: objects, hero });
  assert.deepEqual(again.ops, []);
  // Name change is an update, appearance_version change is a rebuild (same key).
  const renamed = structuredClone(locations);
  renamed[1].name = "Лавка";
  const bumped = structuredClone(objects);
  bumped[2][0].appearance_version = 3;
  const second = registry.reconcile({ locations: renamed, objectsByLocation: bumped, hero });
  const byKey = new Map(second.ops.map((o) => [o.key, o]));
  assert.equal(byKey.get("location:2").op, "update");
  assert.equal(byKey.get("object:v-5").op, "rebuild");
  assert.equal(byKey.get("object:v-5").entity.key, "object:v-5");
  assert.equal(registry.get("object:v-5").data.appearanceVersion, 3);
  // Remove a location, its contents, the hero and one other occupant.
  const third = registry.reconcile({
    locations: [{ ...renamed[0], occupants: [renamed[0].occupants[0]] }],
    objectsByLocation: { 1: objects[1] }, hero: null,
  });
  const removed = third.ops.filter((o) => o.op === "remove").map((o) => o.key).sort();
  assert.deepEqual(removed, ["character:1", "character:201", "location:2", "object:v-5"]);
  assert.equal(registry.has("location:2"), false);
  assert.equal(registry.has("character:1"), false);
});

test("LOD bands use hysteresis and debounce, never flapping at thresholds", () => {
  assert.deepEqual(THRESHOLDS, { nearEnter: 36, nearExit: 42, midEnter: 78, midExit: 88 });
  assert.equal(stepBand("far", 200), "far");
  assert.equal(stepBand("far", 80), "far");
  assert.equal(stepBand("far", 77), "mid");
  assert.equal(stepBand("mid", 80), "mid");
  assert.equal(stepBand("mid", 89), "far");
  assert.equal(stepBand("far", 35), "near");
  assert.equal(stepBand("far", 36), "mid");
  assert.equal(stepBand("mid", 35), "near");
  assert.equal(stepBand("mid", 36), "mid");
  assert.equal(stepBand("near", 40), "near");
  assert.equal(stepBand("near", 43), "mid");
  assert.equal(stepBand("near", 89), "far");
  // Toggling around a boundary with the current band does not flap.
  assert.equal(stepBand("far", 77.9), "mid");
  assert.equal(stepBand("mid", 79), "mid");
  assert.equal(stepBand("mid", 80.1), "mid");
  assert.equal(stepBand("near", 41), "near");
  assert.equal(stepBand("near", 42), "near");
  assert.equal(stepBand("near", 41.5), "near");
  // Debounce holds the previous band until DEBOUNCE_MS elapses.
  const lod = createLod();
  assert.equal(lod.band, "far");
  assert.equal(lod.update(70, 1000), "far");
  assert.equal(lod.pending, "mid");
  assert.equal(lod.update(70, 1000 + DEBOUNCE_MS - 1), "far");
  assert.equal(lod.update(70, 1000 + DEBOUNCE_MS), "mid");
  // Releasing the gesture back outside cancels the pending transition.
  assert.equal(lod.update(30, 2000), "mid");
  assert.equal(lod.update(200, 2010), "mid");
  assert.equal(lod.update(200, 2200), "far");
  assert.equal(lod.band, "far");
  assert.deepEqual(bandVisibility("far"), {
    anchors: true, clusters: true, houses: false, props: false,
    characterDetail: false, objectDetail: false,
  });
  assert.equal(bandVisibility("mid").props, true);
  assert.equal(bandVisibility("mid").characterDetail, false);
  assert.equal(bandVisibility("near").characterDetail, true);
});

test("materials palette, procedural textures and seeded scatter are deterministic", () => {
  assert.equal(PALETTE.ink, 0x141b21);
  assert.equal(PALETTE.gold, 0xffc972);
  const rngA = seededRandom(479), rngB = seededRandom(479);
  for (let i = 0; i < 6; i++) assert.equal(rngA(), rngB());
  assert.notEqual(seededRandom(480)(), seededRandom(479)());
  const opts = {
    seed: 479, count: 30, minX: -40, maxX: 0, minZ: -20, maxZ: 20,
    types: ["tree", "rock"], avoid: [{ x: -17.5, z: 0, r: 5 }],
  };
  const a = scatterItems(opts);
  const b = scatterItems(opts);
  assert.equal(a.length, 30);
  assert.deepEqual(a, b);
  assert.notDeepEqual(a, scatterItems({ ...opts, seed: 480 }));
  for (const item of a) {
    assert.ok(item.x >= -40 && item.x <= 0);
    assert.ok(item.z >= -20 && item.z <= 20);
    assert.ok(Math.hypot(item.x + 17.5, item.z - 0) >= 5);
    assert.ok(["tree", "rock"].includes(item.kind));
  }
  assert.equal(paintTexture(null, "plaster"), null);
  const locs = [
    { id: 1, type: "settlement", name: "S", x: 45, y: 50, parent_id: null },
    { id: 2, type: "shop", name: "Sh", x: 50, y: 45, parent_id: 1 },
    { id: 3, type: "workshop", name: "W", x: 42, y: 58, parent_id: 1 },
    { id: 7, type: "pier", name: "P", x: 46, y: 91, parent_id: null },
  ];
  const forms = formDescriptors(locs);
  assert.deepEqual(forms, formDescriptors(locs));
  assert.equal(forms.filter((f) => f.kind === "house").length, 2);
  assert.equal(forms.filter((f) => f.kind === "pier").length, 1);
  assert.ok(forms.every((f) => Number.isFinite(f.x) && Number.isFinite(f.z)));
  forms.filter(f => f.kind === "house").forEach((house, index) => {
    const loc = locs[index + 1];
    const { x, z } = layoutPosition(loc);
    assert.equal(house.locationId, loc.id);
    // Shortened setback 1.2 (lateral shift up to 1.8 keeps the same frontage).
    assert.ok(Math.abs(house.x - x) <= 1.86);
    assert.ok(house.z <= z - HOUSE_SETBACK + 1e-9);
    // Front wall sits behind its POI anchor.
    assert.ok(house.z + house.depth / 2 <= z - 0.2 + 1e-9);
    for (const anchor of locs.map(l => layoutPosition(l))) {
      assert.ok(Math.abs(house.x - anchor.x) > house.width / 2
        || Math.abs(house.z - anchor.z) > house.depth / 2);
    }
  });
  assert.ok(Math.abs(HOUSE_SETBACK - 1.2) < 1e-9);
  assert.notEqual(PALETTE.piling, PALETTE.woodDark);
  const pier = forms.find(f => f.kind === "pier");
  assert.ok(pier.x < pier.shore && pier.x + pier.length > pier.shore);
  const shop = forms.find(f => f.locationId === 2);
  const neighbouringAnchor = { id: 9, type: "yard", x: (shop.x + 40) * 2, y: (shop.z + 24) / 0.48 };
  const neighbourPos = layoutPosition(neighbouringAnchor);
  const retracted = formDescriptors([...locs, neighbouringAnchor]).find(f => f.locationId === 2);
  assert.ok(Math.abs(retracted.x - neighbourPos.x) > retracted.width / 2
    || Math.abs(retracted.z - neighbourPos.z) > retracted.depth / 2);
  assert.ok(retracted.z <= layoutPosition(locs[1]).z - HOUSE_SETBACK + 1e-9);
  const registry = createEntityRegistry();
  registry.reconcile({ locations: locs, objectsByLocation: {
    7: [{ id: 70, object_type: "wood_crate" }],
  } });
  const { x, z } = registry.get("object:70").data;
  assert.ok(pier.x < x && x < pier.x + pier.length && Math.abs(z - pier.z) < pier.width / 2);
});

test("event markers dedupe by event id and reuse critical-event semantics", () => {
  const locs = [
    { id: 1, type: "settlement", x: 45, y: 50 },
    { id: 2, type: "shop", x: 50, y: 45 },
  ];
  const events = [
    { id: 10, event_type: "PURCHASE", location_id: 1, text: "Куплено" },
    { id: 10, event_type: "PURCHASE", location_id: 1, text: "Куплено" },
    { id: 11, event_type: "OBJECT_BURNING", location_id: 2, text: "Горит" },
    { id: 12, event_type: "SALARY_PAID", location_id: null, text: "Зарплата" },
    { id: 13, event_type: "SOMETHING", location_id: 2, payload: { critical: true } },
  ];
  const markers = eventMarkers(events, locs);
  assert.equal(markers.length, 2);
  const one = markers.find((m) => m.locationId === 1);
  assert.equal(one.count, 1);
  assert.equal(one.critical, false);
  assert.equal(one.title, "Куплено");
  const two = markers.find((m) => m.locationId === 2);
  assert.equal(two.count, 2);
  assert.equal(two.critical, true);
  assert.equal(isCriticalEvent({ event_type: "OBJECT_BURNED" }), true);
  assert.equal(isCriticalEvent({ event_type: "PURCHASE" }), false);
  assert.deepEqual(eventMarkers(events, locs), markers);
});
