import { emitEntityAction, emitEntitySelected, ensureHooks, entityHookPayload } from "./bridge.js";
import { backendLabelFor, createDiagnosticsPanel } from "./diagnostics.js";
import { createEntityRegistry, eventMarkers } from "./entities.js";
import { layoutPosition } from "./layout.js";
import { createLod } from "./lod.js";
import { createRenderer } from "./renderer.js";
import { createRouteController } from "./route-controller.js";
import { createRouteView } from "./route-overlay.js";
import { heroPose } from "./terrain.js";

export function mount(host, options = {}) {
  const doc = host.ownerDocument;
  const win = doc.defaultView;
  ensureHooks(win);
  let disposed = false, initialized = false, raf = null, frameCount = 0;
  let suspended = false;
  /* R5 (#503): session-local applied-snapshot sequence. This is NOT a server
     concurrency token — it merely counts snapshots applied to this scene so a
     Pick can name the snapshot generation it was resolved against. */
  let snapshotSeq = 0;
  let width = 0, height = 0, pixelRatio = 0;
  let backendLabel = "", frameData = {};
  let view = "world", context = {};
  let selfLocationId = null;
  const events = new AbortController();
  let routeController = null;
  const stage = createRenderer(host, {
    onSelectEntity: selectEntity,
    onMoveLocation: (locationId) => options.onMoveLocation?.(locationId),
    onCancelContext: cancelContext,
    onFailure: fail,
    onBackgroundClick: () => routeController?.backgroundClick(),
    // R5 (#503): lens requests carry the resolved Pick (copied world point,
    // viewport bounds, session worldVersion) so the app never measures the
    // canvas itself.
    onLensRequest: (frame, point) => options.onLensRequest?.(
      frame, entityHookPayload(stage.entityData(frame.hit?.entityId)), point,
      makePick(point?.x, point?.y),
      geometryForHit(frame.hit?.point, frame.hit?.entityId)),
    // #491: canvas lens selections arrive fully captured (hit + crop in
    // one rendered frame); the runtime only enriches anchor geometry.
    onLensSelection: (start, end) => {
      const selection = captureLensSelection(start, end);
      if (selection) options.onLensSelection?.(selection);
    },
    onLensCancel: (source) => options.onLensCancel?.(source),
    onPicked: (key, x, y) => {
      const pick = makePick(x, y);
      if (pick) options.onPick?.(pick);
    },
    isLensOpen: options.isLensOpen,
    onEntityAction: (entity, action) => emitEntityAction(win, entity, action),
  });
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
  // R5 (#503): observer/window callbacks always pass numeric host dimensions,
  // never the entries array or the event object.
  const observer = new win.ResizeObserver(() => resizeTo(host.clientWidth, host.clientHeight));
  const registry = createEntityRegistry();
  const lod = createLod();
  let lastLocations = [];
  const objectCache = new Map(); // location id -> { signature, list }
  // #479 PR-4E: per-frame hero interpolation between polls. The authoritative
  // snapshot timestamp + wall-clock elapsed × time_scale advances the hero
  // along the active MOVE path, capped by the task's ends_at.
  let lastSelf = null;
  let lastOwnTasks = null;
  let lastMoveTask = null;
  let lastTaskPath = null;
  let lastWorld = { ts: null, scale: 1, paused: false, wall: 0 };
  const nowMs = () => (win.performance && typeof win.performance.now === "function"
    ? win.performance.now() : Date.now());

  /* #479 PR-4E: route interaction. The DOM overlay projects the quote path
     each frame; the controller owns the state machine and backend effects.
     The DOM Living Map never mounts this runtime or sees its route writes. */
  const routeView = createRouteView(host, {
    onHover: (locationId) => routeController?.hoverLocation(locationId),
    onHoverLeave: () => routeController?.hoverLeave(),
    onConfirm: () => routeController?.confirm(),
    onStop: () => routeController?.stop(),
    onCancel: () => routeController?.cancel(),
    onPinActivate: (locationId) => routeController?.activateLocation(locationId),
    projectGround: (x, z) => (disposed ? null : stage.projectTerrain(x, z)),
    projectLocation: (id) => (disposed ? null : stage.projectEntity(`location:${id}`)),
  });

  const ROUTE_DENSIFY_STEP = 1;

  /* Densify the quote waypoints into ~1 terrain unit samples so the polyline
     hugs the terrain heightfield instead of cutting straight through hills. */
  function densifyRoute(points) {
    if (!points || points.length < 2) return points ? points.slice() : [];
    const out = [];
    for (let i = 1; i < points.length; i += 1) {
      const from = points[i - 1];
      const to = points[i];
      const distance = Math.hypot(to.x - from.x, to.z - from.z);
      const steps = Math.max(1, Math.ceil(distance / ROUTE_DENSIFY_STEP));
      for (let step = 0; step < steps; step += 1) {
        const t = step / steps;
        out.push({ x: from.x + (to.x - from.x) * t, z: from.z + (to.z - from.z) * t });
      }
    }
    out.push({ x: points[points.length - 1].x, z: points[points.length - 1].z });
    return out;
  }

  /* Route line path source (round 3): the quote path is shown while
     previewing/fixing; once the move is confirmed and running, the server
     task's authoritative parameters.path wins (the hero interpolates along
     the same task path in updateHeroProgress). */
  function routeDisplayPath(snapshot) {
    const quotePath = Array.isArray(snapshot.path) ? snapshot.path : [];
    if (["moving", "stopping", "stopped", "arrived"].includes(snapshot.state)) {
      const active = Array.isArray(lastOwnTasks?.active)
        ? lastOwnTasks.active.find((t) => t.task_type === "MOVE") : null;
      const taskPath = active?.parameters?.path;
      if (Array.isArray(taskPath) && taskPath.length) return taskPath;
      // Keep the last observed task path across a transient poll omission.
      if (lastTaskPath) return lastTaskPath;
    }
    return quotePath;
  }

  function routeGeometry(snapshot) {
    const points = [];
    for (const id of routeDisplayPath(snapshot)) {
      const loc = lastLocations.find((l) => String(l.id) === String(id));
      const pos = loc ? layoutPosition(loc) : null;
      if (pos) points.push(pos);
    }
    let destination = null;
    if (snapshot.destinationId !== null && snapshot.destinationId !== undefined) {
      const loc = lastLocations.find((l) => String(l.id) === String(snapshot.destinationId));
      destination = loc ? layoutPosition(loc) : null;
    }
    return { pathPoints: densifyRoute(points), destination };
  }

  function syncRouteView(snapshot) {
    if (disposed) return;
    // A fresh preview (not a reroute over an active move) drops the previous
    // task's waypoints; moving states keep the authoritative task path.
    if (!snapshot.inMotion && ["idle", "hovering", "quoted", "fixed", "unavailable",
      "submitting", "arrived", "stopped"].includes(snapshot.state)) {
      lastTaskPath = null;
    }
    routeView.setRoute(snapshot, routeGeometry(snapshot));
  }

  /* R5 (#503) intent boundary: one callback owns every backend effect unless
     a caller injects the legacy travel adapter — never both paths firing. */
  const routeIntent = typeof options.onRouteIntent === "function"
    ? options.onRouteIntent : null;
  const routeTravel = routeIntent ? null : (options.travel || {});
  const routeUnavailable = (detail) => Promise.reject(Object.assign(new Error(detail),
    { status: 0, detail }));
  routeController = createRouteController({
    requestQuote: (locationId) => routeIntent
      ? routeIntent({ type: "quote", locationId })
      : (routeTravel.quote ? routeTravel.quote(locationId)
        : routeUnavailable("quote unavailable")),
    confirmMove: (spec) => routeIntent
      ? routeIntent({ type: "confirm", locationId: spec.locationId,
        quoteContext: spec.quoteContext })
      : (routeTravel.confirm ? routeTravel.confirm(spec)
        : routeUnavailable("confirm unavailable")),
    requestReroute: (spec) => routeIntent
      ? routeIntent({ type: "reroute", locationId: spec.locationId,
        quoteContext: spec.quoteContext })
      : (routeTravel.reroute ? routeTravel.reroute(spec)
        : routeUnavailable("reroute unavailable")),
    requestStop: () => routeIntent
      ? routeIntent({ type: "stop" })
      : (routeTravel.stop ? routeTravel.stop()
        : routeUnavailable("stop unavailable")),
    debounceMs: 250,
    onChange: syncRouteView,
    onToast: (message, warn) => options.onRouteToast?.(message, warn),
    onArrived: (destinationId) => options.onRouteArrived?.(destinationId),
  });

  /* Cache per location + appearance versions: unchanged lists are skipped;
     object entities keep stable visual_instance_id keys. */
  function mergeObjects(incoming) {
    if (!incoming) return;
    const entries = incoming instanceof Map ? [...incoming.entries()] : Object.entries(incoming);
    for (const [id, list] of entries) {
      if (!Array.isArray(list)) continue;
      // #489 D11: the transfer-crate voyage (day/version/phase/holder)
      // joins the signature so a phase change always re-reconciles the
      // one stable mesh (deck -> carrier -> roof).
      const signature = list.map((o) =>
        `${o.id}:${o.visual_instance_id ?? ""}:${o.appearance_version ?? 1}`
        + `:${o.offer_crate?.day ?? ""}:${o.offer_crate?.version ?? ""}`
        + `:${o.offer_crate?.phase ?? ""}:${o.offer_crate?.holder_id ?? ""}`).join("|");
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

  /* #489 D11: ONE stable crate mesh moves deck -> actual carrier anchor
     -> roof anchor. The registry keeps the crate at its pier frontage
     slot; runtime post-processes ops only (R5 lifecycle untouched):
     carrying attaches to the holder entity (hero pose when the holder is
     self; roster lag keeps the deck slot but the confirmed carrying
     status still forces an update), roof settles at the location anchor.
     A phase change with no registry op synthesizes one update op. */
  const lastCratePlacement = new Map(); // visual_instance_id -> phase
  function adjustCrateOps(ops, entities, hero) {
    const crates = new Map();
    for (const { list } of objectCache.values()) {
      for (const o of list || []) {
        if (o && o.offer_crate && o.visual_instance_id) {
          crates.set(String(o.visual_instance_id), o.offer_crate);
        }
      }
    }
    if (!crates.size) return;
    const byKey = new Map((entities || []).map((e) => [e.key, e]));
    const opKeys = new Set(ops.map((op) => op.key));
    for (const [visual, crate] of crates) {
      const key = `object:${visual}`;
      const entity = byKey.get(key);
      if (!entity) continue;
      let x = entity.data.x, z = entity.data.z;
      if (crate.phase === "carrying") {
        const holderKey = `character:${crate.holder_id}`;
        const holder = crate.holder_id != null
          && hero && String(hero.id) === String(crate.holder_id)
          ? { data: { x: hero.x, z: hero.z } }
          : byKey.get(holderKey);
        // Round-3/4: beside the carrier, clear of the avatar silhouette
        // (0.3 offset hid the crate inside the hero box in captures).
        if (holder) { x = holder.data.x + 0.55; z = holder.data.z + 0.45; }
      } else if (crate.phase === "roof") {
        // Round-3: distinct under-roof anchor — behind the location
        // anchor toward the building frontage (-Z), never the deck slot.
        if (Number.isFinite(entity.data.anchorX)) x = entity.data.anchorX;
        if (Number.isFinite(entity.data.anchorZ)) z = entity.data.anchorZ - 1.2;
      }
      const moved = x !== entity.data.x || z !== entity.data.z;
      const phaseChanged = lastCratePlacement.get(visual) !== crate.phase;
      lastCratePlacement.set(visual, crate.phase);
      if (!moved && !phaseChanged) continue;
      const placed = moved
        ? { ...entity, data: { ...entity.data, x, z } } : entity;
      const existing = ops.find((op) => op.key === key && op.op !== "remove");
      if (existing) {
        if (moved) existing.entity = placed;
      } else if (opKeys.has(key)) {
        continue;
      } else {
        ops.push({ op: "update", key, entity: placed });
      }
    }
  }

  /* R5 (#503): canonical snapshot entry. `data` mirrors the app snapshot
     shape; `version` is the caller's optional snapshot label and is not
     exposed as authority. The applied-snapshot sequence (worldVersion)
     advances once per applied snapshot. */
  function setSnapshot(data = {}, version = null) {
    if (disposed) return;
    const { world, locations, self, ownTasks, objects, events, creatures,
      weather, pierActivity, timePhase } = data || {};
    void version;
    const list = Array.isArray(locations) ? locations : [];
    lastLocations = list;
    selfLocationId = self?.location_id ?? null;
    lastSelf = self || null;
    const activeMoveTask = Array.isArray(ownTasks?.active)
      ? ownTasks.active.find((t) => t.task_type === "MOVE") : null;
    if (activeMoveTask?.parameters?.path?.length) {
      lastTaskPath = activeMoveTask.parameters.path.slice();
    }
    if (activeMoveTask) lastMoveTask = activeMoveTask;
    const routeSnap = routeController ? routeController.snapshot() : null;
    const routeInMotion = Boolean(routeSnap
      && (routeSnap.inMotion || ["moving", "stopping"].includes(routeSnap.state)));
    const taskRows = [
      ...(ownTasks?.active || []), ...(ownTasks?.planned || []),
      ...(ownTasks?.recent_terminal || []), ...(ownTasks?.recentTerminal || []),
    ];
    const activeMove = Array.isArray(ownTasks?.active)
      && ownTasks.active.some((t) => t.task_type === "MOVE");
    const terminalMove = taskRows.some((t) => t.task_type === "MOVE"
      && ["completed", "failed", "cancelled"].includes(t.status));
    // Hold the last active MOVE task across a transient snapshot omission so
    // the hero keeps interpolating instead of snapping back to the origin.
    const effectiveTasks = !activeMove && lastMoveTask && routeInMotion && !terminalMove
      ? { active: [lastMoveTask], planned: [], recent_terminal: [] }
      : (ownTasks || null);
    lastOwnTasks = effectiveTasks;
    // A fresh task snapshot may carry the authoritative MOVE path — refresh
    // the route line geometry (moving/stopping states use the task path).
    if (routeController) syncRouteView(routeController.snapshot());
    const snapshotTs = Number(world?.game_timestamp);
    const sameTs = lastWorld.ts !== null && Number.isFinite(snapshotTs)
      && snapshotTs === lastWorld.ts;
    lastWorld = {
      ts: Number.isFinite(snapshotTs) ? snapshotTs : null,
      scale: Number.isFinite(Number(world?.time_scale)) && Number(world.time_scale) > 0
        ? Number(world.time_scale) : 1,
      paused: world?.is_paused === true,
      // An unchanged snapshot timestamp must not discard the wall-time
      // interpolation anchor (a repeated poll would snap the hero back).
      wall: sameTs ? lastWorld.wall : nowMs(),
    };
    mergeObjects(objects);
    pruneObjects(list);
    snapshotSeq += 1;
    const pose = heroPose(self, list, effectiveTasks, world?.game_timestamp, layoutPosition);
    routeController?.observeMotion({
      activeMove,
      locationId: self?.location_id ?? null,
      finishedMove: terminalMove,
    });
    const hero = self && pose
      ? { id: self.id, name: self.name || "", x: pose.x, z: pose.z,
          locationId: pose.locId, moving: pose.moving }
      : null;
    const { ops, entities } = registry.reconcile({
      locations: list,
      objectsByLocation: new Map([...objectCache].map(([id, { list }]) => [id, list])),
      hero,
      // #477 PR-6: resident creatures ride the /world payload separately from
      // the occupant roster (absent → registry despawns the entity).
      creatures: Array.isArray(creatures) ? creatures : [],
      // #490 D2/D3: verified pier activity joins occupants by id; the
      // registry reserves its slot before viewer-dependent clearance.
      pierActivity: pierActivity && typeof pierActivity === "object" ? pierActivity : null,
    });
    adjustCrateOps(ops, entities, hero);
    stage.applyEntityOps(ops, { locations: list });
    // #490 D1: lighting/fog/wet sheen from the accepted snapshot only.
    stage.setEnvironment?.({ weather: weather || null, phase: timePhase || "day" });
    refreshSelectedCard(ops);
    stage.applyHero(self, pose);
    // Generic event envelope only (feed already deduped by id); markers reuse
    // the DOM map's criticality semantics. Cargo #489 plugs object reconcile
    // through `extras.objects` above — no fabricated cargo entities here.
    stage.applyEventMarkers(eventMarkers(events || [], list));
    stage.applyLodBand(lod.band);
  }

  /* Thin compatibility adapter — direct callers pass the positional tuple. */
  function applySnapshot(world, locations, self, ownTasks, extras = {}) {
    return setSnapshot({
      world, locations, self, ownTasks,
      objects: extras?.objects, events: extras?.events, creatures: extras?.creatures,
      weather: extras?.weather, pierActivity: extras?.pierActivity,
      timePhase: extras?.timePhase,
    });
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

  /* #479 PR-4C: entity selection (label click, canvas pick or keyboard
     Enter/Space). In the World view a location keeps the existing #poi-card
     flow (app.js selectPoi); every other entity — and any location outside
     the World view — opens the overlay entity card with the same DOM-mode
     actions (place link + «Пойти сюда» through the existing moveTo path). */
  /* #490 D3: activity wording shared by selection and in-place refresh. */
  const ACTIVITY_LABELS = {
    checking_moorings: "проверяет швартовы",
    sorting_under_cover: "сортирует под навесом",
  };
  function activityLabel(data) {
    return data && data.activity ? (ACTIVITY_LABELS[data.activity] || data.activity) : null;
  }
  function cardTextFor(data, key) {
    const idText = String(data.id);
    const here = selfLocationId !== null
      && String(data.locationId ?? (data.kind === "location" ? data.id : "")) === String(selfLocationId);
    let title = data.name || `#${idText}`;
    let subtitle;
    if (data.kind === "location") {
      const loc = lastLocations.find((l) => String(l.id) === idText);
      subtitle = `${(loc && loc.type) || "место"}${here ? " · вы здесь" : " · другое место"}`;
    } else if (data.kind === "character") {
      const role = data.role === "hero" ? "герой"
        : data.role === "player" ? "игрок" : "житель";
      const act = activityLabel(data);
      subtitle = `${role}${here ? " · вы здесь" : ""}${act ? ` · ${act}` : ""}`;
    } else if (data.kind === "creature") {
      const role = data.role === "exila" ? "кошка-консьержка" : "существо";
      subtitle = `${role}${here ? " · вы здесь" : ""}`;
    } else {
      title = data.name || data.objectType || key;
      subtitle = data.objectType || "предмет";
    }
    return { title, subtitle, here };
  }
  /* #490 D3: after a snapshot, refresh the open card IN PLACE (subtitle +
     position text) when its entity changed; a departed target closes the
     card silently — no selection hook re-fires. */
  function refreshSelectedCard(ops) {
    if (disposed || !stage.isCardOpen()) return;
    const key = stage.getSelectionKey();
    if (!key) return;
    const touched = (ops || []).some((op) => op.key === key);
    if (!touched) return;
    const data = stage.entityData(key);
    if (!data) {
      stage.hideEntityCard();
      stage.setSelectionKey(null);
      return;
    }
    const { title, subtitle } = cardTextFor(data, key);
    stage.updateEntityCard?.({ key, title, subtitle });
  }

  function selectEntity(key) {
    if (disposed || !key) return;
    const data = stage.entityData(key);
    if (!data) return;
    const idText = String(data.id);
    const here = selfLocationId !== null
      && String(data.locationId ?? (data.kind === "location" ? data.id : "")) === String(selfLocationId);
    const entity = entityHookPayload(data, { here });
    if (data.activity) entity.activity = data.activity;
    if (data.slot) entity.slot = data.slot;
    if (data.kind === "location" && view === "world") {
      // #479 PR-4E: an active hover/fixed quote owns the location click —
      // first activation fixes, second confirms (never opens the POI card
      // for a route click). Without a quote the 4C selection flow is intact.
      if (routeController?.activateLocation(idText)) return;
      stage.hideEntityCard();
      stage.setSelectionKey(key);
      options.onSelect?.(idText);
      emitEntitySelected(win, entity);
      return;
    }
    const { title, subtitle } = cardTextFor(data, key);
    stage.setSelectionKey(key);
    stage.showEntityCard({
      key, title, subtitle,
      locationId: data.locationId ?? null,
      here,
      entity,
      // #478 PR-7b: the action slot additionally opens for a player-role
      // character (meeting actions: local chat + letter) even before the
      // app's onEntityAction hook is installed.
      actionSlot: typeof ensureHooks(win).onEntityAction === "function"
        || (data.kind === "character" && data.role === "player"),
    });
    emitEntitySelected(win, entity);
  }

  function clearSelection() {
    stage.setSelectionKey(null);
    stage.hideEntityCard();
  }

  /* RMB click / Esc cancel: close the overlay card, deselect, then ask the
     app to close its DOM POI card and clear any transient route-fix state.
     Priority is modal > card > scene in input.js; the modal help dialog is
     handled before this is reached. */
  function cancelContext(source) {
    if (disposed) return;
    // #489 D9: preserve the input source instead of merging RMB/Esc into
    // one generic mutation. RMB on the executor's own active transfer
    // routes to the explicit abort intent (same as the card button);
    // Esc and other contexts keep the historical dismissal precedence.
    const src = source === "rmb" ? "rmb" : "esc";
    if (src === "rmb") {
      const activeHelp = (lastOwnTasks?.active || [])
        .find((t) => t && t.task_type === "HELP_UNLOAD");
      if (activeHelp) {
        options.onOfferAbort?.({
          taskId: activeHelp.task_id ?? activeHelp.id,
        });
        return;
      }
    }
    // #479 PR-4E: Escape / RMB cancels the route fix first, then the chip;
    // only when no route preview was consumed does the 4C cancel run.
    if (routeController?.cancel()) return;
    if (stage.isCardOpen()) stage.hideEntityCard();
    stage.setSelectionKey(null);
    options.onCancelContext?.(src);
  }

  /* R5 (#503): resolved pick for a client point. Rejects nonfinite/outside
     viewport/inactive or suspended scene/HUD-intercepted points and missing
     targets; emits nothing. `objectId` is the canonical entity data id and
     `entityId` the namespaced key; `point` is a copied world point. */
  function makePick(clientX, clientY) {
    if (!active()) return null;
    const x = Number(clientX), y = Number(clientY);
    if (!Number.isFinite(x) || !Number.isFinite(y)) return null;
    const raw = stage.pickPoint(x, y);
    if (!raw) return null;
    const data = stage.entityData(raw.hit.entityId);
    if (!data) return null;
    const camera = stage.getCamera();
    if (!camera) return null;
    return {
      objectId: data.id,
      entityId: raw.hit.entityId,
      kind: data.kind,
      point: raw.hit.point.slice(),
      depth: raw.hit.depth,
      camera,
      worldVersion: snapshotSeq,
      frameRevision: raw.frameRevision,
      clientPoint: { x, y },
      viewportBounds: { ...raw.viewportBounds },
    };
  }

  /* #491 D2: anchor-relative geometry. The anchor is the entity's own
     location anchor (or the nearest location anchor for surface/sky
     hits); the offset is hit world point minus (ax, 0, az). No island-
     world coords and no raw local mesh coords ever leave the client. */
  function nearestLocationId(point) {
    if (!point) return null;
    const px = Number(point[0]), pz = Number(point[2]);
    if (!Number.isFinite(px) || !Number.isFinite(pz)) return null;
    let best = null, bestD = Infinity;
    for (const loc of lastLocations || []) {
      const pos = layoutPosition(loc);
      if (!pos) continue;
      const d = Math.hypot(pos.x - px, pos.z - pz);
      if (d < bestD) { bestD = d; best = loc.id; }
    }
    return best;
  }

  function geometryForHit(point, entityId) {
    const data = entityId ? stage.entityData(entityId) : null;
    let locationId = data?.locationId ?? (data?.kind === "location" ? data.id : null);
    if (locationId === null || locationId === undefined) locationId = nearestLocationId(point);
    const loc = locationId !== null && locationId !== undefined
      ? (lastLocations || []).find((l) => String(l.id) === String(locationId)) : null;
    const anchor = loc ? layoutPosition(loc) : null;
    let anchorOffset = null;
    if (anchor && Array.isArray(point)) {
      anchorOffset = {
        dx: Number(point[0]) - anchor.x,
        dy: Number(point[1]),
        dz: Number(point[2]) - anchor.z,
      };
    } else if (anchor) {
      anchorOffset = { dx: 0, dy: 0, dz: 0 };
    }
    return {
      parent_location_id: locationId !== null && locationId !== undefined ? Number(locationId) : null,
      anchor_offset: anchorOffset,
    };
  }

  /* #491 D1: capture one rendered frame (stage owns pixels + hit), then
     enrich with entity/anchor/worldVersion in the same synchronous turn. */
  function captureLensSelection(start, end) {
    if (disposed) return null;
    const raw = stage.captureLensSelection(start, end);
    if (!raw) return null;
    const hit = raw.hit;
    const entity = hit?.entityId
      ? entityHookPayload(stage.entityData(hit.entityId)) : null;
    let locationId = hit?.locationId ?? entity?.locationId
      ?? (entity?.kind === "location" ? entity.id : null);
    if (locationId === null || locationId === undefined) {
      locationId = nearestLocationId(hit?.point);
    }
    const geometry = geometryForHit(hit?.point, hit?.entityId);
    return {
      ...raw,
      entity,
      locationId: locationId !== null && locationId !== undefined ? Number(locationId) : null,
      anchorOffset: geometry.anchor_offset,
      worldVersion: snapshotSeq,
    };
  }

  const handle = {
    applySnapshot,
    setSnapshot,
    pick: (clientX, clientY) => makePick(clientX, clientY),
    captureLensSelection: (start, end) => captureLensSelection(start, end),
    lensDragging: () => (disposed ? false : stage.lensDragging()),
    cancelLensDrag: () => { if (!disposed) stage.cancelLensGesture(); },
    getCamera: () => (disposed || !initialized ? null : stage.getCamera()),
    get memory() { return stage.memory(); },
    resize: (w, h) => resizeTo(w, h),
    suspend,
    resume,
    objectLocations,
    selectEntity,
    clearSelection,
    setSelection(key) {
      if (disposed) return;
      stage.hideEntityCard();
      stage.setSelectionKey(key || null);
    },
    cancelContext,
    getInteractionFrame: (options) => (disposed ? null : stage.getInteractionFrame(options)),
    projectEntity: (key) => (disposed ? null : stage.projectEntity(key)),
    projectFootprint: (key) => (disposed ? null : stage.projectFootprint(key)),
    projectGround: (x, z) => (disposed ? null : stage.projectGround(x, z)),
    getViewContext: () => ({
      view, ...stage.cameraState(), context: { ...context },
      selection: stage.getSelectionKey(),
      heroElevation: stage.heroElevation(),
      band: lod.band, lodPending: lod.pending,
      entities: stage.entitySummary(),
      route: routeController ? routeController.snapshot() : null,
    }),
    getRouteState: () => (routeController ? routeController.snapshot() : null),
    /* #479 PR-4C: persistent views. World → Place saves a one-shot target
       origin and retargets the camera to the place anchor (yaw/pitch/distance
       preserved); Place → World restores the origin only through the
       validated return (`options.restore` — the DOM mapOrigin analogue) and
       consumes it; Conversation (dialogue overlay) never touches the camera. */
    setView(mode, nextContext = {}) {
      if (disposed || !["world", "place", "conversation"].includes(mode)) return;
      if (mode !== view) {
        stage.setSelectionKey(null);
        stage.hideEntityCard();
      }
      if (mode === "place") {
        stage.saveCameraOrigin();
        const loc = lastLocations.find((l) => String(l.id) === String(nextContext.locationId));
        const pos = loc ? layoutPosition(loc) : null;
        if (pos) stage.placeCamera(pos.x, pos.z, 40);
      } else if (mode === "world") {
        if (nextContext.restore === false) stage.dropCameraOrigin();
        else stage.restoreCameraOrigin(true);
      }
      view = mode;
      context = { ...nextContext };
    },
    focusHero: () => { if (!disposed) stage.focusHero(); },
    focusEntity: (key, maxDistance) => (disposed ? false : stage.focusEntity(key, maxDistance)),
    projectCreatureHead: (key) => (disposed ? null : stage.projectCreatureHead(key)),
    projectCreatureBounds: (key) => (disposed ? null : stage.projectCreatureBounds(key)),
    projectCreaturePaws: (key) => (disposed ? null : stage.projectCreaturePaws(key)),
    north: () => { if (!disposed) stage.north(); },
    get backendLabel() { return backendLabel; },
    get backend() { return stage.renderer.backend; },
    get frameCount() { return frameCount; },
    dispose,
  };
  host.__world3d = handle;

  /* R5 (#503) active condition — enforced by the scheduler AND the render
     callback: initialized && !disposed && !suspended && !hidden && sized. */
  function active() {
    return initialized && !disposed && !suspended && !doc.hidden
      && width > 0 && height > 0;
  }

  /* Freeze/re-anchor the visual interpolation clock: on any inactive
     interval the wall-time anchor resets so hidden wall time is never
     replayed as motion; genuine snapshot timestamp progress still applies. */
  function anchorClock() {
    lastWorld.wall = nowMs();
  }

  function schedule() {
    if (raf === null && active()) {
      raf = win.requestAnimationFrame(render);
    }
  }

  /* R5 (#503): idempotent suspend — cancel the frame loop, reset timing and
     interpolation anchors, gate every input/overlay dispatch boundary and
     release in-flight gesture state; retain canvas, camera, selection,
     registry/cache, GPU resources and resize/visibility registrations. */
  function suspend() {
    if (disposed || suspended) return false;
    suspended = true;
    if (raf !== null) win.cancelAnimationFrame(raf);
    raf = null;
    resetFrameTiming("suspended");
    anchorClock();
    stage.resetCosmeticClock?.(); // #490 D1: never integrate hidden time
    stage.setInputEnabled(false);
    stage.setOverlaySuspended(true);
    routeView.setSuspended(true);
    routeController?.hoverLeave();
    return true;
  }

  /* Idempotent resume: re-anchor the interpolation clock to the latest
     authoritative snapshot, then re-arm the single frame loop. Emits no
     commands and replays no elapsed steps. */
  function resume() {
    if (disposed || !suspended) return false;
    suspended = false;
    anchorClock();
    stage.resetCosmeticClock?.();
    routeView.setSuspended(false);
    stage.setOverlaySuspended(false);
    stage.setInputEnabled(true);
    schedule();
    return true;
  }

  /* #479 PR-4E: per-frame hero interpolation — the last snapshot timestamp
     plus elapsed wall time × time_scale/60 (game minutes per real second),
     exactly the server ticker ratio; heroPose caps the fraction at ends_at. */
  function updateHeroProgress(now) {
    if (!lastSelf || lastWorld.ts === null) return;
    const wall = typeof now === "number" ? now : nowMs();
    const elapsed = lastWorld.paused ? 0 : Math.max(0, (wall - lastWorld.wall) / 1000);
    const timestamp = lastWorld.ts + (elapsed * lastWorld.scale) / 60;
    const pose = heroPose(lastSelf, lastLocations, lastOwnTasks, timestamp, layoutPosition);
    if (pose) stage.applyHero(lastSelf, pose);
  }

  function render(now) {
    raf = null;
    if (!host.isConnected) { dispose(); return; }
    if (!active()) return;
    try {
      const previousBand = lod.band;
      const band = lod.update(stage.effectiveDistance(), now);
      if (band !== previousBand) {
        stage.applyLodBand(band);
        options.onBandChange?.(band);
      }
      updateHeroProgress(now);
      frameData = stage.render();
      if (disposed) return;
      const placed = routeView.frame(stage.obstacleRects());
      stage.setChipObstacle(placed.chip);
      stage.setPinObstacle(placed.pin);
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

  /* Explicit numeric resize entry (never event/entry objects). */
  function resizeTo(w, h) {
    if (disposed || !initialized) return false;
    const nextW = Number(w), nextH = Number(h);
    if (!Number.isFinite(nextW) || !Number.isFinite(nextH)) return false;
    if (!(nextW > 0) || !(nextH > 0)) return false;
    const dpr = win.devicePixelRatio || 1;
    if (nextW === width && nextH === height && dpr === pixelRatio) {
      schedule();
      return true;
    }
    if (width && height) resetFrameTiming("resize");
    width = nextW;
    height = nextH;
    pixelRatio = dpr;
    stage.resize(width, height);
    schedule();
    return true;
  }

  function onResize() {
    resizeTo(host.clientWidth, host.clientHeight);
  }

  function visibility() {
    if (doc.hidden) {
      stage.cancelLensGesture?.();
      resetFrameTiming("hidden");
      anchorClock();
      if (raf !== null) win.cancelAnimationFrame(raf);
      raf = null;
    } else {
      anchorClock();
      schedule();
    }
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
    suspended = false;
    if (raf !== null) win.cancelAnimationFrame(raf);
    raf = null;
    events.abort();
    observer.disconnect();
    diagnostics.dispose();
    routeController.dispose();
    routeView.dispose();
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
    win.addEventListener("resize", onResize, { signal: events.signal });
    observer.observe(host);
    resizeTo(host.clientWidth, host.clientHeight);
  }).catch(fail);
  return handle;
}
