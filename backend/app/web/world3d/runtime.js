import { backendLabelFor, createDiagnosticsPanel } from "./diagnostics.js";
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
    buildId: "#479-pr4a",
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
  const handle = {
    applySnapshot(world, locations, self, ownTasks) {
      if (disposed) return;
      stage.applyLocations(locations);
      stage.applyHero(self, heroPose(self, locations, ownTasks, world?.game_timestamp));
    },
    setView(mode, nextContext = {}) {
      if (disposed || !["world", "place", "conversation"].includes(mode)) return;
      view = mode;
      context = { ...nextContext };
    },
    getViewContext: () => ({
      view, ...stage.cameraState(), context: { ...context }, heroElevation: stage.heroElevation(),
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
