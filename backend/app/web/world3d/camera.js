/* #479 PR-4C: camera state machine extracted from renderer.js.
   Pure (no three.js, no DOM) so Node tests cover it directly; the renderer
   owns the THREE.PerspectiveCamera and ground raycasting and feeds
   screen->ground points here for pan and zoom-to-cursor.

   State: target {x,y,z}, yaw, pitch, distance + viewport aspect.
   Origin: a one-shot saved target for the World -> Place -> World return
   (the 3D counterpart of the DOM map-origin snapshot). Yaw, pitch and
   distance are NEVER touched by retarget/restore — only the target moves. */

export const CAMERA_INITIAL = Object.freeze({
  target: { x: -26, y: 0, z: 0 },
  yaw: 0.45,
  pitch: 0.94,
  distance: 115,
});

export const CAMERA_LIMITS = Object.freeze({
  minPitch: 0.33,
  maxPitch: 1.51,
  minDistance: 24,
  maxDistance: 215,
  minX: -100,
  maxX: 54,
  minZ: -85,
  maxZ: 85,
});

const clamp = (n, low, high) => Math.max(low, Math.min(high, n));

export function createCamera(options = {}) {
  const limits = { ...CAMERA_LIMITS, ...(options.limits || {}) };
  const start = options.initial || CAMERA_INITIAL;
  const target = { x: 0, y: 0, z: 0, ...(start.target || CAMERA_INITIAL.target) };
  let yaw = Number.isFinite(start.yaw) ? start.yaw : CAMERA_INITIAL.yaw;
  let pitch = Number.isFinite(start.pitch) ? start.pitch : CAMERA_INITIAL.pitch;
  let distance = Number.isFinite(start.distance) ? start.distance : CAMERA_INITIAL.distance;
  let aspect = Number.isFinite(options.aspect) && options.aspect > 0 ? options.aspect : 1;
  let origin = null;

  // Fit the same island width on narrow screens without changing saved zoom.
  const aspectCompensation = () => Math.max(1, 0.98 / aspect);
  const effectiveDistance = () => distance * aspectCompensation();
  const minDistance = () => limits.minDistance / aspectCompensation();

  return {
    limits,
    setAspect(next) {
      if (Number.isFinite(next) && next > 0) aspect = next;
    },
    aspectCompensation,
    effectiveDistance,
    /* Camera position around the target (spherical, Y up). */
    position() {
      const d = effectiveDistance();
      return {
        x: target.x + d * Math.cos(pitch) * Math.sin(yaw),
        y: target.y + d * Math.sin(pitch),
        z: target.z + d * Math.cos(pitch) * Math.cos(yaw),
      };
    },
    targetCenter() { return { x: target.x, y: target.y, z: target.z }; },
    targetOnGround() { return { x: target.x, z: target.z }; },
    /* Pan: move the target so ground point `from` lands on `to` (screen drag
       pan and zoom-to-cursor both ride this single rule). */
    panGround(from, to) {
      if (!from || !to) return false;
      target.x = clamp(target.x + from.x - to.x, limits.minX, limits.maxX);
      target.z = clamp(target.z + from.z - to.z, limits.minZ, limits.maxZ);
      return true;
    },
    panOffset(dx, dz) {
      if (!Number.isFinite(dx) || !Number.isFinite(dz)) return false;
      target.x = clamp(target.x + dx, limits.minX, limits.maxX);
      target.z = clamp(target.z + dz, limits.minZ, limits.maxZ);
      return true;
    },
    rotate(dx, dy) {
      yaw -= dx * 0.008;
      pitch = clamp(pitch + dy * 0.007, limits.minPitch, limits.maxPitch);
    },
    /* Returns true when the distance actually changed (lens hook stub in
       input.js uses this: a wheel at the near limit is a no-op, never a
       lens trigger in PR-4C). */
    zoom(factor) {
      if (!Number.isFinite(factor) || factor <= 0) return false;
      const next = clamp(distance * factor, minDistance(), limits.maxDistance);
      const changed = next !== distance;
      distance = next;
      return changed;
    },
    setDistance(next) {
      if (!Number.isFinite(next)) return;
      distance = clamp(next, minDistance(), limits.maxDistance);
    },
    atDistanceLimit() {
      return distance <= minDistance() + 1e-6 || distance >= limits.maxDistance - 1e-6;
    },
    /* Portrait «К персонажу»: target the hero, keep a closer distance;
       the pre-4C cap (72) is pinned by the 4A/4B browser suites. */
    focusOn(x, z, maxDistance = 72) {
      if (!Number.isFinite(x) || !Number.isFinite(z)) return false;
      target.x = x;
      target.y = 0;
      target.z = z;
      if (Number.isFinite(maxDistance)) distance = Math.min(distance, maxDistance);
      return true;
    },
    retarget(x, z) {
      if (!Number.isFinite(x) || !Number.isFinite(z)) return false;
      target.x = x;
      target.y = 0;
      target.z = z;
      return true;
    },
    north() { yaw = 0; },
    snapshot() {
      return {
        target: { x: target.x, y: target.y, z: target.z },
        yaw, pitch, distance,
        effectiveDistance: effectiveDistance(),
      };
    },
    /* One-shot world-origin snapshot (3D mapOrigin analogue): capture the
       target AND distance before a place retarget (the place view dollies to
       the near band), restore both on the validated return. */
    saveOrigin() {
      if (!origin) origin = { x: target.x, y: target.y, z: target.z, distance };
      return true;
    },
    hasOrigin() { return Boolean(origin); },
    restoreOrigin(consume = true) {
      if (!origin) return false;
      target.x = origin.x;
      target.y = origin.y;
      target.z = origin.z;
      distance = origin.distance;
      if (consume) origin = null;
      return true;
    },
    dropOrigin() { origin = null; },
  };
}
