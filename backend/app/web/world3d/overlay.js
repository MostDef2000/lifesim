/* #479 PR-4C: overlay manager extracted from renderer.js.
   Owns the label/card/help DOM and the pure placement/ordering helpers.

   DOM (browser): the `.world3d-anchors` layer, interactive entity labels
   (buttons; deterministic tab order by entity id), the help dialog + its
   toggle button, and the 3D entity card (avatar/object/location outside the
   World POI-card flow). Pure helpers (Node-testable): entity key ordering,
   rectangle intersection and card side/dock placement.

   Input priority (see input.js + getInteractionFrame): modal > card > scene.
   Nothing here reads or injects HTML: textContent/createElement only. */

export const HELP_ROWS = Object.freeze([
  ["ЛКМ / касание, перетаскивание", "сдвиг камеры (панорама)"],
  ["ЛКМ, клик / касание", "выбрать место, персонажа или предмет"],
  ["ПКМ, перетаскивание", "поворот и наклон камеры"],
  ["Два пальца: щипок", "масштаб к середине жеста"],
  ["Два пальца: поворот", "поворот камеры вокруг цели"],
  ["ПКМ, клик или Esc", "отменить выбор (закрыть карточку)"],
  ["Колесо мыши", "масштаб к курсору"],
  ["Стрелки", "сдвиг камеры, когда сцена в фокусе"],
  ["+ / −", "масштаб с клавиатуры"],
  ["Tab, Enter или Пробел", "выбор с клавиатуры (без отправки действий)"],
  ["?", "эта справка; Esc или клик вне — закрыть"],
]);

const ENTITY_RANK = { location: 0, character: 1, object: 2, event: 3 };

/* Deterministic entity ordering: kind rank, then numeric id when both ids
   are numeric, else natural string order. Used for the overlay tab order. */
export function entityOrderKey(key) {
  const text = String(key ?? "");
  const cut = text.indexOf(":");
  const kind = cut >= 0 ? text.slice(0, cut) : "event";
  const rest = cut >= 0 ? text.slice(cut + 1) : text;
  return { rank: ENTITY_RANK[kind] ?? 9, rest, text };
}

export function compareEntityKeys(a, b) {
  const ka = entityOrderKey(a), kb = entityOrderKey(b);
  if (ka.rank !== kb.rank) return ka.rank - kb.rank;
  const na = /^\d+$/.test(ka.rest), nb = /^\d+$/.test(kb.rest);
  if (na && nb && Number(ka.rest) !== Number(kb.rest)) return Number(ka.rest) - Number(kb.rest);
  return ka.rest.localeCompare(kb.rest) || ka.text.localeCompare(kb.text);
}

function nodeEntityKey(node) {
  const d = node?.dataset;
  if (!d) return "";
  if (d.anchor) return d.anchor;
  if (d.entity) return d.entity;
  if (d.pin) return d.pin;
  if (d.locationId) return `event:${d.locationId}`;
  return "";
}

/* Stable sort by entity key; nodes without a key keep relative order at the
   tail (diagnostics/statics never enter the tab flow before entities). */
export function sortOverlayNodes(nodes) {
  return nodes
    .map((node, index) => ({ node, index, key: nodeEntityKey(node) }))
    .sort((a, b) => {
      if (a.key && b.key) return compareEntityKeys(a.key, b.key) || a.index - b.index;
      if (a.key) return -1;
      if (b.key) return 1;
      return a.index - b.index;
    })
    .map((entry) => entry.node);
}

export const intersects = (a, b) => Boolean(a && b)
  && a.left < b.right && a.right > b.left && a.top < b.bottom && a.bottom > b.top;

export function overlapArea(a, b) {
  if (!intersects(a, b)) return 0;
  return (Math.min(a.right, b.right) - Math.max(a.left, b.left))
    * (Math.min(a.bottom, b.bottom) - Math.max(a.top, b.top));
}

export function expandRect(rect, pad) {
  if (!rect) return null;
  return {
    left: rect.left - pad, right: rect.right + pad,
    top: rect.top - pad, bottom: rect.bottom + pad,
  };
}

const clamp = (n, low, high) => Math.max(low, Math.min(high, n));

function boxFromCenter(cx, cy, w, h) {
  return { left: cx - w / 2, right: cx + w / 2, top: cy - h / 2, bottom: cy + h / 2 };
}

function scoreCandidate(box, obstacles, viewport) {
  let overlap = 0;
  for (const rect of obstacles) overlap += overlapArea(box, rect);
  const clipped = box.left < 0 || box.top < 0
    || box.right > viewport.width || box.bottom > viewport.height;
  return overlap + (clipped ? viewport.width * viewport.height : 0);
}

/* Card placement: desktop picks the side of the anchor with the most free
   space (zero-overlap candidates first, avoiding hero + HUD + label rects
   and the selected entity's projected footprint); mobile uses a docked sheet
   spanning the viewport width, placed in the free band (preferring the
   bottom sheet) that avoids the same obstacles. If no desktop side is free,
   the docked fallback takes over instead of covering labels/footprints. */
export function chooseCardPlacement(input = {}) {
  const viewport = input.viewport || { width: 0, height: 0 };
  const card = input.cardSize || { width: 0, height: 0 };
  const margin = input.margin ?? 12;
  const gap = input.gap ?? 10;
  const obstacles = [
    ...(input.hudRects || []),
    ...(input.labelRects || []),
    ...(input.entityRects || []),
    ...(input.footprints || []),
    ...(input.heroRect ? [input.heroRect] : []),
  ].filter((r) => r && r.right > r.left && r.bottom > r.top)
    .map((r) => ({ left: r.left, right: r.right, top: r.top, bottom: r.bottom }));
  let anchor = input.anchorRect || boxFromCenter(
    (input.anchor && input.anchor.x) || viewport.width / 2,
    (input.anchor && input.anchor.y) || viewport.height / 2,
    input.anchorSize || 24, input.anchorSize || 24,
  );
  // Hero-adjacent character/object anchors (including the hero avatar
  // itself): the card anchors to the union with the hero projection so it
  // never covers the hero face/hands area.
  const heroRect = input.heroRect;
  if (heroRect && (input.anchorKind === "character" || input.anchorKind === "object")
      && intersects(expandRect(anchor, gap + 8), heroRect)) {
    anchor = {
      left: Math.min(anchor.left, heroRect.left),
      right: Math.max(anchor.right, heroRect.right),
      top: Math.min(anchor.top, heroRect.top),
      bottom: Math.max(anchor.bottom, heroRect.bottom),
    };
  }
  const mobile = input.mobile === true || viewport.width <= 720;

  const dockedSheet = () => {
    const width = Math.max(120, viewport.width - margin * 2);
    const h = Math.max(1, card.height || 1);
    const candidates = [];
    const bottomTop = viewport.height - margin - h;
    candidates.push({ top: bottomTop, side: "bottom" });
    for (const rect of obstacles) {
      candidates.push({ top: rect.bottom + gap, side: "top" });
      candidates.push({ top: rect.top - gap - h, side: "bottom" });
    }
    candidates.push({ top: margin, side: "top" });
    let best = null;
    candidates.forEach((c, i) => {
      const top = clamp(c.top, margin, Math.max(margin, viewport.height - h - margin));
      const box = { left: margin, right: margin + width, top, bottom: top + h };
      const score = scoreCandidate(box, obstacles, viewport);
      if (!best || score < best.score - 1e-6) best = { ...c, top, score, index: i };
    });
    const top = best ? best.top : margin;
    return {
      docked: true, side: best ? best.side : "bottom",
      left: margin, top, width,
      box: { left: margin, right: margin + width, top, bottom: top + h },
      overlaps: best ? best.score : 0,
    };
  };

  if (mobile) return dockedSheet();

  /* #479 PR-4F round 3: desktop fallback is COMPACT (max 420px), anchored
     bottom-right above the nav/HUD instead of a full-width sheet. */
  const dockedCompact = () => {
    const width = Math.min(420, Math.max(120, viewport.width - margin * 2));
    const h = Math.max(1, card.height || 1);
    const left = Math.max(margin, viewport.width - margin - width);
    const topCandidates = [
      viewport.height - margin - h,
      ...obstacles.filter((r) => r.bottom > viewport.height * 0.65)
        .map((r) => r.top - gap - h),
      margin,
    ];
    let best = null;
    topCandidates.forEach((raw, i) => {
      const top = clamp(raw, margin, Math.max(margin, viewport.height - h - margin));
      const box = { left, right: left + width, top, bottom: top + h };
      const score = scoreCandidate(box, obstacles, viewport);
      // Among equally clear slots prefer the lowest one (above the nav pill).
      if (!best || score < best.score - 1e-6
          || (Math.abs(score - best.score) <= 1e-6 && top > best.top)) {
        best = { top, score, box, index: i };
      }
    });
    return {
      docked: true, side: "bottom",
      left, top: best ? best.top : margin, width,
      box: best ? best.box : { left, right: left + width, top: margin, bottom: margin + h },
      overlaps: best ? best.score : 0,
    };
  };

  const w = Math.max(1, card.width || 1);
  const h = Math.max(1, card.height || 1);
  // Desktop side candidates start outside the union of the anchor and the
  // selected entity's projected footprint (never over the pier deck).
  let base = anchor;
  for (const rect of [...(input.entityRects || []), ...(input.footprints || [])]) {
    if (rect && rect.right > rect.left && rect.bottom > rect.top) {
      base = {
        left: Math.min(base.left, rect.left), right: Math.max(base.right, rect.right),
        top: Math.min(base.top, rect.top), bottom: Math.max(base.bottom, rect.bottom),
      };
    }
  }
  const cx = (base.left + base.right) / 2;
  const cy = (base.top + base.bottom) / 2;
  const heroCenter = input.heroRect
    ? { x: (input.heroRect.left + input.heroRect.right) / 2,
        y: (input.heroRect.top + input.heroRect.bottom) / 2 }
    : null;
  const sides = [
    { side: "right", axis: "y", left: base.right + gap, top: cy - h / 2 },
    { side: "left", axis: "y", left: base.left - gap - w, top: cy - h / 2 },
    { side: "bottom", axis: "x", left: cx - w / 2, top: base.bottom + gap },
    { side: "top", axis: "x", left: cx - w / 2, top: base.top - gap - h },
  ];
  const shifts = [0, -24, 24, -48, 48];
  let best = null;
  let index = 0;
  for (const side of sides) {
    for (const shift of shifts) {
      const leftRaw = side.left + (side.axis === "x" ? shift : 0);
      const topRaw = side.top + (side.axis === "y" ? shift : 0);
      const left = clamp(leftRaw, margin, Math.max(margin, viewport.width - w - margin));
      const top = clamp(topRaw, margin, Math.max(margin, viewport.height - h - margin));
      const box = { left, right: left + w, top, bottom: top + h };
      let score = scoreCandidate(box, obstacles, viewport);
      // Hero-adjacent character/object anchors prefer the side away from the
      // hero projection so the card never drifts over the face/hands area.
      if (heroCenter && (input.anchorKind === "character" || input.anchorKind === "object")) {
        const awayX = (box.left + box.right) / 2 - cx;
        const heroX = heroCenter.x - cx;
        if (awayX * heroX > 0) score += 0.25 * Math.min(w, h);
      }
      if (!best || score < best.score - 1e-6) {
        best = { side: side.side, left, top, score, index, box };
      }
      index += 1;
    }
  }
  // No free anchored side: fall back to the compact desktop dock.
  if (!best || best.score > 1e-6) return dockedCompact();
  return {
    docked: false, side: best.side,
    left: best.left, top: best.top,
    box: best.box, overlaps: best.score,
  };
}

export function createOverlay(host, handlers = {}) {
  const doc = host.ownerDocument || document;
  const events = new AbortController();
  const listen = (node, type, fn, options) =>
    node.addEventListener(type, fn, { ...options, signal: events.signal });

  const layer = doc.createElement("div");
  layer.className = "world3d-anchors";
  host.append(layer);

  const helpBtn = doc.createElement("button");
  helpBtn.type = "button";
  helpBtn.className = "world3d-help-btn";
  helpBtn.textContent = "?";
  helpBtn.setAttribute("aria-label", "Справка по управлению");
  helpBtn.setAttribute("aria-expanded", "false");
  helpBtn.setAttribute("aria-controls", "world3d-help-panel");

  const helpPanel = doc.createElement("section");
  helpPanel.className = "world3d-help";
  helpPanel.id = "world3d-help-panel";
  helpPanel.hidden = true;
  helpPanel.setAttribute("role", "dialog");
  helpPanel.setAttribute("aria-label", "Управление 3D-картой");
  const helpTitle = doc.createElement("h2");
  helpTitle.textContent = "Управление 3D-картой";
  const helpList = doc.createElement("ul");
  for (const [gesture, meaning] of HELP_ROWS) {
    const li = doc.createElement("li");
    const strong = doc.createElement("b");
    strong.textContent = gesture;
    li.append(strong, doc.createTextNode(` — ${meaning}`));
    helpList.append(li);
  }
  helpPanel.append(helpTitle, helpList);
  host.append(helpBtn, helpPanel);

  let helpOpen = false;
  let card = null;
  let selectedKey = null;
  /* R5 (#503): while the scene is suspended every overlay dispatch boundary
     is gated; the DOM nodes stay mounted for a clean resume. */
  let suspended = false;

  function setHelp(next) {
    helpOpen = Boolean(next);
    helpPanel.hidden = !helpOpen;
    helpBtn.setAttribute("aria-expanded", helpOpen ? "true" : "false");
    helpBtn.classList.toggle("active", helpOpen);
  }

  listen(helpBtn, "click", (ev) => {
    ev.stopPropagation();
    if (suspended) return;
    setHelp(!helpOpen);
  });
  // Outside click closes the help dialog (modal priority in input.js).
  listen(doc, "pointerdown", (ev) => {
    if (suspended || !helpOpen) return;
    const target = ev.target;
    if (target === helpBtn || helpBtn.contains?.(target)) return;
    if (helpPanel.contains?.(target)) return;
    setHelp(false);
  }, { capture: true });

  listen(layer, "click", (ev) => {
    if (suspended) return;
    const node = ev.target?.closest?.(".world3d-anchor, .world3d-object-focus");
    if (!node || node.hidden) return;
    const key = node.dataset.anchor || node.dataset.entity;
    if (key) handlers.onSelectEntity?.(key);
  });

  function createLabel(key, text, kind = "location") {
    const node = doc.createElement("button");
    node.type = "button";
    node.className = `world3d-anchor world3d-${kind}`;
    node.dataset.anchor = key;
    node.textContent = text;
    const role = kind === "location" ? "Место" : kind === "character" ? "Персонаж" : "Житель";
    node.setAttribute("aria-label", `${role}: ${text}`);
    node.hidden = true;
    return node;
  }

  function createObjectFocus(key, name) {
    const node = doc.createElement("button");
    node.type = "button";
    node.className = "world3d-object-focus";
    node.dataset.entity = key;
    node.textContent = name || key;
    node.setAttribute("aria-label", `Предмет: ${name || key}`);
    return node;
  }

  function sync(nodes) {
    layer.replaceChildren(...sortOverlayNodes((nodes || []).filter(Boolean)));
  }

  function hideCard() {
    if (card) card.remove();
    card = null;
    selectedKey = null;
  }

  function showCard(spec) {
    hideCard();
    const node = doc.createElement("div");
    node.className = "world3d-card";
    node.setAttribute("role", "group");
    node.setAttribute("aria-label", `${spec.title} — карточка объекта`);
    node.dataset.entity = spec.key || "";
    const head = doc.createElement("div");
    head.className = "world3d-card-head";
    const title = doc.createElement("h3");
    title.className = "world3d-card-title";
    title.textContent = spec.title;
    const close = doc.createElement("button");
    close.type = "button";
    close.className = "world3d-card-close";
    close.setAttribute("aria-label", "Закрыть");
    close.textContent = "×";
    listen(close, "click", () => {
      if (suspended) return;
      hideCard();
      handlers.onCloseCard?.();
    });
    head.append(title, close);
    node.append(head);
    if (spec.subtitle) {
      const sub = doc.createElement("div");
      sub.className = "world3d-card-sub";
      sub.textContent = spec.subtitle;
      node.append(sub);
    }
    const actions = doc.createElement("div");
    actions.className = "world3d-card-actions";
    if (spec.locationId !== null && spec.locationId !== undefined) {
      const link = doc.createElement("a");
      link.className = "world3d-card-btn";
      link.href = `#/location/${spec.locationId}`;
      link.textContent = spec.here ? "Войти в место" : "Посмотреть место";
      actions.append(link);
      if (!spec.here) {
        const go = doc.createElement("button");
        go.type = "button";
        go.className = "world3d-card-btn world3d-card-go";
        go.textContent = "Пойти сюда";
        listen(go, "click", () => {
          if (suspended) return;
          handlers.onMoveLocation?.(spec.locationId);
        });
        actions.append(go);
      }
    }
    if (actions.childNodes.length) node.append(actions);
    if (spec.actionSlot) {
      const slot = doc.createElement("div");
      slot.className = "world3d-card-slot";
      listen(slot, "click", event => {
        if (suspended) return;
        const action = event.target.closest("[data-entity-action]");
        if (action && slot.contains(action)) {
          handlers.onEntityAction?.(spec.entity, action.dataset.entityAction);
        }
      });
      node.append(slot);
    }
    host.append(node);
    card = node;
    selectedKey = spec.key || null;
    return node;
  }

  /* #490 D3: in-place card refresh — title/subtitle text only; the action
     slot and its buttons are preserved (never rebuilt on snapshot change). */
  function updateCard(spec = {}) {
    if (!card) return null;
    const title = card.querySelector(".world3d-card-title");
    if (title && spec.title != null) title.textContent = spec.title;
    let sub = card.querySelector(".world3d-card-sub");
    if (spec.subtitle != null) {
      if (!sub && spec.subtitle) {
        sub = doc.createElement("div");
        sub.className = "world3d-card-sub";
        const head = card.querySelector(".world3d-card-head");
        if (head) head.after(sub); else card.prepend(sub);
      }
      if (sub) sub.textContent = spec.subtitle;
    }
    if (spec.key != null) {
      card.dataset.entity = spec.key || "";
      selectedKey = spec.key || null;
    }
    return card;
  }

  function placeCard(node, input) {
    if (!node) return null;
    const placement = chooseCardPlacement(input);
    node.classList.add("world3d-card-placed");
    node.classList.toggle("world3d-card-docked", placement.docked);
    node.dataset.dock = placement.side;
    node.style.position = "absolute";
    node.style.left = `${Math.round(placement.left)}px`;
    node.style.top = `${Math.round(placement.top)}px`;
    node.style.right = "auto";
    node.style.bottom = "auto";
    if (placement.docked) node.style.width = `${Math.round(placement.width)}px`;
    else node.style.width = "";
    return placement;
  }

  return {
    el: layer,
    helpButton: helpBtn,
    helpPanel,
    createLabel,
    createObjectFocus,
    sync,
    showCard,
    hideCard,
    updateCard,
    placeCard,
    getCard: () => card,
    getCardKey: () => selectedKey,
    setCardKey(key) { selectedKey = key; },
    setSuspended(next) { suspended = Boolean(next); },
    isHelpOpen: () => helpOpen,
    openHelp() { setHelp(true); },
    closeHelp() { setHelp(false); },
    toggleHelp() { setHelp(!helpOpen); },
    dispose() {
      events.abort();
      layer.remove();
      helpBtn.remove();
      helpPanel.remove();
      if (card) card.remove();
      card = null;
    },
  };
}
