import { backendLabelFor, createDiagnosticsPanel } from "./diagnostics.js";
import { createEntityRegistry, eventMarkers } from "./entities.js";
import { layoutPosition } from "./layout.js";
import { createLod } from "./lod.js";
import { createRenderer } from "./renderer.js";
import { heroPose } from "./terrain.js";

export function mount(host, options = {}) {
  const doc = host.ownerDocument;
  const win = doc.defaultView;
  let disposed = false, initialized = false, raf = null, frameCount = 0;
  let width = 0, height = 0, pixelRatio = 0;
  let backendLabel = "", frameData = {};
  let view = "world", context = {};
  const events = new AbortController();
  const stage = createRenderer(host, { onSelect: options.onSelect, onFailure: fail });
  const diagnostics = createDiagnosticsPanel(host, {
    backendLabel: "Запуск 3D…",
    buildId: "#479-pr4b",
    getMeta: () => ({
      viewport: { width: win.innerWidth, height: win.innerHeight, devicePixelRatio: pixelRatio },
      internal: { width: frameData.width, height: frameData.height },
      scale: frameData.scale,
      triangles: frameData.triangles,
      drawCalls: frameData.drawCalls,
      scenario: `world3d-${view}`,
    }),
  });
  const observer = new win.ResizeObserver(resize);
  const registry = createEntityRegistry();
  const lod = createLod();
  let lastLocations = [];
  const objectCache = new Map(); // location id -> { signature, list }

  /* Cache per location + appearance versions: unchanged lists are skipped;
     object entities keep stable visual_instance_id keys. */
  function mergeObjects(incoming) {
    if (!incoming) return;
    const entries = incoming instanceof Map ? [...incoming.entries()] : Object.entries(incoming);
    for (const [id, list] of entries) {
      if (!Array.isArray(list)) continue;
      const signature = list.map((o) =>
        `${o.id}:${o.visual_instance_id ?? ""}:${o.appearance_version ?? 1}`).join("|");
      const prev = objectCache.get(String(id));
      if (prev && prev.signature === signature) continue;
      objectCache.set(String(id), { signature, list });
    }
  }

  function pruneObjects(locations) {
    const ids = new Set(locations.map((l) => String(l.id)));
    for (const id of [...objectCache.keys()]) {
      if (!ids.has(id)) objectCache.delete(id);
    }
  }

  function applySnapshot(world, locations, self, ownTasks, extras = {}) {
    if (disposed) return;
    const list = Array.isArray(locations) ? locations : [];
    lastLocations = list;
    mergeObjects(extras.objects);
    pruneObjects(list);
    const pose = heroPose(self, list, ownTasks, world?.game_timestamp, layoutPosition);
    const hero = self && pose
      ? { id: self.id, name: self.name || "", x: pose.x, z: pose.z,
          locationId: pose.locId, moving: pose.moving }
      : null;
    const { ops } = registry.reconcile({
      locations: list,
      objectsByLocation: new Map([...objectCache].map(([id, { list }]) => [id, list])),
      hero,
    });
    stage.applyEntityOps(ops, { locations: list });
    stage.applyHero(self, pose);
    // Generic event envelope only (feed already deduped by id); markers reuse
    // the DOM map's criticality semantics. Cargo #489 plugs object reconcile
    // through `extras.objects` above — no fabricated cargo entities here.
    stage.applyEventMarkers(eventMarkers(extras.events || [], list));
    stage.applyLodBand(lod.band);
  }

  /* Bounded object-fetch targets: selected POI always, plus locations inside
     the current mid/near camera band (capped, nearest first). */
  function objectLocations(selectedId) {
    if (disposed) return [];
    const ids = new Set();
    if (selectedId !== null && selectedId !== undefined) ids.add(String(selectedId));
    if (lod.band !== "far") {
      const cam = stage.cameraState();
      const radius = Math.max(12, cam.effectiveDistance * 0.8);
      const near = [];
      for (const loc of lastLocations) {
        const pos = layoutPosition(loc);
        if (!pos) continue;
        const d = Math.hypot(pos.x - cam.target.x, pos.z - cam.target.z);
        if (d <= radius) near.push({ id: loc.id, d });
      }
      near.sort((a, b) => a.d - b.d || String(a.id).localeCompare(String(b.id)));
      for (const item of near) {
        if (ids.size === 8) break;
        ids.add(String(item.id));
      }
    }
    const byId = new Map(lastLocations.map((l) => [String(l.id), l.id]));
    return [...ids].map((id) => (byId.has(id) ? byId.get(id)
      : (/^\d+$/.test(id) ? Number(id) : id)));
  }

  const handle = {
    applySnapshot,
    objectLocations,
    setView(mode, nextContext = {}) {
      if (disposed || !["world", "place", "conversation"].includes(mode)) return;
      view = mode;
      context = { ...nextContext };
    },
    getViewContext: () => ({
      view, ...stage.cameraState(), context: { ...context },
      heroElevation: stage.heroElevation(),
      band: lod.band, lodPending: lod.pending,
      entities: stage.entitySummary(),
    }),
    focusHero: () => { if (!disposed) stage.focusHero(); },
    north: () => { if (!disposed) stage.north(); },
    get backendLabel() { return backendLabel; },
    get backend() { return stage.renderer.backend; },
    get frameCount() { return frameCount; },
    dispose,
  };
  host.__world3d = handle;

  function schedule() {
    if (raf === null && initialized && !disposed && !doc.hidden && width && height) {
      raf = win.requestAnimationFrame(render);
    }
  }

  function render(now) {
    raf = null;
    if (!host.isConnected) { dispose(); return; }
    if (disposed || doc.hidden) return;
    try {
      const previousBand = lod.band;
      const band = lod.update(stage.effectiveDistance(), now);
      if (band !== previousBand) {
        stage.applyLodBand(band);
        options.onBandChange?.(band);
      }
      frameData = stage.render();
      if (disposed) return;
      frameCount++;
      diagnostics.applyFrame({ now, backendLabel, ...frameData });
      if (frameCount === 1) options.onReady?.();
      schedule();
    } catch (error) {
      fail(error);
    }
  }

  function resetFrameTiming(reason) {
    diagnostics.abortMeasurement(reason);
    diagnostics.resetFrameTiming();
  }

  function resize() {
    if (disposed || !initialized) return;
    const w = host.clientWidth, h = host.clientHeight, dpr = win.devicePixelRatio || 1;
    if (w === width && h === height && dpr === pixelRatio) return;
    if (width && height) resetFrameTiming("resize");
    width = w;
    height = h;
    pixelRatio = dpr;
    if (width && height) stage.resize(width, height);
    schedule();
  }

  function visibility() {
    if (doc.hidden) {
      resetFrameTiming("hidden");
      if (raf !== null) win.cancelAnimationFrame(raf);
      raf = null;
    } else schedule();
  }

  function fail(error) {
    if (disposed) return;
    resetFrameTiming("backend-loss");
    dispose();
    options.onFailure?.(error);
  }

  function dispose() {
    if (disposed) return;
    disposed = true;
    if (raf !== null) win.cancelAnimationFrame(raf);
    events.abort();
    observer.disconnect();
    diagnostics.dispose();
    registry.reset();
    objectCache.clear();
    stage.dispose();
    if (host.__world3d === handle) delete host.__world3d;
  }

  stage.ready.then(() => {
    if (disposed) return;
    initialized = true;
    backendLabel = backendLabelFor(stage.renderer.backend.isWebGPUBackend === true);
    diagnostics.setBackend(backendLabel);
    doc.addEventListener("visibilitychange", visibility, { signal: events.signal });
    win.addEventListener("resize", resize, { signal: events.signal });
    observer.observe(host);
    resize();
  }).catch(fail);
  return handle;
}
