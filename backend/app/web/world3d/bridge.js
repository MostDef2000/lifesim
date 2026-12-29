/* #479 PR-4F: pure bridge contract helpers (lens #491, offers #480).

   Lens bridge contract — runtime.getInteractionFrame(options?) returns:
     {
       camera: { position:{x,y,z}, target:{x,y,z}, yaw, pitch, distance,
                 projectionMatrix:[16 numbers] },
       viewport: { width, height },        // overlay-local CSS pixels
       visibleEntityIds: [entityKey...],   // deterministic sorted order
       hit: { entityId, point:[x,y,z], depth, surfaceNormal? } | null,
       frameRevision: number,              // increments once per drawn frame
       ...input arbitration fields (priority/order/modal/card/scene/
          pointers/multi/wheel) and zoom diagnostics
     }
   options {x,y} are client coordinates (same space as pointer events); when
   omitted the raycast point is the canvas centre. The lens adapter maps a hit
   entity to an observation target; no lens internals live here.

   Offers bridge extension point — window.world3dHooks (created lazily):
     onEntitySelected(entity)       every entity selection
     onEntityAction(entity, action) an action activated inside the entity
                                    card action slot (data-entity-action)
   Entity payload: { key, kind, id, name, locationId, here, role?, objectType? }.
   Both callbacks are optional and are never required by the 3D runtime. */

export const INTERACTION_FRAME_VERSION = 1;
export const HOOKS_KEY = "world3dHooks";

/* Client coordinates -> canvas-local point. Missing/invalid options fall back
   to the centre of the given rect; no rect means no point. */
export function normalizeRequestPoint(options, rect) {
  if (!rect || !(rect.width > 0) || !(rect.height > 0)) return null;
  const x = Number(options?.x);
  const y = Number(options?.y);
  if (Number.isFinite(x) && Number.isFinite(y)) return { x, y };
  return { x: rect.left + rect.width / 2, y: rect.top + rect.height / 2 };
}

/* Client point -> normalized device coordinates for the camera raycast. */
export function ndcFromClient(point, rect) {
  if (!point || !rect || !(rect.width > 0) || !(rect.height > 0)) return null;
  return {
    x: ((point.x - rect.left) / rect.width) * 2 - 1,
    y: 1 - ((point.y - rect.top) / rect.height) * 2,
  };
}

export function distance3(a, b) {
  if (!a || !b) return 0;
  const dx = Number(a.x ?? a[0] ?? 0) - Number(b.x ?? b[0] ?? 0);
  const dy = Number(a.y ?? a[1] ?? 0) - Number(b.y ?? b[1] ?? 0);
  const dz = Number(a.z ?? a[2] ?? 0) - Number(b.z ?? b[2] ?? 0);
  return Math.hypot(dx, dy, dz);
}

const vec3 = (value) => {
  if (Array.isArray(value)) return [Number(value[0]), Number(value[1]), Number(value[2])];
  return [Number(value?.x ?? 0), Number(value?.y ?? 0), Number(value?.z ?? 0)];
};

/* Normalized hit object from a world point + ray origin. `surfaceNormal` is
   optional (mesh face normal in world space); label/anchor hits omit it. */
export function makeHit({ entityId, point, origin, depth, surfaceNormal } = {}) {
  if (!entityId) return null;
  const world = vec3(point);
  const result = {
    entityId: String(entityId),
    point: world,
    depth: Number.isFinite(depth) ? depth : distance3(world, vec3(origin)),
  };
  if (surfaceNormal) result.surfaceNormal = vec3(surfaceNormal);
  return result;
}

/* Deterministic visible entity key list. */
export function sortedVisibleIds(keys) {
  const set = new Set();
  for (const key of keys || []) {
    if (key !== null && key !== undefined && String(key)) set.add(String(key));
  }
  return [...set].sort((a, b) => a.localeCompare(b));
}

/* Assemble the interaction frame contract. `extra` carries the input
   arbitration fields (priority, wheel, pointers...) and zoom diagnostics. */
export function buildFrame({ camera, viewport, visibleEntityIds, hit, frameRevision, extra } = {}) {
  return {
    version: INTERACTION_FRAME_VERSION,
    camera: {
      position: { ...(camera?.position || { x: 0, y: 0, z: 0 }) },
      target: { ...(camera?.target || { x: 0, y: 0, z: 0 }) },
      yaw: Number(camera?.yaw) || 0,
      pitch: Number(camera?.pitch) || 0,
      distance: Number(camera?.distance) || 0,
      projectionMatrix: Array.isArray(camera?.projectionMatrix)
        ? camera.projectionMatrix.slice(0, 16) : [],
    },
    viewport: {
      width: Number(viewport?.width) || 0,
      height: Number(viewport?.height) || 0,
    },
    visibleEntityIds: sortedVisibleIds(visibleEntityIds),
    hit: hit || null,
    frameRevision: Number(frameRevision) || 0,
    ...(extra || {}),
  };
}

/* Stable entity payload for the offers extension point. */
export function entityHookPayload(data, { here = false } = {}) {
  if (!data) return null;
  const payload = {
    key: data.key || null,
    kind: data.kind || null,
    id: data.id ?? null,
    name: data.name || data.objectType || "",
    locationId: data.locationId ?? (data.kind === "location" ? data.id ?? null : null),
    here: Boolean(here),
  };
  if (data.role) payload.role = data.role;
  if (data.objectType) payload.objectType = data.objectType;
  return payload;
}

/* Lazily create the window-level extension registry; pre-existing objects
   (a plugin or a test stub) are preserved as-is. */
export function ensureHooks(win) {
  if (!win) return {};
  if (!win[HOOKS_KEY] || typeof win[HOOKS_KEY] !== "object") win[HOOKS_KEY] = {};
  return win[HOOKS_KEY];
}

function callHook(win, name, ...args) {
  const hooks = win && win[HOOKS_KEY];
  const fn = hooks && hooks[name];
  if (typeof fn !== "function") return false;
  try {
    fn(...args);
    return true;
  } catch {
    // Extension hooks are optional observers; a failing hook never breaks
    // selection or the entity card.
    return false;
  }
}

export function emitEntitySelected(win, entity) {
  if (!entity) return false;
  return callHook(win, "onEntitySelected", entity);
}

export function emitEntityAction(win, entity, action) {
  if (!entity || !action) return false;
  return callHook(win, "onEntityAction", entity, String(action));
}
