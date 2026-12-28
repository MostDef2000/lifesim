import assert from "node:assert/strict";
import { test } from "node:test";
import { terrain, mapHasCoords, locationToTerrain, heroPose, anchorClusters } from "../../backend/app/web/world3d/terrain.js";
import { frameStats, FrameWindow, Measurement, MEASURE_MS, SCHEMA, backendLabelFor } from "../../backend/app/web/world3d/diagnostics.js";

test("Harbor heightfield and percentage transform", () => {
  const { rad, H, floor, trail } = terrain({});
  const close = (actual, expected) => assert.ok(Math.abs(actual - expected) < 1e-10);
  close(rad(-33, 0), 0.00888488048111477);
  close(H(-60, 5), 3.249872433136213);
  close(H(20, -6), -1.4564145136831421);
  assert.equal(floor(20, -6), 0.94);
  assert.equal(trail(-5, 4), 0);
  close(trail(25, 32), 21.37755832643195);
  assert.deepEqual(locationToTerrain({ x: 0, y: 0 }), { x: -40, z: -24 });
  assert.deepEqual(locationToTerrain({ x: 50, y: "50" }), { x: -15, z: 0 });
  assert.deepEqual(locationToTerrain({ x: 110, y: -7 }), { x: 10, z: -24 });
  assert.equal(locationToTerrain({ x: 0 }), null);
  assert.equal(mapHasCoords({ x: "bad", y: 5 }), false);
});

test("hero uses authoritative MOVE progress and clusters use coordinate-bearing children", () => {
  const self = { location_id: 1 };
  const locs = [
    { id: 1, x: 0, y: 0, type: "town" },
    { id: 2, parent_id: 1, x: 100, y: 100, type: "pier" },
    { id: 3, parent_id: 1, x: null, y: 10 },
  ];
  const move = { active: [{ task_type: "MOVE", started_at: 20, ends_at: 40, parameters: { path: [1, "2"] } }] };
  assert.deepEqual(heroPose(self, locs, move, 30),
    { x: -15, z: 0, locId: 1, moving: true, targetId: 2, progress: 0.5 });
  assert.equal(heroPose(self, locs, move, 4).x, -40);
  assert.equal(heroPose(self, locs, move, 80).moving, false);
  assert.equal(heroPose(self, locs, null, 30).locId, 1);
  assert.equal(heroPose({ location_id: 3 }, locs, move, 30), null);
  assert.deepEqual(anchorClusters(locs),
    [{ id: 1, name: "", x: -40, z: -24, size: 2.5999999999999996, members: [1, 2], types: ["town", "pier"] }]);
});

test("FPS is computed from valid drawn intervals and live window evicts old samples", () => {
  assert.deepEqual(frameStats([10, 20, 30, null, NaN, 0]),
    { fps: 50, meanMs: 20, p95Ms: 30, samples: 3 });
  const window = new FrameWindow({ windowMs: 100, recentMs: 20 });
  window.push(0, 100);
  window.push(100, 25);
  window.push(125, 10);
  assert.equal(window.overallStats().meanMs, 17.5);
  assert.equal(window.recentStats(125).fps, 100);
  assert.equal(window.trace(125)[100], 10);
  assert.equal(backendLabelFor(true), "WEBGPU");
  assert.match(backendLabelFor(false), /^WEBGL 2 fallback/);
});

test("aborted measurements never replace the completed, exportable record", () => {
  const measure = new Measurement();
  measure.start(10);
  assert.equal(measure.start(11), false);
  measure.addFrame(20, 10);
  assert.equal(measure.remainingMs(20), MEASURE_MS - 10);
  const { completed } = measure.addFrame(10 + MEASURE_MS, 20, { backend: "WEBGPU", privateField: 42 });
  assert.equal(completed.schema, SCHEMA);
  assert.equal(completed.samples, 2);
  assert.equal(completed.p95Ms, 20);
  assert.equal("privateField" in completed, false);
  for (const reason of ["resize", "hidden", "backend-loss"]) {
    measure.start(10);
    measure.addFrame(50, 40);
    assert.equal(measure.abort(reason), true);
    assert.equal(measure.aborted, reason);
    assert.equal(measure.completed, completed);
    assert.equal(measure.addFrame(10 + MEASURE_MS, 20), null);
  }
});
