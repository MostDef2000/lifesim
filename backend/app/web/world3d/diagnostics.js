/* #479 PR-4A: 3D island diagnostics.
   Pure statistics + measurement state live at the top (Node-testable, no DOM,
   no three.js). The DOM panel below adapts the Harbor diagnostics pattern
   (live 20s window mean/P95, explicit 20s measurement, abort on hidden /
   resize / backend loss) with no global id coupling: everything is scoped
   to the host element's .world3d-diag node and removed on dispose. */

export const MEASURE_MS = 20000;
export const LIVE_WINDOW_MS = 20000;
export const RECENT_WINDOW_MS = 1000;
export const STORAGE_KEY = "vl1.world3d.measure.v1";
export const SCHEMA = "lifesim.world3d.measure.v1";

/* Mean + P95 frame interval and mean FPS on a list of intervals (ms).
   Same estimator as Harbor diagnostics.js (ceiling-index P95). */
export function frameStats(intervals) {
  const list = Array.isArray(intervals)
    ? intervals.filter((v) => typeof v === "number" && Number.isFinite(v) && v > 0)
    : [];
  if (!list.length) return { fps: null, meanMs: null, p95Ms: null, samples: 0 };
  const sorted = list.slice().sort((a, b) => a - b);
  const meanMs = list.reduce((n, v) => n + v, 0) / list.length;
  const p95Ms = sorted[Math.ceil(0.95 * sorted.length) - 1];
  return { fps: 1000 / meanMs, meanMs, p95Ms, samples: list.length };
}

/* Rolling live frame buffer: entries are [timestampMs, intervalMs].
   Live "drawn FPS" reads the last second; mean/P95 read the 20s window. */
export class FrameWindow {
  constructor({ windowMs = LIVE_WINDOW_MS, recentMs = RECENT_WINDOW_MS } = {}) {
    this.windowMs = windowMs;
    this.recentMs = recentMs;
    this.buf = [];
  }
  push(now, deltaMs) {
    if (!Number.isFinite(now) || !Number.isFinite(deltaMs) || deltaMs <= 0) return false;
    this.buf.push([now, deltaMs]);
    while (this.buf.length > 1 && this.buf[0][0] < now - this.windowMs) this.buf.shift();
    return true;
  }
  recentStats(now) {
    return frameStats(this.buf.filter(([ts]) => ts >= now - this.recentMs).map(([, d]) => d));
  }
  overallStats() {
    return frameStats(this.buf.map(([, d]) => d));
  }
  trace(now) {
    // 101 buckets over the window; max interval per bucket (Harbor sparkline).
    const out = new Array(101).fill(0);
    for (const [ts, d] of this.buf) {
      const age = now - ts;
      if (age < 0 || age > this.windowMs) continue;
      const i = Math.max(0, Math.min(100, 100 - Math.floor(age / (this.windowMs / 100))));
      out[i] = Math.max(out[i], d);
    }
    return out;
  }
  clear() { this.buf.length = 0; }
}

/* Explicit fixed-duration measurement. Completed result is kept SEPARATE
   from live values and survives later aborts; aborted runs never overwrite
   a completed result. Abort reasons: hidden | resize | backend-loss. */
export class Measurement {
  constructor({ durationMs = MEASURE_MS } = {}) {
    this.durationMs = durationMs;
    this.active = false;
    this.startedAt = null;
    this.lastFrameAt = null;
    this.samples = [];
    this.completed = null;
    this.completedAt = null;
    this.aborted = null;
  }
  start(now) {
    if (this.active) return false;
    this.active = true;
    this.startedAt = now;
    this.lastFrameAt = now;
    this.samples = [];
    this.aborted = null;
    return true;
  }
  remainingMs(now) {
    if (!this.active) return 0;
    return Math.max(0, this.durationMs - (now - this.startedAt));
  }
  /* Record one rendered frame. deltaMs is the interval since the previous
     successful frame (null for the first frame after start — skipped like
     Harbor). Completes when elapsed reaches durationMs. */
  addFrame(now, deltaMs, meta = null) {
    if (!this.active) return null;
    if (Number.isFinite(deltaMs) && deltaMs > 0) this.samples.push(deltaMs);
    this.lastFrameAt = now;
    const elapsed = now - this.startedAt;
    if (elapsed >= this.durationMs) {
      const stats = frameStats(this.samples);
      this.completed = measurementRecord({
        ...(meta || {}),
        durationMs: this.durationMs,
        elapsedMs: elapsed,
        samples: this.samples.length,
        fps: stats.fps,
        meanMs: stats.meanMs,
        p95Ms: stats.p95Ms,
      });
      this.completedAt = now;
      this.active = false;
      this.aborted = null;
      return { completed: this.completed };
    }
    return { remainingMs: this.durationMs - elapsed };
  }
  abort(reason) {
    if (!this.active) return false;
    this.active = false;
    this.aborted = String(reason || "aborted");
    return true;
  }
}

/* Export payload: build id, backend, viewport, internal resolution + render
   scale, duration, samples, fps, mean/P95, triangles, draw calls, scenario.
   Never contains account/character data. */
export function measurementRecord(input = {}) {
  const vp = input.viewport || {};
  const internal = input.internal || {};
  const num = (v) => (typeof v === "number" && Number.isFinite(v) ? v : null);
  return {
    schema: SCHEMA,
    buildId: String(input.buildId ?? "unknown"),
    backend: String(input.backend ?? "unknown"),
    scenario: String(input.scenario ?? "world3d-world"),
    viewport: {
      width: num(vp.width), height: num(vp.height), devicePixelRatio: num(vp.devicePixelRatio),
    },
    internal: { width: num(internal.width), height: num(internal.height) },
    scale: num(input.scale),
    durationMs: num(input.durationMs),
    elapsedMs: num(input.elapsedMs),
    samples: num(input.samples) ?? 0,
    fps: num(input.fps),
    meanMs: num(input.meanMs),
    p95Ms: num(input.p95Ms),
    triangles: num(input.triangles),
    drawCalls: num(input.drawCalls),
  };
}

export function backendLabelFor(isWebGPU, available = true) {
  if (!available) return "3D unavailable";
  return isWebGPU ? "WEBGPU" : "WEBGL 2 fallback — WebGPU unavailable";
}

/* ---------- DOM panel (browser only) ---------- */

function line(parent, cls, label, value = "—") {
  const row = document.createElement("div");
  row.className = `world3d-diag-row ${cls}`;
  const key = document.createElement("span");
  key.className = "world3d-diag-key";
  key.textContent = label;
  const val = document.createElement("b");
  val.className = "world3d-diag-val";
  val.textContent = value;
  row.append(key, val);
  parent.append(row);
  return val;
}

function btn(text, cls) {
  const b = document.createElement("button");
  b.type = "button";
  b.className = `world3d-btn ${cls}`;
  b.textContent = text;
  return b;
}

export function createDiagnosticsPanel(host, options = {}) {
  const doc = host.ownerDocument || document;
  let backendLabel = options.backendLabel || backendLabelFor(false, true);
  const getMeta = typeof options.getMeta === "function" ? options.getMeta : () => ({});
  const live = new FrameWindow();
  const measurement = new Measurement({ durationMs: MEASURE_MS });
  let previousFrame = null;
  let lastDisplay = -Infinity;
  let disposed = false;
  let lastExport = null;

  const panel = doc.createElement("aside");
  panel.className = "world3d-diag";
  panel.setAttribute("aria-label", "Диагностика 3D-вида");

  const head = doc.createElement("div");
  head.className = "world3d-diag-head";
  const title = doc.createElement("span");
  title.textContent = "3D · диагностика";
  const backendEl = doc.createElement("span");
  backendEl.className = "world3d-diag-backend";
  backendEl.textContent = backendLabel;
  head.append(title, backendEl);
  panel.append(head);

  const numbers = doc.createElement("div");
  numbers.className = "world3d-diag-numbers";
  const fpsEl = doc.createElement("b");
  fpsEl.className = "world3d-diag-fps";
  fpsEl.textContent = "—";
  const fpsLabel = doc.createElement("span");
  fpsLabel.textContent = " FPS";
  const delayEl = doc.createElement("span");
  delayEl.className = "world3d-diag-delay";
  delayEl.textContent = "— мс";
  numbers.append(fpsEl, fpsLabel, delayEl);
  panel.append(numbers);

  const resEl = line(panel, "world3d-diag-res", "Разрешение", "—");
  const meanEl = line(panel, "world3d-diag-mean", "Среднее · 20 с", "—");
  const p95El = line(panel, "world3d-diag-p95", "P95 кадра", "—");
  const geoEl = line(panel, "world3d-diag-geo", "Геометрия", "—");

  const status = doc.createElement("div");
  status.className = "world3d-diag-status";
  status.setAttribute("role", "status");
  status.textContent = "";
  panel.append(status);

  const result = doc.createElement("div");
  result.className = "world3d-diag-result";
  result.textContent = "";
  panel.append(result);

  const controls = doc.createElement("div");
  controls.className = "world3d-diag-actions";
  const measureBtn = btn("Замерить 20 с", "world3d-diag-measure");
  const exportBtn = btn("Экспорт JSON", "world3d-diag-export");
  exportBtn.disabled = true;
  controls.append(measureBtn, exportBtn);
  panel.append(controls);

  function setBackend(label) {
    backendLabel = String(label);
    backendEl.textContent = backendLabel;
  }

  function showCompleted(record) {
    if (!record) return;
    lastExport = record;
    const fps = record.fps != null ? record.fps.toFixed(1) : "—";
    const p95 = record.p95Ms != null ? record.p95Ms.toFixed(1) : "—";
    result.textContent = `Замер · ${fps} FPS · P95 ${p95} мс · ${record.samples} кадров`;
    exportBtn.disabled = false;
  }

  function persist(record) {
    try { window.localStorage.setItem(STORAGE_KEY, JSON.stringify(record)); } catch (e) { /* best effort */ }
  }

  function loadStored() {
    try {
      const raw = window.localStorage.getItem(STORAGE_KEY);
      if (!raw) return null;
      const parsed = JSON.parse(raw);
      return parsed && parsed.schema === SCHEMA ? parsed : null;
    } catch (e) { return null; }
  }

  function applyFrame(frame) {
    if (disposed || !frame || !Number.isFinite(frame.now)) return;
    const now = frame.now;
    backendLabel = frame.backendLabel || backendLabel;
    backendEl.textContent = backendLabel;
    resEl.textContent = `${frame.width} × ${frame.height} · ${Number(frame.scale).toFixed(2)}×`;
    const delta = previousFrame == null ? null : now - previousFrame;
    previousFrame = now;
    if (delta != null && delta > 0 && !frame.hidden) {
      live.push(now, delta);
      if (measurement.active) {
        const outcome = measurement.addFrame(now, delta, {
          buildId: options.buildId, backend: backendLabel, ...getMeta(),
        });
        if (outcome && outcome.completed) {
          status.textContent = "Замер завершён";
          showCompleted(outcome.completed);
          persist(outcome.completed);
          measureBtn.disabled = false;
          measureBtn.textContent = "Повторить замер";
        } else if (outcome) {
          measureBtn.textContent = `Осталось ${Math.max(0, Math.ceil(outcome.remainingMs / 1000))} с`;
        }
      }
    }
    if (now - lastDisplay < 350) return;
    lastDisplay = now;
    const recent = live.recentStats(now);
    const overall = live.overallStats();
    fpsEl.textContent = recent.fps != null ? recent.fps.toFixed(1) : "—";
    delayEl.textContent = recent.meanMs != null ? `${recent.meanMs.toFixed(1)} мс` : "— мс";
    fpsEl.classList.toggle("is-low", overall.fps != null && overall.fps < 30);
    meanEl.textContent = overall.fps != null ? `${overall.fps.toFixed(1)} FPS` : "—";
    p95El.textContent = overall.p95Ms != null ? `${overall.p95Ms.toFixed(1)} мс` : "—";
    p95El.classList.toggle("is-warn", overall.p95Ms != null && overall.p95Ms > 33.333);
    const tri = Number.isFinite(frame.triangles) ? (frame.triangles / 1000).toFixed(1) + " тыс." : "—";
    const calls = Number.isFinite(frame.drawCalls) ? String(frame.drawCalls) : "—";
    geoEl.textContent = `${tri} треуг. · ${calls} выз.`;
  }

  function startMeasurement(opts = {}) {
    if (disposed) return false;
    const durationMs = Number.isFinite(opts.durationMs) && opts.durationMs > 0
      ? opts.durationMs : MEASURE_MS;
    if (measurement.active) return false;
    measurement.durationMs = durationMs;
    measurement.start(performance.now());
    previousFrame = null;
    status.textContent = "Идёт запись…";
    measureBtn.disabled = true;
    measureBtn.textContent = `Осталось ${Math.ceil(durationMs / 1000)} с`;
    return true;
  }

  function abortMeasurement(reason) {
    if (disposed) return false;
    const ok = measurement.abort(reason);
    if (ok) {
      status.textContent = "Замер прерван";
      measureBtn.disabled = false;
      measureBtn.textContent = "Замерить 20 с";
    }
    return ok;
  }

  function exportPayload() {
    return lastExport;
  }

  function download() {
    if (!lastExport) return null;
    const payload = JSON.stringify(lastExport, null, 2);
    try {
      const blob = new Blob([payload], { type: "application/json" });
      const url = URL.createObjectURL(blob);
      const a = doc.createElement("a");
      a.href = url;
      a.download = `world3d-measure-${String(lastExport.buildId || "build")}.json`;
      a.className = "world3d-diag-download";
      a.textContent = "world3d measure";
      doc.body.append(a);
      a.click();
      a.remove();
      setTimeout(() => { try { URL.revokeObjectURL(url); } catch (e) { /* gone */ } }, 0);
    } catch (e) { /* download is best effort */ }
    return payload;
  }

  measureBtn.addEventListener("click", () => startMeasurement());
  exportBtn.addEventListener("click", () => download());
  host.append(panel);

  const stored = loadStored();
  if (stored) showCompleted(stored);

  return {
    el: panel,
    applyFrame,
    resetFrameTiming() { previousFrame = null; },
    setBackend,
    startMeasurement,
    abortMeasurement,
    exportPayload,
    download,
    measurement,
    live,
    get disposed() { return disposed; },
    get lastExport() { return lastExport; },
    dispose() {
      if (disposed) return;
      disposed = true;
      panel.remove();
      live.clear();
    },
  };
}
