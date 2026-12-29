import assert from "node:assert/strict";
import test from "node:test";
import {
  buildFrame, emitEntityAction, emitEntitySelected, ensureHooks, entityHookPayload,
  makeHit, ndcFromClient, normalizeRequestPoint,
} from "../../backend/app/web/world3d/bridge.js";
import { chooseCardPlacement, intersects } from "../../backend/app/web/world3d/overlay.js";
import { createRouteState, routeStep } from "../../backend/app/web/world3d/route-controller.js";

test("interaction frame uses client points and returns detached, ordered data", () => {
  const rect = { left: 10, top: 20, width: 300, height: 200 };
  assert.deepEqual(normalizeRequestPoint(undefined, rect), { x: 160, y: 120 });
  assert.deepEqual(ndcFromClient(normalizeRequestPoint({ x: 310, y: 20 }, rect), rect),
    { x: 1, y: 1 });
  const camera = {
    position: { x: 10, y: 5, z: 2 }, target: { x: 0, y: 0, z: 0 },
    yaw: 1, pitch: 0.8, distance: 12, projectionMatrix: Array(16).fill(1),
  };
  const hit = makeHit({ entityId: "location:7", point: [4, 6, 0], origin: [1, 2, 0] });
  const frame = buildFrame({ camera, viewport: rect, visibleEntityIds: ["location:7", "character:1",
    "location:7"], hit, frameRevision: 7 });
  assert.deepEqual(frame, {
    version: 1, camera, viewport: { width: 300, height: 200 },
    visibleEntityIds: ["character:1", "location:7"],
    hit: { entityId: "location:7", point: [4, 6, 0], depth: 5 },
    frameRevision: 7,
  });
  camera.projectionMatrix[0] = 9;
  assert.equal(frame.camera.projectionMatrix[0], 1);
});

test("optional hooks preserve injected handlers and forward the same entity payload", () => {
  const calls = [];
  const hooks = {
    onEntitySelected: (...args) => calls.push(args),
    onEntityAction: (...args) => calls.push(args),
  };
  const win = { world3dHooks: hooks };
  const entity = entityHookPayload({ key: "location:7", kind: "location", id: 7, name: "Причал" });
  assert.deepEqual(entity, {
    key: "location:7", kind: "location", id: 7, name: "Причал", locationId: 7, here: false,
  });
  assert.equal(ensureHooks(win), hooks);
  assert.equal(emitEntitySelected(win, entity), true);
  assert.equal(emitEntityAction(win, entity, "inspect"), true);
  assert.equal(emitEntityAction({}, entity, "inspect"), false);
  assert.deepEqual(calls, [[entity], [entity, "inspect"]]);
});

test("card placement avoids labels and selected footprint, docking when no side is free", () => {
  const label = { left: 680, right: 820, top: 320, bottom: 356 };
  const footprint = { left: 640, right: 760, top: 380, bottom: 470 };
  const placed = chooseCardPlacement({
    viewport: { width: 1440, height: 900 },
    anchorRect: { left: 690, right: 714, top: 395, bottom: 419 },
    anchorKind: "location",
    cardSize: { width: 300, height: 120 },
    hudRects: [],
    labelRects: [label],
    entityRects: [footprint],
  });
  assert.equal(placed.overlaps, 0, placed);
  assert.equal(intersects(placed.box, label), false, placed);
  assert.equal(intersects(placed.box, footprint), false, placed);
  // Every side covered: the docked fallback replaces an overlapping side.
  const docked = chooseCardPlacement({
    viewport: { width: 1440, height: 900 },
    anchorRect: { left: 690, right: 714, top: 395, bottom: 419 },
    cardSize: { width: 300, height: 120 },
    labelRects: [{ left: 0, right: 1440, top: 0, bottom: 900 }],
  });
  assert.equal(docked.docked, true, docked);
  assert.ok(docked.width <= 420, docked);
  assert.equal(docked.left + docked.width, 1440 - 12, "compact desktop dock is right-anchored");
  // The side search starts outside the union of anchor + selected footprint.
  const scaled = chooseCardPlacement({
    viewport: { width: 1440, height: 900 },
    anchorRect: { left: 690, right: 714, top: 395, bottom: 419 },
    anchorKind: "location",
    cardSize: { width: 300, height: 120 },
    entityRects: [{ left: 620, right: 760, top: 380, bottom: 470 }],
    labelRects: [{ left: 900, right: 1000, top: 360, bottom: 400 }],
  });
  assert.equal(scaled.overlaps, 0, scaled);
  assert.equal(intersects(scaled.box, { left: 620, right: 760, top: 380, bottom: 470 }), false);
  assert.ok(scaled.left >= 760 || scaled.right <= 620 || scaled.top >= 470 || scaled.bottom <= 380,
    "card must clear the union footprint edge");
});

test("failed quote keeps the hovered destination for the blocked pin", () => {
  let state = createRouteState();
  state = routeStep(state, "hover", { locationId: "7" });
  state = routeStep(state, "quoteFailed", { error: "Маршрут недоступен" });
  assert.equal(state.state, "unavailable");
  assert.equal(state.quote, null);
  assert.equal(state.destinationId, "7");
  assert.equal(state.stale, false);
});
