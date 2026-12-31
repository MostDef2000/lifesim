/* #479 PR-4C: input controller extracted from renderer.js.
   Gesture arbitration lives here so renderer/runtime stay thin.

   Input priority: MODAL > CARD > SCENE.
     - modal: the help dialog (and, later, a conversation overlay) owns
       keyboard/pointer capture; scene gestures are suppressed.
     - card: an open entity/POI card owns Enter/Space/Escape on its controls;
       scene pan/rotate/zoom still work around it (pointerdown on the card
       never starts a drag).
     - scene: LMB / one-finger drag pan, RMB drag rotate, wheel zoom-to-cursor,
       two-finger pinch zoom + twist yaw, keyboard pan/zoom, LMB click / tap
       pick, RMB click cancel.
   Lens bridge (#491, wired in PR-4F): a zoom-in wheel that cannot move the
   camera at the near limit requests the lens at the pointer point
   (handlers.lensWheel); getInteractionFrame().wheel reports the bridge and
   the current lens open state. */

export const INPUT_PRIORITY = Object.freeze(["modal", "card", "scene"]);
const DRAG_THRESHOLD = 5;
const KEY_PAN = 40;
const PINCH_EPS = 0.002;
const ANGLE_EPS = 0.002;

export function createInputController({
  host, getCanvas, overlay, handlers, isCardOpen,
}) {
  const doc = host.ownerDocument || document;
  const win = doc.defaultView;
  const events = new AbortController();
  const listen = (node, type, fn, options) =>
    node.addEventListener(type, fn, { ...options, signal: events.signal });
  let drag = null;
  let multi = null;
  const pointers = new Map();
  let suppressClick = false;
  /* R5 (#503): scene suspension gates every dispatch boundary and releases
     any in-flight gesture state; listeners stay registered (re-enabled on
     resume) so the scene lifecycle keeps the same registrations. */
  let enabled = true;

  /* #491 D1: lens-mode canvas gestures. While the lens is open, LMB/touch
     drags select (never pan/quote/card/movement) and RMB is consumed as a
     full gesture resolved on pointer-up. */
  let lensDrag = null;
  let lensOutline = null;
  const lensOpen = () => Boolean(handlers.isLensOpen?.());
  function clearLensOutline() {
    lensOutline?.remove();
    lensOutline = null;
  }
  function cancelLensDrag() {
    if (lensDrag) {
      const canvas = getCanvas();
      if (canvas?.hasPointerCapture?.(lensDrag.id)) {
        try { canvas.releasePointerCapture(lensDrag.id); } catch { /* synthetic pointer */ }
      }
    }
    lensDrag = null;
    clearLensOutline();
  }
  function drawLensOutline(x0, y0, x1, y1) {
    if (!lensOutline) {
      lensOutline = doc.createElement("div");
      lensOutline.className = "world3d-lens-rect";
      lensOutline.setAttribute("aria-hidden", "true");
      host.append(lensOutline);
    }
    const r = host.getBoundingClientRect();
    Object.assign(lensOutline.style, {
      left: `${Math.min(x0, x1) - r.left}px`, top: `${Math.min(y0, y1) - r.top}px`,
      width: `${Math.abs(x1 - x0)}px`, height: `${Math.abs(y1 - y0)}px`,
    });
  }

  const modalOpen = () => Boolean(overlay?.isHelpOpen?.());
  const cardOpen = () => Boolean(isCardOpen?.() || overlay?.getCard?.());

  function onKeyDown(ev) {
    if (!enabled) return;
    if (ev.target !== getCanvas()) return;
    if (modalOpen()) return;
    const arrows = {
      ArrowLeft: [KEY_PAN, 0], ArrowRight: [-KEY_PAN, 0],
      ArrowUp: [0, KEY_PAN], ArrowDown: [0, -KEY_PAN],
    };
    const offset = arrows[ev.key];
    if (offset) {
      handlers.keyPan?.(offset[0], offset[1]);
    } else if (ev.key === "+" || ev.key === "=" || ev.key === "-" || ev.key === "_") {
      const zoomIn = ev.key === "+" || ev.key === "=";
      handlers.keyZoom?.(zoomIn ? 0.85 : 1 / 0.85);
    } else return;
    ev.preventDefault();
  }

  function onGlobalKey(ev) {
    if (!enabled) return;
    const target = ev.target;
    const tag = target?.tagName;
    const typing = tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT"
      || target?.isContentEditable === true;
    if (ev.key === "Escape") {
      // Modal first: Escape closes the help dialog and never reaches the
      // scene or the app's card/navigation handler while modal is open.
      if (modalOpen()) {
        overlay.closeHelp();
        ev.preventDefault();
        ev.stopImmediatePropagation();
        return;
      }
      if (lensOpen()) {
        // #491: Esc cancels an active rect first, then closes the lens.
        // With no rect active the historical scene cancel (POI card /
        // route fix) still runs alongside the lens close.
        if (lensDrag) {
          cancelLensDrag();
        } else {
          handlers.lensCancel?.("esc");
          handlers.cancelContext?.();
        }
        ev.preventDefault();
        ev.stopImmediatePropagation();
        return;
      }
      handlers.cancelContext?.();
      return;
    }
    if (typing) return;
    if (ev.key === "?" || ev.key === "h" || ev.key === "H"
      || (ev.shiftKey && ev.key === "/")) {
      if (!overlay?.toggleHelp) return;
      overlay.toggleHelp();
      ev.preventDefault();
    }
  }

  function allowedTarget(target, canvas) {
    if (target === canvas) return true;
    if (target?.closest?.(".world3d-card, .world3d-help, .world3d-help-btn, .world3d-diag")) {
      return false;
    }
    return Boolean(target?.closest?.(
      ".world3d-anchor, .world3d-event-marker, .world3d-object-focus"));
  }

  function beginMulti() {
    const entries = [...pointers.entries()].slice(0, 2);
    if (entries.length < 2) return;
    const [[idA, a], [idB, b]] = entries;
    multi = {
      ids: [idA, idB],
      dist: Math.hypot(a.x - b.x, a.y - b.y),
      angle: Math.atan2(b.y - a.y, b.x - a.x),
    };
    drag = null;
    cancelLensDrag();
  }

  function onPointerDown(ev) {
    if (!enabled || modalOpen()) return;
    const canvas = getCanvas();
    if (!canvas) return;
    const touch = ev.pointerType === "touch";
    if (!touch && ev.button !== 0 && ev.button !== 2) return;
    if (!allowedTarget(ev.target, canvas)) return;
    pointers.set(ev.pointerId, { x: ev.clientX, y: ev.clientY, touch });
    if (pointers.size >= 2) {
      // Second finger: pinch/zoom + twist replace the single-pointer drag
      // and suppress any click on release.
      suppressClick = true;
      if (!multi) beginMulti();
      return;
    }
    // #491 MAJOR-1: label/focus hits are lens selections too — consume
    // before card/pan routing, never fall through to entity selection.
    const lensTarget = ev.target === canvas || Boolean(ev.target?.closest?.(
      ".world3d-anchor, .world3d-event-marker, .world3d-object-focus"));
    if (lensOpen() && lensTarget) {
      if (lensDrag) return;
      suppressClick = false;
      lensDrag = {
        id: ev.pointerId, button: ev.button ?? 0, touch,
        startX: ev.clientX, startY: ev.clientY, moved: false,
        guard: handlers.lensGuard?.() || null,
      };
      try { canvas.setPointerCapture?.(ev.pointerId); } catch { /* synthetic pointer */ }
      return;
    }
    if (drag) return;
    suppressClick = false;
    drag = {
      id: ev.pointerId, button: ev.button ?? 0, touch, tap: touch,
      x: ev.clientX, y: ev.clientY, moved: false,
    };
  }

  function moveMulti(ev) {
    if (multi.ids[0] !== ev.pointerId && multi.ids[1] !== ev.pointerId) return;
    const a = pointers.get(multi.ids[0]);
    const b = pointers.get(multi.ids[1]);
    if (!a || !b) return;
    const dist = Math.hypot(a.x - b.x, a.y - b.y);
    const angle = Math.atan2(b.y - a.y, b.x - a.x);
    const midX = (a.x + b.x) / 2, midY = (a.y + b.y) / 2;
    if (dist > 0 && multi.dist > 0) {
      // Pinch out (distance grows) zooms IN: ratio = previous/current distance.
      const ratio = multi.dist / dist;
      if (Math.abs(ratio - 1) > PINCH_EPS) handlers.zoomAt?.(ratio, midX, midY);
    }
    let delta = angle - multi.angle;
    while (delta > Math.PI) delta -= Math.PI * 2;
    while (delta < -Math.PI) delta += Math.PI * 2;
    if (Math.abs(delta) > ANGLE_EPS) handlers.rotate?.(-delta / 0.008, 0);
    multi.dist = dist;
    multi.angle = angle;
    suppressClick = true;
  }

  function onPointerMove(ev) {
    if (!enabled) return;
    if (pointers.has(ev.pointerId)) {
      pointers.set(ev.pointerId, {
        x: ev.clientX, y: ev.clientY,
        touch: pointers.get(ev.pointerId)?.touch ?? ev.pointerType === "touch",
      });
    }
    if (multi) {
      moveMulti(ev);
      return;
    }
    if (lensDrag?.id === ev.pointerId) {
      if (!lensDrag.moved
        && Math.hypot(ev.clientX - lensDrag.startX, ev.clientY - lensDrag.startY) >= DRAG_THRESHOLD) {
        lensDrag.moved = true;
      }
      if (lensDrag.moved && lensDrag.button !== 2) {
        drawLensOutline(lensDrag.startX, lensDrag.startY, ev.clientX, ev.clientY);
      }
      return;
    }
    if (drag?.id !== ev.pointerId) return;
    const canvas = getCanvas();
    const dx = ev.clientX - drag.x, dy = ev.clientY - drag.y;
    if (!drag.moved && Math.hypot(dx, dy) < DRAG_THRESHOLD) return;
    if (!drag.moved) {
      try { canvas?.setPointerCapture?.(ev.pointerId); } catch { /* synthetic pointer */ }
    }
    drag.moved = true;
    if (drag.button === 0) {
      const from = handlers.screenToGround?.(drag.x, drag.y);
      const to = handlers.screenToGround?.(ev.clientX, ev.clientY);
      if (from && to) handlers.panGround?.(from, to);
    } else {
      handlers.rotate?.(dx, dy);
    }
    drag.x = ev.clientX;
    drag.y = ev.clientY;
  }

  function endDrag(ev) {
    if (!enabled) return;
    if (multi) {
      if (!multi.ids.includes(ev.pointerId)) {
        // A third / untracked pointer ending during a pinch: drop only that
        // id and keep the two-finger gesture alive.
        pointers.delete(ev.pointerId);
        return;
      }
      multi.ids = multi.ids.filter((id) => id !== ev.pointerId);
      pointers.delete(ev.pointerId);
      suppressClick = true;
      if (!multi.ids.length) {
        multi = null;
        drag = null;
        return;
      }
      // One finger lifted mid-gesture: the remaining finger continues as a
      // single-pointer drag from its current position (no tap selection
      // after a pinch; the movement threshold applies anew).
      const remainingId = multi.ids[0];
      const remaining = pointers.get(remainingId);
      multi = null;
      drag = remaining ? {
        id: remainingId, button: 0, touch: remaining.touch ?? true,
        tap: false, x: remaining.x, y: remaining.y, moved: false,
      } : null;
      return;
    }
    if (lensDrag?.id === ev.pointerId) {
      const finishedLens = lensDrag;
      pointers.delete(ev.pointerId);
      cancelLensDrag();
      suppressClick = true;
      if (ev.type !== "pointerup") return;
      if (finishedLens.button === 2) {
        // RMB consumed as a full gesture on pointer-up (not contextmenu).
        handlers.lensCancel?.("rmb");
        return;
      }
      const guard = handlers.lensGuard?.() || null;
      if (finishedLens.guard && guard
        && finishedLens.guard.cameraVersion !== guard.cameraVersion) {
        return; // pose changed mid-gesture: cancel, no selection
      }
      handlers.lensSelection?.(
        { x: finishedLens.startX, y: finishedLens.startY },
        { x: ev.clientX, y: ev.clientY });
      return;
    }
    if (drag?.id !== ev.pointerId) {
      pointers.delete(ev.pointerId);
      return;
    }
    const finished = drag;
    pointers.delete(ev.pointerId);
    suppressClick = finished.moved;
    drag = null;
    if (ev.type !== "pointerup") return;
    if (finished.touch && finished.tap && !finished.moved) {
      // Touch tap = select (synthetic click after the tap is consumed).
      const key = handlers.pickEntity?.(ev.clientX, ev.clientY);
      if (key) {
        handlers.onPickEntity?.(key, ev.clientX, ev.clientY);
        suppressClick = true;
      }
      return;
    }
    // RMB click (no movement) cancels the current context:
    // close overlay card -> deselect -> clear any route-fix state.
    if (finished.button === 2 && !finished.moved) handlers.cancelContext?.();
  }

  function onClickCapture(ev) {
    if (!enabled) return;
    if (suppressClick && ev.detail) {
      suppressClick = false;
      ev.stopPropagation();
      ev.preventDefault();
      return;
    }
    if (ev.target !== getCanvas()) return;
    if (modalOpen()) return;
    if (lensOpen() && (ev.target === getCanvas() || ev.target?.closest?.(
      ".world3d-anchor, .world3d-event-marker, .world3d-object-focus"))) {
      // MAJOR-1: label/focus clicks must not reach the entity card.
      ev.preventDefault();
      ev.stopPropagation();
      return;
    }
    const key = handlers.pickEntity?.(ev.clientX, ev.clientY);
    if (key) handlers.onPickEntity?.(key, ev.clientX, ev.clientY);
    else handlers.onCanvasMiss?.(ev.clientX, ev.clientY);
  }

  function onContextMenu(ev) {
    if (!enabled) return;
    if (ev.target === getCanvas() || ev.target?.closest?.(
      ".world3d-anchor, .world3d-object-focus, .world3d-card")) ev.preventDefault();
  }

  function onWheel(ev) {
    if (!enabled) return;
    if (ev.target !== getCanvas() || modalOpen()) return;
    ev.preventDefault();
    const canvas = getCanvas();
    const height = canvas ? canvas.height : 0;
    const pixels = ev.deltaY * (ev.deltaMode === 1 ? 16 : ev.deltaMode === 2 ? height : 1);
    const factor = Math.exp(Math.max(-0.6, Math.min(0.6, pixels * 0.0015)));
    const atLimit = handlers.atDistanceLimit?.() === true;
    const changed = handlers.zoomAt?.(factor, ev.clientX, ev.clientY);
    // #479 PR-4F lens bridge: further zoom-in at the near limit opens the
    // lens through the runtime bridge (raycast at the pointer).
    if (factor < 1 && changed === false && atLimit) {
      handlers.lensWheel?.(ev.clientX, ev.clientY);
    }
  }

  listen(host, "keydown", onKeyDown);
  listen(win, "keydown", onGlobalKey, { capture: true });
  listen(host, "pointerdown", onPointerDown);
  listen(win, "pointermove", onPointerMove);
  for (const type of ["pointerup", "pointercancel", "lostpointercapture"]) {
    listen(win, type, endDrag);
  }
  listen(host, "click", onClickCapture, { capture: true });
  listen(host, "contextmenu", onContextMenu);
  listen(host, "wheel", onWheel, { passive: false });

  /* Release any active gesture (pointer capture, drag, multi-touch and
     click suppression) without removing listeners. Resuming re-enables the
     same registrations; nothing remembered from the suspended gesture fires. */
  function setEnabled(next) {
    enabled = Boolean(next);
    if (enabled) return;
    cancelLensDrag();
    const canvas = getCanvas();
    if (drag && canvas?.hasPointerCapture?.(drag.id)) {
      try { canvas.releasePointerCapture(drag.id); } catch { /* synthetic pointer */ }
    }
    drag = null;
    multi = null;
    pointers.clear();
    suppressClick = false;
  }

  return {
    setEnabled,
    suspend() { setEnabled(false); },
    resume() { setEnabled(true); },
    dispose() {
      setEnabled(false);
      events.abort();
    },
    isDragging: () => Boolean(drag),
    cancelLensDrag,
    isLensDragging: () => Boolean(lensDrag),
    /* Input arbitration (#491): who owns input and the lens wheel bridge. */
    getInteractionFrame() {
      const modal = modalOpen();
      const card = cardOpen();
      return {
        priority: modal ? "modal" : card ? "card" : "scene",
        order: [...INPUT_PRIORITY],
        modal, card, scene: !modal,
        pointers: pointers.size, multi: Boolean(multi),
        wheel: {
          lensOpen: Boolean(handlers.isLensOpen?.()),
          lensHook: "bridge",
        },
      };
    },
  };
}
