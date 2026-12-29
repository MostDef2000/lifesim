import assert from "node:assert/strict";
import { test } from "node:test";
import {
  ROUTE_FIXED_HINT, ROUTE_STALE_NOTICE, ROUTE_STATES, ROUTE_TRANSITIONS,
  createRouteController, createRouteState, quoteEtaLabel, quotePriceLabel,
  routeErrorText, routeStep,
} from "../../backend/app/web/world3d/route-controller.js";
import { heroPose, locationToTerrain } from "../../backend/app/web/world3d/terrain.js";
import { layoutPosition } from "../../backend/app/web/world3d/layout.js";

const quote = (destination = 3, overrides = {}) => ({
  destination_id: destination,
  origin_id: 1,
  path: [1, destination],
  price: 0,
  price_unit: "free",
  eta_game_minutes: 20,
  obstacles: [],
  alternatives: [],
  quote_context: {
    origin_location_id: 1,
    destination_id: destination,
    price: 0,
    path_hash: `hash-${destination}`,
  },
  ...overrides,
});

const waiting = () => new Promise((resolve) => setTimeout(resolve, 0));

test("route state machine transitions are pure and complete", () => {
  assert.ok(ROUTE_STATES.includes("quoted") && ROUTE_STATES.includes("rerouting"));
  assert.deepEqual(ROUTE_TRANSITIONS.idle, ["hovering"]);
  assert.ok(ROUTE_TRANSITIONS.moving.includes("stopping"));
  assert.ok(ROUTE_TRANSITIONS.fixed.includes("submitting"));

  let state = createRouteState();
  assert.equal(state.state, "idle");
  state = routeStep(state, "quoteOk", { quote: quote() });
  assert.equal(state.state, "idle", "a quote without hover is ignored");

  state = routeStep(state, "hover", { locationId: "3" });
  assert.equal(state.state, "hovering");
  state = routeStep(state, "quoteOk", { quote: quote() });
  assert.equal(state.state, "quoted");
  assert.equal(state.destinationId, "3");
  state = routeStep(state, "fix");
  assert.equal(state.state, "fixed");
  assert.deepEqual(state.fixedContext, quote().quote_context);

  // fix → stale (409) → quoted (fresh quote, fix cleared, honest notice).
  const fresh = quote(3, { eta_game_minutes: 25 });
  const stale = routeStep(state, "stale", { quote: fresh });
  assert.equal(stale.state, "quoted");
  assert.equal(stale.fixed, false);
  assert.equal(stale.fixedContext, null);
  assert.equal(stale.stale, true);
  assert.equal(stale.notice, ROUTE_STALE_NOTICE);
  assert.equal(stale.quote.eta_game_minutes, 25);

  // quoted → unavailable on a failed quote.
  const failed = routeStep(stale, "quoteFailed", { error: "Маршрут недоступен" });
  assert.equal(failed.state, "unavailable");
  assert.equal(failed.quote, null);

  // fixed → submitting → moving → stopping → stopped.
  let moving = routeStep(routeStep(routeStep(createRouteState(), "hover", { locationId: 3 }),
    "quoteOk", { quote: quote() }), "fix");
  moving = routeStep(moving, "confirm");
  assert.equal(moving.state, "submitting");
  moving = routeStep(moving, "confirmOk");
  assert.equal(moving.state, "moving");
  assert.equal(moving.inMotion, true);
  const stopping = routeStep(moving, "stopStart");
  assert.equal(stopping.state, "stopping");
  const stopped = routeStep(stopping, "stopOk");
  assert.equal(stopped.state, "stopped");
  assert.equal(stopped.quote, null);

  // Moving preview reroute: moving → hovering → quoted → fixed → rerouting.
  let reroute = routeStep(moving, "hover", { locationId: 2 });
  assert.equal(reroute.state, "hovering");
  assert.equal(reroute.inMotion, true);
  reroute = routeStep(reroute, "quoteOk", { quote: quote(2, { eta_game_minutes: 10 }) });
  reroute = routeStep(reroute, "fix");
  reroute = routeStep(reroute, "confirm");
  assert.equal(reroute.state, "rerouting");
  reroute = routeStep(reroute, "confirmOk");
  assert.equal(reroute.state, "moving");

  // Arrival clears the route.
  const arrived = routeStep(moving, "arrival");
  assert.equal(arrived.state, "arrived");
  assert.equal(arrived.quote, null);
});

test("quote labels come from server fields only", () => {
  assert.equal(quotePriceLabel(quote()), "бесплатно");
  assert.equal(quotePriceLabel({ price: 12, price_unit: "coins" }), "12 coins");
  assert.equal(quotePriceLabel({ price: 0, price_unit: "free" }), "бесплатно");
  assert.equal(quoteEtaLabel({ eta_game_minutes: 20 }), "20 мин");
  assert.equal(quoteEtaLabel(null), "");
  assert.equal(routeErrorText({ status: 422, detail: "ROUTE_UNREACHABLE" }), "Маршрут недоступен");
  assert.equal(routeErrorText({ status: 409, detail: "NOT_INTERRUPTIBLE" }),
    "Нельзя прервать текущее занятие");
});

test("controller: hover debounce, sequence guard, fix + confirm + moving", async () => {
  const calls = { quote: [], confirm: [], reroute: [], stop: [] };
  let counter = 0;
  const changes = [];
  const controller = createRouteController({
    debounceMs: 5,
    requestQuote: (id) => { calls.quote.push(id); return Promise.resolve(quote(Number(id))); },
    confirmMove: (spec) => { calls.confirm.push(spec); counter += 1; return Promise.resolve({ task_id: counter }); },
    requestReroute: (spec) => { calls.reroute.push(spec); return Promise.resolve({ task_id: 9 }); },
    requestStop: () => { calls.stop.push(true); return Promise.resolve({ status: "cancelled" }); },
    onChange: (snap) => changes.push(snap.state),
  });

  // Hover: only ONE quote after debounce; repeated hover in the window stays single.
  controller.hoverLocation("3");
  controller.hoverLocation("3");
  await new Promise((r) => setTimeout(r, 20));
  assert.deepEqual(calls.quote, ["3"]);
  assert.equal(controller.snapshot().state, "quoted");
  assert.equal(controller.snapshot().destinationId, "3");
  assert.deepEqual(calls.confirm, [], "hover never confirms");
  assert.deepEqual(calls.reroute, []);

  // First activation fixes (no write); second confirms (one /actions call).
  assert.equal(controller.activateLocation("3"), true);
  assert.equal(controller.snapshot().state, "fixed");
  assert.equal(controller.snapshot().fixed, true);
  assert.deepEqual(calls.confirm, []);
  assert.equal(controller.activateLocation("3"), true);
  assert.equal(controller.snapshot().state, "submitting");
  assert.equal(calls.confirm.length, 1);
  assert.deepEqual(calls.confirm[0], {
    locationId: "3", quoteContext: quote().quote_context,
  });
  await waiting();
  assert.equal(controller.snapshot().state, "moving");
  assert.equal(controller.snapshot().inMotion, true);

  // An empty snapshot that omits the task is not arrival (transactional
  // poll race); arrival settles at the destination or on a terminal task.
  controller.observeMotion({ activeMove: false, locationId: 1 });
  assert.equal(controller.snapshot().state, "moving");
  controller.observeMotion({ activeMove: true, locationId: 1 });
  controller.observeMotion({ activeMove: false, locationId: 1 });
  assert.equal(controller.snapshot().state, "moving", "omission must not arrive");
  controller.observeMotion({ activeMove: false, locationId: 3 });
  assert.equal(controller.snapshot().state, "arrived");
  assert.equal(controller.snapshot().quote, null);
  controller.dispose();
});

test("controller: superseded hover responses are discarded", async () => {
  let resolveFirst, resolveSecond;
  const quoteCalls = [];
  const controller = createRouteController({
    debounceMs: 1,
    requestQuote: (id) => {
      quoteCalls.push(id);
      return new Promise((resolve) => {
        if (id === "2") resolveFirst = resolve;
        else resolveSecond = resolve;
      });
    },
    confirmMove: () => Promise.resolve({}),
    onChange: () => {},
  });
  controller.hoverLocation("2");
  await new Promise((r) => setTimeout(r, 10));
  controller.hoverLocation("3");
  await new Promise((r) => setTimeout(r, 10));
  assert.deepEqual(quoteCalls, ["2", "3"]);
  // Out-of-order: the stale response for 2 lands after 3 was requested.
  resolveSecond(quote(3));
  await waiting();
  assert.equal(controller.snapshot().state, "quoted");
  assert.equal(controller.snapshot().destinationId, "3");
  resolveFirst(quote(2));
  await waiting();
  assert.equal(controller.snapshot().destinationId, "3", "stale quote response dropped");
  assert.equal(controller.snapshot().quote.eta_game_minutes, 20);
  controller.dispose();
});

test("controller: 409 ROUTE_STALE shows fresh quote, quoted (not fixed), no auto-retry", async () => {
  const calls = { confirm: [] };
  let attempt = 0;
  const controller = createRouteController({
    debounceMs: 1,
    requestQuote: () => Promise.resolve(quote(3)),
    confirmMove: (spec) => {
      calls.confirm.push(spec);
      attempt += 1;
      if (attempt === 1) {
        const fresh = quote(3, {
          eta_game_minutes: 25,
          quote_context: { ...quote().quote_context, price: 0, path_hash: "fresh-hash" },
        });
        return Promise.reject(Object.assign(new Error("ROUTE_STALE"), {
          status: 409, detail: "ROUTE_STALE", data: { detail: "ROUTE_STALE", quote: fresh },
        }));
      }
      return Promise.resolve({ task_id: 7 });
    },
    onChange: () => {},
  });
  controller.hoverLocation("3");
  await new Promise((r) => setTimeout(r, 10));
  controller.activateLocation("3");
  controller.activateLocation("3");
  await waiting();
  const stale = controller.snapshot();
  assert.equal(stale.state, "quoted");
  assert.equal(stale.fixed, false);
  assert.equal(stale.fixedContext, null);
  assert.equal(stale.stale, true);
  assert.equal(stale.notice, ROUTE_STALE_NOTICE);
  assert.equal(stale.quote.eta_game_minutes, 25);
  assert.equal(calls.confirm.length, 1, "never auto-resubmitted");
  await new Promise((r) => setTimeout(r, 20));
  assert.equal(calls.confirm.length, 1, "still exactly one confirm attempt");

  // Second fix + confirm succeeds with the fresh quote_context.
  assert.equal(controller.activateLocation("3"), true);
  assert.equal(controller.snapshot().state, "fixed");
  assert.equal(controller.activateLocation("3"), true);
  await waiting();
  assert.equal(controller.snapshot().state, "moving");
  assert.equal(calls.confirm.length, 2);
  assert.equal(calls.confirm[1].quoteContext.path_hash, "fresh-hash");
  controller.dispose();
});

test("controller: stop during moving and reroute with the active move", async () => {
  const calls = { confirm: [], reroute: [], stop: [] };
  const controller = createRouteController({
    debounceMs: 1,
    requestQuote: (id) => Promise.resolve(quote(Number(id), { path: [1, Number(id)] })),
    confirmMove: (spec) => { calls.confirm.push(spec); return Promise.resolve({ task_id: 1 }); },
    requestReroute: (spec) => { calls.reroute.push(spec); return Promise.resolve({ task_id: 2 }); },
    requestStop: () => { calls.stop.push(true); return Promise.resolve({ status: "cancelled" }); },
    onChange: () => {},
  });
  controller.hoverLocation("3");
  await new Promise((r) => setTimeout(r, 10));
  controller.activateLocation("3");
  controller.activateLocation("3");
  await waiting();
  assert.equal(controller.snapshot().state, "moving");

  // Reroute: hover a new destination while moving → fix → confirm → /travel/reroute.
  controller.hoverLocation("2");
  await new Promise((r) => setTimeout(r, 10));
  assert.equal(controller.snapshot().state, "quoted");
  assert.equal(controller.snapshot().inMotion, true);
  controller.activateLocation("2");
  assert.equal(controller.snapshot().state, "fixed");
  controller.activateLocation("2");
  assert.equal(controller.snapshot().state, "rerouting");
  await waiting();
  assert.equal(calls.reroute.length, 1);
  assert.equal(calls.confirm.length, 1, "reroute does not use /actions");
  assert.equal(calls.reroute[0].locationId, "2");
  assert.equal(calls.reroute[0].quoteContext.destination_id, 2);
  assert.equal(controller.snapshot().state, "moving");

  // Stop during moving → stopping → stopped, route cleared.
  assert.equal(controller.stop(), true);
  assert.equal(controller.snapshot().state, "stopping");
  await waiting();
  assert.equal(calls.stop.length, 1);
  assert.equal(controller.snapshot().state, "stopped");
  assert.equal(controller.snapshot().quote, null);
  assert.equal(controller.snapshot().inMotion, false);
  controller.dispose();
});

test("controller: stop is gated strictly on moving (double stop, rerouting, submitting)", async () => {
  let releaseConfirm, releaseReroute, releaseStop;
  const calls = { confirm: 0, reroute: 0, stop: 0 };
  const controller = createRouteController({
    debounceMs: 1,
    requestQuote: (id) => Promise.resolve(quote(Number(id))),
    confirmMove: () => { calls.confirm += 1; return new Promise((r) => { releaseConfirm = r; }); },
    requestReroute: () => { calls.reroute += 1; return new Promise((r) => { releaseReroute = r; }); },
    requestStop: () => { calls.stop += 1; return new Promise((r) => { releaseStop = r; }); },
    onChange: () => {},
  });
  controller.hoverLocation("3");
  await new Promise((r) => setTimeout(r, 10));
  controller.activateLocation("3");
  controller.activateLocation("3");
  assert.equal(controller.snapshot().state, "submitting");
  // Stop during submitting: rejected locally, zero POSTs.
  assert.equal(controller.stop(), false);
  assert.equal(calls.stop, 0);
  assert.equal(controller.snapshot().state, "submitting");
  releaseConfirm({ task_id: 1 });
  await waiting();
  assert.equal(controller.snapshot().state, "moving");

  // Reroute in flight: stop is rejected locally until the reroute settles.
  controller.hoverLocation("2");
  await new Promise((r) => setTimeout(r, 10));
  controller.activateLocation("2");
  controller.activateLocation("2");
  assert.equal(controller.snapshot().state, "rerouting");
  assert.equal(controller.stop(), false);
  assert.equal(calls.stop, 0);
  assert.equal(controller.snapshot().state, "rerouting");
  releaseReroute({ task_id: 2 });
  await waiting();
  assert.equal(controller.snapshot().state, "moving");

  // Double stop: the second click (state stopping) is a no-op — one POST.
  assert.equal(controller.stop(), true);
  assert.equal(controller.snapshot().state, "stopping");
  assert.equal(controller.snapshot().inMotion, false);
  assert.equal(controller.stop(), false);
  assert.equal(calls.stop, 1);
  releaseStop({ status: "cancelled" });
  await waiting();
  assert.equal(controller.snapshot().state, "stopped");
  assert.equal(calls.stop, 1);
  controller.dispose();
});

test("controller: hover never arms a quote from fixed/submitting/rerouting/stopping", async () => {
  const quotes = [];
  let releaseConfirm;
  const controller = createRouteController({
    debounceMs: 1,
    requestQuote: (id) => { quotes.push(id); return Promise.resolve(quote(Number(id))); },
    confirmMove: () => new Promise((r) => { releaseConfirm = r; }),
    requestReroute: () => Promise.resolve({}),
    requestStop: () => Promise.resolve({}),
    onChange: () => {},
  });
  controller.hoverLocation("3");
  await new Promise((r) => setTimeout(r, 10));
  assert.deepEqual(quotes, ["3"]);
  controller.activateLocation("3");
  assert.equal(controller.snapshot().state, "fixed");
  // Hover over another location while fixed: ignored, zero quote calls.
  controller.hoverLocation("2");
  await new Promise((r) => setTimeout(r, 20));
  assert.equal(controller.snapshot().state, "fixed");
  assert.deepEqual(quotes, ["3"]);
  assert.equal(controller.snapshot().destinationId, "3");

  // Submitting is also closed to hover.
  controller.activateLocation("3");
  assert.equal(controller.snapshot().state, "submitting");
  controller.hoverLocation("2");
  await new Promise((r) => setTimeout(r, 20));
  assert.deepEqual(quotes, ["3"]);
  assert.equal(controller.snapshot().state, "submitting");
  releaseConfirm({ task_id: 1 });
  await waiting();
  controller.dispose();
});

test("controller: stale with a null fresh quote goes unavailable with the stale notice", async () => {
  const calls = { confirm: 0 };
  const toasts = [];
  const controller = createRouteController({
    debounceMs: 1,
    requestQuote: () => Promise.resolve(quote(3)),
    confirmMove: () => {
      calls.confirm += 1;
      return Promise.reject(Object.assign(new Error("ROUTE_STALE"), {
        status: 409, detail: "ROUTE_STALE", data: { detail: "ROUTE_STALE", quote: null },
      }));
    },
    onChange: () => {},
    onToast: (message) => toasts.push(message),
  });
  controller.hoverLocation("3");
  await new Promise((r) => setTimeout(r, 10));
  controller.activateLocation("3");
  controller.activateLocation("3");
  await waiting();
  const snapshot = controller.snapshot();
  assert.equal(snapshot.state, "unavailable");
  assert.equal(snapshot.stale, true);
  assert.equal(snapshot.notice, ROUTE_STALE_NOTICE);
  assert.equal(snapshot.error, ROUTE_STALE_NOTICE);
  assert.equal(snapshot.quote, null);
  assert.equal(snapshot.fixed, false);
  assert.equal(calls.confirm, 1);
  await new Promise((r) => setTimeout(r, 20));
  assert.equal(calls.confirm, 1, "no auto-retry on a null fresh quote");
  assert.ok(toasts.includes(ROUTE_STALE_NOTICE), toasts);
  controller.dispose();
});

test("controller: cancelled submission returns to idle without a failure toast", async () => {
  const toasts = [];
  const controller = createRouteController({
    debounceMs: 1,
    requestQuote: () => Promise.resolve(quote(3)),
    confirmMove: () => Promise.reject(Object.assign(new Error("route cancelled"), {
      status: 0, detail: "route_cancelled", cancelled: true,
    })),
    onChange: () => {},
    onToast: (message) => toasts.push(message),
  });
  controller.hoverLocation("3");
  await new Promise((r) => setTimeout(r, 10));
  controller.activateLocation("3");
  controller.activateLocation("3");
  assert.equal(controller.snapshot().state, "submitting");
  await waiting();
  assert.equal(controller.snapshot().state, "idle");
  assert.deepEqual(toasts, []);
  assert.equal(routeStep({ ...createRouteState(), state: "submitting" },
    "submitCancelled").state, "idle");
  controller.dispose();
});

test("controller: cancel / background cancel the fix before the route chip", async () => {
  const controller = createRouteController({
    debounceMs: 1,
    requestQuote: () => Promise.resolve(quote(3)),
    confirmMove: () => Promise.resolve({}),
    onChange: () => {},
  });
  controller.hoverLocation("3");
  await new Promise((r) => setTimeout(r, 10));
  assert.equal(controller.snapshot().state, "quoted");
  // Empty-ground click cancels the route preview.
  assert.equal(controller.backgroundClick(), true);
  assert.equal(controller.snapshot().state, "idle");
  assert.equal(controller.snapshot().quote, null);

  // Fix then Esc (cancel) returns to quoted; second Esc clears to idle.
  controller.hoverLocation("3");
  await new Promise((r) => setTimeout(r, 10));
  controller.activateLocation("3");
  assert.equal(controller.snapshot().state, "fixed");
  assert.equal(controller.cancel(), true);
  assert.equal(controller.snapshot().state, "quoted");
  assert.equal(controller.cancel(), true);
  assert.equal(controller.snapshot().state, "idle");
  assert.equal(controller.snapshot().fixed, false);
  controller.dispose();
});

test("heroPose follows multi-waypoint quote paths; 2-way path stays linear", () => {
  const locs = [
    { id: 1, x: 0, y: 0, type: "settlement" },
    { id: 2, x: 100, y: 100, type: "shop" },
    { id: 3, x: 50, y: 100, type: "workshop" },
  ];
  const self = { location_id: 1 };
  const start = layoutPosition(locs[0]);
  const mid = layoutPosition(locs[1]);
  const end = layoutPosition(locs[2]);
  const legacy = { active: [{ task_type: "MOVE", started_at: 0, ends_at: 10,
    parameters: { path: [1, 3] } }] };
  const linear = heroPose(self, locs, legacy, 5, layoutPosition);
  assert.ok(Math.abs(linear.x - (start.x + end.x) / 2) < 1e-9);
  assert.ok(Math.abs(linear.z - (start.z + end.z) / 2) < 1e-9);
  assert.equal(linear.moving, true);

  // Path [1, 2, 3]: at 25% the hero is a quarter along 1→2, not on 1→3.
  const path = { active: [{ task_type: "MOVE", started_at: 0, ends_at: 10,
    parameters: { path: [1, 2, 3] } }] };
  const d1 = Math.hypot(mid.x - start.x, mid.z - start.z);
  const d2 = Math.hypot(end.x - mid.x, end.z - mid.z);
  const total = d1 + d2;
  const quarter = heroPose(self, locs, path, 2.5, layoutPosition);
  const f = 0.25 * total;
  if (f <= d1) {
    const r = f / d1;
    assert.ok(Math.abs(quarter.x - (start.x + (mid.x - start.x) * r)) < 1e-9);
    assert.ok(Math.abs(quarter.z - (start.z + (mid.z - start.z) * r)) < 1e-9);
  } else {
    const r = (f - d1) / d2;
    assert.ok(Math.abs(quarter.x - (mid.x + (end.x - mid.x) * r)) < 1e-9);
    assert.ok(Math.abs(quarter.z - (mid.z + (end.z - mid.z) * r)) < 1e-9);
  }
  const finish = heroPose(self, locs, path, 10, layoutPosition);
  assert.equal(finish.moving, false);
  assert.ok(Math.abs(finish.x - end.x) < 1e-9 && Math.abs(finish.z - end.z) < 1e-9);
  // A path already starting at the origin is not double-prepended:
  // [1,2,3,4] and [2,3,4] (implicit base) produce the identical trajectory.
  const locs4 = [...locs, { id: 4, x: 60, y: 70, type: "well" }];
  const explicit4 = { active: [{ task_type: "MOVE", started_at: 0, ends_at: 10,
    parameters: { path: [1, 2, 3, 4] } }] };
  const implicitBase = { active: [{ task_type: "MOVE", started_at: 0, ends_at: 10,
    parameters: { path: [2, 3, 4] } }] };
  assert.deepEqual(heroPose(self, locs4, implicitBase, 5, layoutPosition),
    heroPose(self, locs4, explicit4, 5, layoutPosition));
  assert.deepEqual(heroPose(self, locs, { active: [{ task_type: "MOVE",
    started_at: 0, ends_at: 10, parameters: { path: [1, 2] } }] }, 5,
    (loc) => locationToTerrain(loc)),
  { x: (locationToTerrain(locs[0]).x + locationToTerrain(locs[1]).x) / 2,
    z: (locationToTerrain(locs[0]).z + locationToTerrain(locs[1]).z) / 2,
    locId: 1, moving: true, targetId: 2, progress: 0.5 });
  assert.equal(ROUTE_FIXED_HINT, "Маршрут зафиксирован — клик ещё раз: идти");
});
