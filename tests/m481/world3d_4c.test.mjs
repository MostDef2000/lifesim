import assert from "node:assert/strict";
import { test } from "node:test";
import { CAMERA_INITIAL, CAMERA_LIMITS, createCamera } from "../../backend/app/web/world3d/camera.js";
import {
  chooseCardPlacement, compareEntityKeys, entityOrderKey, intersects, overlapArea,
  sortOverlayNodes,
} from "../../backend/app/web/world3d/overlay.js";
import { INPUT_PRIORITY, createInputController } from "../../backend/app/web/world3d/input.js";

const close = (a, b, eps = 1e-9) => assert.ok(Math.abs(a - b) < eps, `${a} != ${b}`);

test("camera state machine: pan, rotate, zoom-to-cursor, north and limits", () => {
  const cam = createCamera({ initial: CAMERA_INITIAL, aspect: 1 });
  assert.deepEqual(cam.snapshot().target, { x: -26, y: 0, z: 0 });
  close(cam.snapshot().yaw, 0.45);
  close(cam.snapshot().pitch, 0.94);
  close(cam.snapshot().distance, 115);

  // Pan moves the target so the dragged ground point follows the cursor.
  assert.equal(cam.panGround({ x: 10, z: 2 }, { x: 12, z: 5 }), true);
  assert.deepEqual(cam.snapshot().target, { x: -28, y: 0, z: -3 });
  // Bounds clamp the target.
  cam.panGround({ x: 0, z: 0 }, { x: 1000, z: 1000 });
  assert.equal(cam.snapshot().target.x, CAMERA_LIMITS.minX);
  assert.equal(cam.snapshot().target.z, CAMERA_LIMITS.minZ);

  // Rotate changes yaw/pitch and clamps the tilt; target/distance stay.
  const beforeRotate = cam.snapshot();
  cam.rotate(25, -400);
  close(cam.snapshot().yaw, beforeRotate.yaw - 25 * 0.008);
  close(cam.snapshot().pitch, CAMERA_LIMITS.minPitch);
  close(cam.snapshot().distance, beforeRotate.distance);
  assert.deepEqual(cam.snapshot().target, beforeRotate.target);
  cam.rotate(0, 5000);
  close(cam.snapshot().pitch, CAMERA_LIMITS.maxPitch);

  // North resets yaw only, keeping target and distance.
  const beforeNorth = cam.snapshot();
  cam.north();
  assert.equal(cam.snapshot().yaw, 0);
  assert.deepEqual(cam.snapshot().target, beforeNorth.target);
  close(cam.snapshot().distance, beforeNorth.distance);

  // Zoom-to-cursor = zoom factor + panGround(from, to) with the same ground
  // point under the cursor; the camera implementation is pure.
  const beforeZoom = cam.snapshot();
  const ground = { x: 3, z: 4 };
  const changed = cam.zoom(0.85);
  assert.equal(changed, true);
  close(cam.snapshot().distance, beforeZoom.distance * 0.85);
  cam.panGround(ground, { x: 0, z: 0 });
  assert.deepEqual(cam.snapshot().target, {
    x: beforeZoom.target.x + 3, y: 0, z: beforeZoom.target.z + 4,
  });

  // Near/far limits report a no-op (lens stub relies on this).
  cam.setDistance(CAMERA_LIMITS.minDistance);
  assert.equal(cam.atDistanceLimit(), true);
  assert.equal(cam.zoom(0.5), false);
  cam.setDistance(CAMERA_LIMITS.maxDistance);
  assert.equal(cam.zoom(2), false);

  // Narrow aspect adds distance compensation without changing saved distance.
  const narrow = createCamera({ initial: CAMERA_INITIAL, aspect: 0.5 });
  close(narrow.aspectCompensation(), 0.98 / 0.5);
  close(narrow.effectiveDistance(), 115 * (0.98 / 0.5), 1e-6);
  const pos = narrow.position();
  assert.ok(Number.isFinite(pos.x) && Number.isFinite(pos.y) && Number.isFinite(pos.z));
});

test("camera origin is one-shot and focusOn preserves closer distance", () => {
  const cam = createCamera({ initial: CAMERA_INITIAL, aspect: 1 });
  const worldTarget = cam.snapshot().target;
  const worldYaw = cam.snapshot().yaw;
  cam.saveOrigin();
  assert.equal(cam.retarget(10, -4), true);
  assert.deepEqual(cam.snapshot().target, { x: 10, y: 0, z: -4 });
  // Retarget never touches yaw, pitch or distance; the place dolly cap is
  // applied separately by the runtime (focusOn max 40).
  close(cam.snapshot().yaw, worldYaw);
  close(cam.snapshot().distance, 115);
  assert.equal(cam.focusOn(10, -4, 40), true);
  assert.equal(cam.snapshot().distance, 40);
  assert.equal(cam.restoreOrigin(), true);
  assert.deepEqual(cam.snapshot().target, worldTarget);
  // The validated return also restores the origin distance (world camera).
  close(cam.snapshot().distance, 115);
  // One-shot: a second restore is a no-op.
  assert.equal(cam.hasOrigin(), false);
  assert.equal(cam.restoreOrigin(), false);
  // Drop discards the saved origin (unvalidated return).
  cam.retarget(20, 5);
  cam.saveOrigin();
  cam.dropOrigin();
  assert.equal(cam.hasOrigin(), false);
  assert.deepEqual(cam.snapshot().target, { x: 20, y: 0, z: 5 });

  // focusOn caps distance at 72 (the existing 4A/4B pin) but keeps closer zoom.
  cam.setDistance(115);
  cam.focusOn(4, 6);
  assert.deepEqual(cam.snapshot().target, { x: 4, y: 0, z: 6 });
  assert.equal(cam.snapshot().distance, 72);
  cam.setDistance(40);
  cam.focusOn(8, 9);
  assert.equal(cam.snapshot().distance, 40);
});

test("overlay entity ordering is deterministic by kind rank and numeric id", () => {
  assert.deepEqual(entityOrderKey("location:2"),
    { rank: 0, rest: "2", text: "location:2" });
  assert.ok(compareEntityKeys("location:2", "location:10") < 0);
  assert.ok(compareEntityKeys("location:99", "character:1") < 0);
  assert.ok(compareEntityKeys("character:1", "object:a") < 0);
  assert.ok(compareEntityKeys("object:bread", "object:crate") < 0);
  const nodes = [
    { dataset: { entity: "object:z" } },
    { dataset: { anchor: "character:2" } },
    { dataset: { anchor: "location:10" } },
    { dataset: { anchor: "location:2" } },
    { dataset: { pin: "location:2" } },
    { dataset: { locationId: "2" } },
  ];
  const ordered = sortOverlayNodes(nodes).map((n) =>
    n.dataset.anchor || n.dataset.entity || n.dataset.pin || `event:${n.dataset.locationId}`);
  assert.deepEqual(ordered, [
    "location:2", "location:2", "location:10", "character:2",
    "object:z", "event:2",
  ]);
});

test("card placement picks an unobstructed side and docks on mobile", () => {
  const viewport = { width: 1440, height: 900 };
  const heroRect = { left: 100, right: 180, top: 300, bottom: 380 };
  const hudRects = [
    { left: 1200, right: 1428, top: 72, bottom: 300 },  // diagnostics
    { left: 600, right: 840, top: 12, bottom: 60 },     // top pill
    { left: 480, right: 960, top: 800, bottom: 880 },   // nav pill
  ];
  const anchorRect = { left: 520, right: 544, top: 420, bottom: 444 };
  const cardSize = { width: 320, height: 110 };
  const desktop = chooseCardPlacement({
    viewport, heroRect, hudRects, anchorRect, cardSize, anchorKind: "location",
  });
  assert.equal(desktop.docked, false);
  assert.equal(desktop.overlaps, 0);
  const obstacles = [heroRect, ...hudRects];
  assert.ok(obstacles.every((o) => !intersects(desktop.box, o)), desktop);
  assert.ok(desktop.box.left >= 0 && desktop.box.right <= viewport.width);
  assert.ok(desktop.box.top >= 0 && desktop.box.bottom <= viewport.height);
  assert.equal(["right", "left", "top", "bottom"].includes(desktop.side), true);

  // A character anchored beside the hero is pushed away from the hero area.
  const heroSide = chooseCardPlacement({
    viewport, heroRect, hudRects,
    anchorRect: { left: 190, right: 214, top: 340, bottom: 364 },
    cardSize, anchorKind: "character",
  });
  assert.equal(heroSide.overlaps, 0);
  assert.ok(!intersects(heroSide.box, heroRect), heroSide);
  assert.ok(heroSide.box.left > 214, "card should sit on the side away from the hero");

  // Mobile: docked sheet spans the width and avoids HUD + hero rects.
  const mobileViewport = { width: 390, height: 844 };
  const mobileHud = [
    { left: 8, right: 382, top: 12, bottom: 60 },      // top pill
    { left: 8, right: 382, top: 12, bottom: 148 },     // compact world panel area
    { left: 8, right: 296, top: 345, bottom: 405 },    // hero HUD
    { left: 334, right: 378, top: 345, bottom: 389 },  // compass
    { left: 334, right: 378, top: 397, bottom: 441 },  // help
    { left: 8, right: 382, top: 548, bottom: 728 },    // diagnostics
    { left: 8, right: 382, top: 736, bottom: 836 },    // nav pill
  ];
  const mobile = chooseCardPlacement({
    viewport: mobileViewport,
    heroRect: { left: 120, right: 220, top: 420, bottom: 500 },
    hudRects: mobileHud,
    anchor: { x: 195, y: 430 },
    cardSize: { width: 374, height: 120 },
    mobile: true,
  });
  assert.equal(mobile.docked, true);
  assert.equal(mobile.width, mobileViewport.width - 24);
  assert.equal(mobile.overlaps, 0);
  assert.ok(mobileHud.every((o) => !intersects(mobile.box, o)), mobile);
  assert.ok(overlapArea(mobile.box, { left: 120, right: 220, top: 420, bottom: 500 }) === 0);
});

test("input priority is modal > card > scene and the wheel lens hook is a stub", () => {
  assert.deepEqual([...INPUT_PRIORITY], ["modal", "card", "scene"]);
  const noop = () => {};
  const fakeHost = (doc) => ({
    ownerDocument: doc,
    addEventListener: noop,
    querySelectorAll: () => [],
    closest: () => null,
  });
  const fakeDoc = {
    defaultView: { addEventListener: noop },
    getElementById: () => null,
  };
  const make = (overlay) => createInputController({
    host: fakeHost(fakeDoc),
    getCanvas: () => null,
    overlay,
    isCardOpen: () => Boolean(overlay.getCard?.()),
    handlers: {},
  });
  const scene = make({ isHelpOpen: () => false, getCard: () => null });
  assert.equal(scene.getInteractionFrame().priority, "scene");
  assert.deepEqual(scene.getInteractionFrame().wheel, { lensOpen: false, lensHook: "bridge" });
  const card = make({ isHelpOpen: () => false, getCard: () => ({}) });
  assert.equal(card.getInteractionFrame().priority, "card");
  const modal = make({
    isHelpOpen: () => true, getCard: () => ({}), closeHelp: noop,
  });
  const frame = modal.getInteractionFrame();
  assert.equal(frame.priority, "modal");
  assert.equal(frame.modal, true);
  assert.equal(frame.scene, false);
  scene.dispose();
  card.dispose();
  modal.dispose();
});
