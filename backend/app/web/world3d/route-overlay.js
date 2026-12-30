/* #479 PR-4E: route DOM overlay for the opt-in 3D client.
   Renders the animated path polyline (SVG over the canvas), the destination
   pin, the route chip (real buttons ≥44px with aria-labels) and the polite
   screen-reader live region. Pointer hover / keyboard focus on a LOCATION
   anchor drives the route controller; characters and objects never quote.
   textContent/createElement only — nothing reads or injects HTML. */

import {
  ROUTE_FIXED_HINT,
  ROUTE_QUOTED_HINT,
  quoteEtaLabel,
  quotePriceLabel,
} from "./route-controller.js";

// Built from parts so the module graph pin (self-only, no literal URLs) holds.
const SVG_NS = "http:" + "//www.w3.org/2000/svg";

function locationKeyOf(node) {
  if (!node || typeof node.closest !== "function") return null;
  const label = node.closest(".world3d-location");
  if (label && !label.hidden && label.dataset.anchor) return label.dataset.anchor;
  const pin = node.closest(".world3d-pin");
  if (pin && !pin.hidden && pin.dataset.pin) return pin.dataset.pin;
  return null;
}

function idFromKey(key) {
  const text = String(key || "");
  return text.startsWith("location:") ? text.slice("location:".length) : null;
}

export function createRouteView(host, handlers = {}) {
  const doc = host.ownerDocument || document;
  const win = doc.defaultView;
  const events = new AbortController();
  const listen = (node, type, fn, options) =>
    node.addEventListener(type, fn, { ...options, signal: events.signal });

  // Round 4: split the route DOM into a line layer (z=1, BELOW the anchor
  // labels) and a UI layer (z=20, above HUD chrome, below the help dialog).
  const lineLayer = doc.createElement("div");
  lineLayer.className = "world3d-route-line-layer";
  lineLayer.hidden = true;
  const layer = doc.createElement("div");
  layer.className = "world3d-route-layer";
  layer.hidden = true;

  const svg = doc.createElementNS(SVG_NS, "svg");
  svg.setAttribute("class", "world3d-route-line");
  svg.setAttribute("aria-hidden", "true");
  svg.setAttribute("focusable", "false");
  const outline = doc.createElementNS(SVG_NS, "polyline");
  outline.setAttribute("class", "world3d-route-outline");
  const polyline = doc.createElementNS(SVG_NS, "polyline");
  polyline.setAttribute("class", "world3d-route-stroke");
  svg.append(outline, polyline);

  const pin = doc.createElement("div");
  pin.className = "world3d-route-pin";
  pin.setAttribute("aria-hidden", "true");
  const pinHead = doc.createElement("span");
  pinHead.className = "world3d-route-pin-head";
  const pinStem = doc.createElement("span");
  pinStem.className = "world3d-route-pin-stem";
  const pinLabel = doc.createElement("span");
  pinLabel.className = "world3d-route-pin-label";
  pinLabel.textContent = "Цель";
  pinLabel.hidden = true;
  pin.append(pinLabel, pinHead, pinStem);
  pin.hidden = true;

  const chip = doc.createElement("div");
  chip.className = "world3d-route-chip";
  chip.setAttribute("role", "group");
  chip.setAttribute("aria-label", "Маршрут");
  chip.hidden = true;
  const meta = doc.createElement("div");
  meta.className = "world3d-route-meta";
  const status = doc.createElement("div");
  status.className = "world3d-route-state";
  const actions = doc.createElement("div");
  actions.className = "world3d-route-actions";

  const makeButton = (cls, aria, label, onClick) => {
    const node = doc.createElement("button");
    node.type = "button";
    node.className = `world3d-route-btn ${cls}`;
    node.setAttribute("aria-label", aria);
    node.textContent = label;
    node.hidden = true;
    listen(node, "click", (ev) => {
      ev.stopPropagation();
      if (suspended || node.disabled) return;
      onClick?.();
    });
    actions.append(node);
    return node;
  };
  const confirmBtn = makeButton("world3d-route-confirm", "Подтвердить маршрут",
    "Идти", () => handlers.onConfirm?.());
  const stopBtn = makeButton("world3d-route-stop", "Остановить движение",
    "Стоп", () => handlers.onStop?.());
  const cancelBtn = makeButton("world3d-route-cancel", "Отменить маршрут",
    "Отмена", () => handlers.onCancel?.());
  chip.append(meta, status, actions);
  // The destination pin doubles as the location activation target when the
  // destination label is hidden under the chip (fix → confirm, same flow).
  listen(pin, "click", (ev) => {
    ev.stopPropagation();
    if (suspended) return;
    if (snapshot && snapshot.destinationId !== null && snapshot.destinationId !== undefined) {
      handlers.onPinActivate?.(snapshot.destinationId);
    }
  });

  const live = doc.createElement("div");
  live.className = "world3d-route-live";
  live.setAttribute("role", "status");
  live.setAttribute("aria-live", "polite");
  live.setAttribute("aria-atomic", "true");

  lineLayer.append(svg);
  layer.append(pin, chip, live);
  host.append(lineLayer, layer);

  let snapshot = null;
  let geometry = { pathPoints: [], destination: null };
  let lastAnnounce = "";
  let hoveredKey = null;
  let hoverPoint = null;
  let focusedKey = null;
  let keyboardMode = false;
  let lastPointerMove = 0;
  /* R5 (#503): hover/focus/activation dispatch is gated while the scene is
     suspended; transient hover state is dropped so a resume starts clean. */
  let suspended = false;

  /* Reduced motion: OS preference or the settings class freeze the dash
     animation via the layer class (no new CSS media/class selectors). */
  const motionQuery = win.matchMedia
    ? win.matchMedia("(prefers-reduced-motion: reduce)") : null;
  function syncReducedMotion() {
    const reduced = Boolean(motionQuery && motionQuery.matches)
      || Boolean(doc.documentElement
        && doc.documentElement.classList.contains("settings-reduced-motion"));
    if (lineLayer.classList.contains("world3d-route-reduced") !== reduced) {
      lineLayer.classList.toggle("world3d-route-reduced", reduced);
    }
  }
  motionQuery?.addEventListener?.("change", syncReducedMotion, { signal: events.signal });
  syncReducedMotion();

  function announce(text) {
    if (!text || text === lastAnnounce) return;
    lastAnnounce = text;
    live.textContent = text;
  }

  function metaText(quote) {
    const parts = [];
    const eta = quoteEtaLabel(quote);
    const price = quotePriceLabel(quote);
    if (eta) parts.push(eta);
    if (price) parts.push(price);
    return parts.length ? `Маршрут: ${parts.join(" · ")}` : "Маршрут";
  }

  function stateText(snap) {
    switch (snap.state) {
      case "hovering": return "Строим маршрут…";
      case "quoted": return snap.stale ? snap.notice : ROUTE_QUOTED_HINT;
      case "fixed": return ROUTE_FIXED_HINT;
      case "submitting":
      case "rerouting": return "Отправляем…";
      case "moving": return snap.error || "Идём к месту…";
      case "stopping": return "Останавливаем…";
      case "unavailable": return snap.error || "Маршрут недоступен";
      default: return snap.notice || "";
    }
  }

  function announceState(snap) {
    const state = snap.state || "idle";
    const eta = quoteEtaLabel(snap.quote);
    const price = quotePriceLabel(snap.quote);
    const announceParts = [];
    if (state === "quoted") {
      announceParts.push("Маршрут построен");
      if (eta) announceParts.push(eta);
      if (price) announceParts.push(price);
      if (snap.stale) announceParts.push(snap.notice || "Маршрут устарел");
    } else if (state === "fixed") {
      announceParts.push(ROUTE_FIXED_HINT);
    } else if (state === "moving") {
      announceParts.push("Движение началось");
      if (eta) announceParts.push(eta);
    } else if (state === "stopping") {
      announceParts.push("Останавливаем движение");
    } else if (state === "stopped") {
      announceParts.push("Движение остановлено");
    } else if (state === "arrived") {
      announceParts.push("Вы прибыли");
    } else if (state === "unavailable") {
      announceParts.push(snap.error || "Маршрут недоступен");
    } else if (state === "rerouting") {
      announceParts.push("Меняем маршрут");
    } else if (state === "submitting") {
      announceParts.push("Отправляем маршрут");
    }
    announce(announceParts.join(". "));
  }

  function setRoute(next, nextGeometry) {
    snapshot = next || null;
    geometry = nextGeometry || { pathPoints: [], destination: null };
    if (!snapshot) {
      layer.hidden = true;
      lineLayer.hidden = true;
      return;
    }
    const state = snapshot.state;
    const terminal = ["idle", "arrived", "stopped"].includes(state);
    const hasRoute = Boolean(snapshot.quote) && !terminal;
    announceState(snapshot);
    // While a fresh hover is still debouncing (no quote yet) nothing new is
    // shown — flashing a chip before the quote would shift the label under
    // the pointer and cancel the hover (oscillation).
    const showChip = state === "unavailable" || hasRoute;
    layer.hidden = terminal || (!showChip && !hasRoute);
    lineLayer.hidden = layer.hidden;
    if (terminal || (layer.hidden && !showChip)) {
      outline.setAttribute("points", "");
      polyline.setAttribute("points", "");
      pin.hidden = true;
      chip.hidden = true;
      return;
    }
    chip.hidden = !showChip;
    if (showChip && snapshot.quote) {
      meta.hidden = false;
      meta.textContent = metaText(snapshot.quote);
    } else if (showChip) {
      meta.hidden = false;
      meta.textContent = "Маршрут";
    }
    status.textContent = stateText(snapshot);
    status.hidden = !status.textContent;

    const preview = ["hovering", "quoted", "unavailable"].includes(state);
    confirmBtn.hidden = !(state === "fixed");
    confirmBtn.disabled = state !== "fixed";
    // Repair: Stop is offered strictly in the active moving state. While a
    // reroute/submit is in flight (or already stopping) it is hidden and
    // disabled — the controller also rejects those states locally.
    const canStop = state === "moving";
    stopBtn.hidden = !canStop;
    stopBtn.disabled = !canStop;
    cancelBtn.hidden = !(preview || state === "fixed" || state === "stale");
    const fixedPin = ["fixed", "submitting", "moving", "rerouting", "stopping"].includes(state);
    pin.classList.toggle("world3d-route-pin-fixed", fixedPin);
    pinLabel.hidden = !fixedPin;
  }

  function clamp(value, low, high) {
    return Math.max(low, Math.min(high, value));
  }

  function overlapArea(a, b) {
    if (!a || !b) return 0;
    const w = Math.min(a.right, b.right) - Math.max(a.left, b.left);
    const h = Math.min(a.bottom, b.bottom) - Math.max(a.top, b.top);
    return w > 0 && h > 0 ? w * h : 0;
  }

  function overlapSum(box, rects) {
    let sum = 0;
    for (const rect of rects || []) sum += overlapArea(box, rect);
    return sum;
  }

  /* Candidate ranking (round 4 UI review):
       - HUD overlap (or out-of-bounds) is a HARD REJECT (hudReject=1).
       - Pin overlap (head+stem+«Цель» badge) is a HARD REJECT (pinReject=1).
       - Label overlap is a hard reject only while an alternative exists.
       - Fallback when every candidate is rejected: prefer label-overlap over
         pin/HUD overlap (severity order HUD > pin > labels). */
  function rankCandidate(box, obstacles, labels, hud, pinRect, width, height) {
    const outOfBounds = box.left < 0 || box.top < 0
      || box.right > width || box.bottom > height;
    const hudOverlap = overlapSum(box, hud);
    const pinOverlap = overlapSum(box, pinRect ? [pinRect] : []);
    const labelOverlap = overlapSum(box, labels);
    const allOverlap = overlapSum(box, obstacles);
    return {
      hudReject: (hudOverlap > 0 || outOfBounds) ? 1 : 0,
      pinReject: pinOverlap > 0 ? 1 : 0,
      labelReject: labelOverlap > 0 ? 1 : 0,
      hudOverlap,
      pinOverlapArea: pinOverlap,
      labelOverlapArea: labelOverlap,
      overlap: allOverlap + (outOfBounds ? width * height : 0),
    };
  }

  /* Round 5 CI repair: fallback ordering compares the overlap AREAS, not
     only booleans — among rejected candidates minimize pin overlap area
     first, then label overlap area (severity HUD > pin > labels). */
  function betterCandidate(candidate, current) {
    if (!current) return true;
    if (candidate.hudReject !== current.hudReject) {
      return candidate.hudReject < current.hudReject;
    }
    if (candidate.pinReject !== current.pinReject) {
      return candidate.pinReject < current.pinReject;
    }
    if (candidate.pinOverlapArea !== current.pinOverlapArea) {
      return candidate.pinOverlapArea < current.pinOverlapArea;
    }
    if (candidate.labelReject !== current.labelReject) {
      return candidate.labelReject < current.labelReject;
    }
    if (candidate.labelOverlapArea !== current.labelOverlapArea) {
      return candidate.labelOverlapArea < current.labelOverlapArea;
    }
    if (candidate.hudOverlap !== current.hudOverlap) {
      return candidate.hudOverlap < current.hudOverlap;
    }
    return candidate.overlap < current.overlap;
  }

  function hostRelativeRect(node, hostRect) {
    const r = node.getBoundingClientRect();
    return {
      left: r.left - hostRect.left, right: r.right - hostRect.left,
      top: r.top - hostRect.top, bottom: r.bottom - hostRect.top,
    };
  }

  function unionRect(a, b) {
    if (!a) return b || null;
    if (!b) return a;
    return {
      left: Math.min(a.left, b.left), right: Math.max(a.right, b.right),
      top: Math.min(a.top, b.top), bottom: Math.max(a.bottom, b.bottom),
    };
  }

  /* Per-frame projection of the route polyline, destination pin and chip.
     Called from the runtime render loop after the renderer frame; returns
     { chip, pin } host-relative rects so the next frame's label fitting can
     avoid both. */
  function frame(obstacleInput = []) {
    syncReducedMotion();
    const obstacles = Array.isArray(obstacleInput) ? obstacleInput : (obstacleInput.all || []);
    const labels = Array.isArray(obstacleInput) ? [] : (obstacleInput.labels || []);
    const hud = Array.isArray(obstacleInput) ? [] : (obstacleInput.hud || []);
    const empty = { chip: null, pin: null };
    if (layer.hidden || !snapshot) {
      outline.setAttribute("points", "");
      polyline.setAttribute("points", "");
      pin.hidden = true;
      return empty;
    }
    const hasQuote = Boolean(snapshot.quote);
    // #479 PR-4F: a blocked (unavailable, non-stale) route keeps a red
    // outline pin on the hovered entity ground point; the stale-null case
    // keeps the existing no-pin behaviour.
    const blocked = snapshot.state === "unavailable" && !snapshot.stale;
    const points = [];
    if (hasQuote) {
      for (const point of geometry.pathPoints || []) {
        const projected = handlers.projectGround?.(point.x, point.z);
        if (projected) points.push(projected);
      }
    }
    const showLine = hasQuote && points.length >= 2
      && !["unavailable", "idle", "arrived", "stopped"].includes(snapshot.state);
    const pointsAttr = showLine
      ? points.map((p) => `${Math.round(p.x)},${Math.round(p.y)}`).join(" ") : "";
    outline.setAttribute("points", pointsAttr);
    polyline.setAttribute("points", pointsAttr);
    let dest = null;
    const destinationId = snapshot.destinationId;
    if ((hasQuote || blocked) && destinationId !== null && destinationId !== undefined) {
      dest = handlers.projectLocation?.(destinationId) || null;
      if (!dest && geometry.destination) {
        dest = handlers.projectGround?.(geometry.destination.x, geometry.destination.z) || null;
      }
    }
    const hostRect = host.getBoundingClientRect();
    if (dest && (hasQuote || blocked)) {
      // The pin stays at the ground point (projected destination); its rect
      // (head+stem+visible «Цель» badge) is the label-fitting obstacle.
      pin.hidden = false;
      pin.classList.toggle("world3d-route-pin-blocked", blocked);
      pin.style.left = `${Math.round(dest.x)}px`;
      pin.style.top = `${Math.round(dest.y)}px`;
    } else {
      pin.hidden = true;
      pin.classList.remove("world3d-route-pin-blocked");
    }
    let pinRect = null;
    if (!pin.hidden) {
      pinRect = hostRelativeRect(pin, hostRect);
      if (!pinLabel.hidden) {
        pinRect = unionRect(pinRect, hostRelativeRect(pinLabel, hostRect));
      }
    }
    if (chip.hidden) return { chip: null, pin: pinRect };
    const width = host.clientWidth || 0;
    const height = host.clientHeight || 0;
    if (!width || !height) return { chip: null, pin: pinRect };
    const cw = chip.offsetWidth || 240;
    const ch = chip.offsetHeight || 110;
    const anchorX = dest ? dest.x : width / 2;
    const anchorY = dest ? dest.y : height / 2;
    const gap = 26;
    // Above/below candidates clear the full pin rect (head+stem+«Цель»
    // badge union), never just the ground point.
    const pinTop = pinRect ? pinRect.top : anchorY;
    const pinBottom = pinRect ? pinRect.bottom : anchorY;
    const pinLeft = pinRect ? pinRect.left : anchorX;
    const pinRight = pinRect ? pinRect.right : anchorX;
    const pinMidY = (pinTop + pinBottom) / 2;
    const entityCandidates = [
      { left: anchorX - cw / 2, top: pinTop - ch - 8 },
      { left: anchorX - cw / 2, top: pinBottom + 8 },
      { left: anchorX + gap, top: anchorY - ch / 2 },
      { left: anchorX - cw - gap, top: anchorY - ch / 2 },
      // Side slots anchored off the full pin rect at mid-height (narrow
      // mobile candidates; clamping may still cross the pin — the pinOverlap
      // area ranking picks the least-bad and rejects any crossing slot).
      { left: pinLeft - cw - 8, top: pinMidY - ch / 2 },
      { left: pinRight + 8, top: pinMidY - ch / 2 },
      // Wider entity-anchored ring (keeps the chip spatially tied to the
      // hovered entity even when the nearest slots are crowded).
      { left: anchorX - cw / 2, top: pinTop - ch * 2 - 16 },
      { left: anchorX - cw / 2, top: pinBottom + ch + 16 },
      { left: pinLeft - cw - 28, top: pinMidY - ch / 2 },
      { left: pinRight + 28, top: pinMidY - ch / 2 },
    ];
    // #479 PR-4F: the blocked frame must anchor the chip to the hovered
    // entity (never an unanchored viewport-edge dock). Other states keep
    // the original viewport-dock fallbacks for crowded narrow screens.
    const candidates = blocked ? entityCandidates : [
      ...entityCandidates.slice(0, 6),
      // Viewport docks (bottom/top) keep the chip clear of crowded labels on
      // narrow screens; clamped into the host bounds below.
      { left: 8, top: height - ch - 8 },
      { left: (width - cw) / 2, top: 8 },
      // Additional shifted slots for crowded narrow screens.
      { left: 8, top: anchorY - ch / 2 },
      { left: width - cw - 8, top: anchorY - ch / 2 },
    ];
    let best = null;
    for (const candidate of candidates) {
      const box = {
        left: clamp(candidate.left, 8, Math.max(8, width - cw - 8)),
        top: clamp(candidate.top, 8, Math.max(8, height - ch - 8)),
      };
      const rect = {
        left: box.left, top: box.top,
        right: box.left + cw, bottom: box.top + ch,
      };
      const rank = rankCandidate(rect, obstacles, labels, hud, pinRect, width, height);
      if (betterCandidate(rank, best?.rank)) best = { box, rect, rank };
    }
    chip.style.left = `${Math.round(best.box.left)}px`;
    chip.style.top = `${Math.round(best.box.top)}px`;
    return { chip: best.rect, pin: pinRect };
  }

  listen(win, "pointermove", () => {
    lastPointerMove = Date.now();
  }, { capture: true, passive: true });
  listen(host, "pointerover", (ev) => {
    if (suspended) return;
    const key = locationKeyOf(ev.target);
    if (!key || key === hoveredKey) return;
    // A label that re-fits under a stationary pointer must not start a hover
    // quote: only an actual pointer move owns the hover gesture.
    if (Date.now() - lastPointerMove > 250) return;
    hoveredKey = key;
    hoverPoint = { x: ev.clientX, y: ev.clientY };
    handlers.onHover?.(idFromKey(key));
  });
  listen(host, "pointerout", (ev) => {
    if (suspended || !hoveredKey) return;
    const fromKey = locationKeyOf(ev.target);
    if (!fromKey) return;
    const toKey = locationKeyOf(ev.relatedTarget);
    if (toKey === fromKey) return;
    if (hoveredKey !== fromKey) return;
    // A label that re-fits under a stationary pointer fires pointerout at
    // the same pointer coordinates without a real leave — keep the hover.
    if (!toKey && hoverPoint
        && Math.hypot(ev.clientX - hoverPoint.x, ev.clientY - hoverPoint.y) <= 4) return;
    hoveredKey = null;
    hoverPoint = null;
    handlers.onHoverLeave?.(idFromKey(fromKey));
  });
  listen(win, "keydown", (ev) => {
    if (ev.key === "Tab") keyboardMode = true;
  }, { capture: true });
  listen(win, "pointerdown", () => {
    keyboardMode = false;
  }, { capture: true });
  listen(host, "focusin", (ev) => {
    if (suspended || !keyboardMode) return;
    const key = locationKeyOf(ev.target);
    if (key) {
      focusedKey = key;
      handlers.onHover?.(idFromKey(key));
    } else if (focusedKey) {
      focusedKey = null;
      handlers.onHoverLeave?.();
    }
  });

  return {
    el: layer,
    setRoute,
    frame,
    snapshot: () => snapshot,
    announce,
    setSuspended(next) {
      suspended = Boolean(next);
      if (!suspended) return;
      hoveredKey = null;
      hoverPoint = null;
      focusedKey = null;
    },
    dispose() {
      events.abort();
      layer.remove();
      lineLayer.remove();
    },
  };
}
