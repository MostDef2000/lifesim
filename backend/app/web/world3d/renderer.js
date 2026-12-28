import * as T from "../vendor/three/three.webgpu.js";
import * as N from "../vendor/three/three.tsl.js";
import { anchorClusters, ISLAND_PLANE, locationToTerrain, terrain } from "./terrain.js";

const clamp = (n, low, high) => Math.max(low, Math.min(high, n));
const initialYaw = 0.45;
const heroRadius = 1.05;
// CI headless GPU adapter requests can hang; retry explicitly with labeled WebGL2.
const INIT_TIMEOUT_MS = 8000;
const hudSelector = ".m3-hero, .world3d-diag, .world-pill, .m3-toppill, .world3d-compass";
const intersects = (a, b) => a.left < b.right && a.right > b.left
  && a.top < b.bottom && a.bottom > b.top;

export function createRenderer(host, { onSelect, onFailure }) {
  let renderer, canvas, post;
  const overlay = document.createElement("div");
  overlay.className = "world3d-anchors";
  host.append(overlay);

  const scene = new T.Scene();
  scene.background = new T.Color(0xa6aa9a);
  scene.fog = new T.FogExp2(0xa6aa9a, 0.0026);
  scene.add(new T.HemisphereLight(0xffefd0, 0x4e5e55, 1.65));
  const sun = new T.DirectionalLight(0xffdd9d, 2.2);
  sun.position.set(-38, 48, -22);
  scene.add(sun);

  const camera = new T.PerspectiveCamera(42, 1, 0.2, 650);
  const target = new T.Vector3(-26, 0, 0);
  let yaw = initialYaw, pitch = 0.94, distance = 115;
  let width = 0, height = 0, scale = 1;
  const { floor, trail } = terrain({});
  const { w, h, cx, cz, segments } = ISLAND_PLANE;
  const land = new T.PlaneGeometry(w, h, segments, segments).rotateX(-Math.PI / 2);
  const vertices = land.attributes.position;
  const colors = [];
  const color = new T.Color();
  for (let i = 0; i < vertices.count; i++) {
    const x = vertices.getX(i) + cx, z = vertices.getZ(i) + cz;
    const y = floor(x, z);
    vertices.setXYZ(i, x, y, z);
    color.setHex(y < 0.28 ? 0xb59a69 : trail(x, z) < 0.7 ? 0xad8a54 : 0x637b54);
    color.multiplyScalar(clamp(0.82 + y / 16, 0.63, 1.12));
    colors.push(color.r, color.g, color.b);
  }
  land.setAttribute("color", new T.Float32BufferAttribute(colors, 3));
  land.computeVertexNormals();
  const groundMaterial = new T.MeshStandardMaterial({ vertexColors: true, flatShading: true });
  scene.add(new T.Mesh(land, groundMaterial));
  const ocean = new T.Mesh(new T.PlaneGeometry(800, 800).rotateX(-Math.PI / 2),
    new T.MeshStandardMaterial({ color: 0x436a74, roughness: 0.85 }));
  ocean.position.y = -0.02;
  scene.add(ocean);

  const settlement = new T.Group();
  const house = new T.BoxGeometry();
  const clay = new T.MeshStandardMaterial({ color: 0x9a6442 });
  const hero = new T.Mesh(new T.OctahedronGeometry(heroRadius),
    new T.MeshBasicMaterial({ color: 0xffc972 }));
  hero.visible = false;
  scene.add(settlement, hero);

  const pass = N.pass(scene, camera, { samples: 0 });
  const colorNode = pass.getTextureNode("output").rgb.max(0).toVar();
  const light = N.dot(colorNode, N.vec3(0.276, 0.57, 0.154)).toVar();
  const steps = light.mul(7).add(0.5).floor().div(7);
  const graded = colorNode.mul(N.mix(light, steps, 0.28).div(light.max(0.055))).clamp();
  const ink = N.mix(N.vec3(0.04, 0.10, 0.14), graded, light.smoothstep(0.02, 0.34));
  const rgb = N.mix(ink, N.vec3(1, 0.76, 0.42), light.smoothstep(0.5, 1).mul(0.16));

  const events = new AbortController();
  const listen = (node, type, fn, options) =>
    node.addEventListener(type, fn, { ...options, signal: events.signal });

  function releaseRenderer(candidate, initialized) {
    candidate.onDeviceLost = () => {};
    candidate.debug.onShaderError = null;
    candidate.domElement.remove();
    try {
      if (initialized) candidate.dispose();
      else if (candidate.backend.gl) candidate.backend.dispose();
    } catch { /* A discarded backend may already be lost. */ }
    try { candidate.backend.device?.destroy(); } catch { /* Likewise for a partial WebGPU device. */ }
  }

  async function initAttempt(forceWebGL) {
    const candidate = new T.WebGPURenderer({ antialias: false, forceWebGL });
    candidate.onDeviceLost = () => {};
    const pending = candidate.init();
    let timer, cancel;
    try {
      await Promise.race([pending, new Promise((_, reject) => {
        cancel = () => reject(events.signal.reason);
        events.signal.addEventListener("abort", cancel, { once: true });
        timer = setTimeout(() => reject(new Error("3D renderer init timed out")), INIT_TIMEOUT_MS);
      })]);
      return candidate;
    } catch (error) {
      // Three cannot cancel init and r180's dispose() re-enters it before success.
      // The discarded canvas stays detached, and a late success is disposed here.
      pending.then(() => releaseRenderer(candidate, true), () => releaseRenderer(candidate, false));
      throw error;
    } finally {
      clearTimeout(timer);
      events.signal.removeEventListener("abort", cancel);
    }
  }

  async function initialize() {
    try {
      renderer = await initAttempt(false);
    } catch {
      events.signal.throwIfAborted();
      renderer = await initAttempt(true);
    }
    events.signal.throwIfAborted();
    canvas = renderer.domElement;
    canvas.className = "world3d-canvas";
    canvas.tabIndex = 0;
    canvas.setAttribute("aria-label", "Трёхмерная карта острова. Стрелки: сдвиг, плюс и минус: масштаб.");
    canvas.setAttribute("role", "img");
    overlay.before(canvas);
    post = new T.PostProcessing(renderer);
    // The WebGL2 TSL compiler rejects the Harbor vec3-to-scalar pow overload.
    post.outputNode = N.vec4(rgb, 1);
    renderer.info.autoReset = false;
    renderer.onDeviceLost = onFailure;
    renderer.debug.onShaderError = onFailure;
  }

  const projected = new T.Vector3();
  const ray = new T.Raycaster();
  const ground = new T.Plane(new T.Vector3(0, 1, 0));
  let drag = null, suppressClick = false, previousCatalog, anchors = [];
  let heroLabel = null, heroKey, heroName, heroClusterTop = null;

  function updateCamera() {
    // Fit the same width of island on narrow screens without changing saved zoom.
    const d = distance * Math.max(1, 0.98 / camera.aspect);
    camera.position.set(
      target.x + d * Math.cos(pitch) * Math.sin(yaw),
      target.y + d * Math.sin(pitch),
      target.z + d * Math.cos(pitch) * Math.cos(yaw),
    );
    camera.lookAt(target);
    camera.updateMatrixWorld();
  }

  function resize(w, h) {
    width = w;
    height = h;
    scale = Math.min(window.devicePixelRatio || 1, 1.5);
    camera.aspect = w / h;
    camera.updateProjectionMatrix();
    renderer.setPixelRatio(scale);
    renderer.setSize(w, h, false);
    updateCamera();
  }

  function pointOnGround(x, y) {
    const rect = canvas.getBoundingClientRect();
    ray.setFromCamera({
      x: (x - rect.left) / rect.width * 2 - 1,
      y: 1 - (y - rect.top) / rect.height * 2,
    }, camera);
    return ray.ray.intersectPlane(ground, new T.Vector3());
  }

  function shift(from, to) {
    if (!from || !to) return;
    target.x = clamp(target.x + from.x - to.x, -100, 54);
    target.z = clamp(target.z + from.z - to.z, -85, 85);
    updateCamera();
  }

  function zoom(factor, x, y) {
    const before = x === undefined ? null : pointOnGround(x, y);
    distance = clamp(distance * factor, 24, 215);
    updateCamera();
    if (before) shift(before, pointOnGround(x, y));
  }

  listen(host, "keydown", (ev) => {
    if (ev.target !== canvas) return;
    const arrows = { ArrowLeft: [40, 0], ArrowRight: [-40, 0], ArrowUp: [0, 40], ArrowDown: [0, -40] };
    const offset = arrows[ev.key];
    if (offset) {
      const rect = canvas.getBoundingClientRect();
      const x = rect.left + width / 2, y = rect.top + height / 2;
      shift(pointOnGround(x, y), pointOnGround(x + offset[0], y + offset[1]));
    } else if (ev.key === "+" || ev.key === "-") {
      zoom(ev.key === "+" ? 0.85 : 1 / 0.85);
    } else return;
    ev.preventDefault();
  });
  listen(host, "pointerdown", (ev) => {
    if (!canvas || drag || (ev.button !== 0 && ev.button !== 2)
        || (ev.target !== canvas && !ev.target.closest(".world3d-anchor"))) return;
    suppressClick = false;
    drag = { id: ev.pointerId, button: ev.button, x: ev.clientX, y: ev.clientY, moved: false };
  });
  listen(window, "pointermove", (ev) => {
    if (drag?.id !== ev.pointerId) return;
    const dx = ev.clientX - drag.x, dy = ev.clientY - drag.y;
    if (!drag.moved && Math.hypot(dx, dy) < 5) return;
    if (!drag.moved) canvas.setPointerCapture(ev.pointerId);
    drag.moved = true;
    if (drag.button === 0) {
      shift(pointOnGround(drag.x, drag.y), pointOnGround(ev.clientX, ev.clientY));
    } else {
      yaw -= dx * 0.008;
      pitch = clamp(pitch + dy * 0.007, 0.33, 1.51);
      updateCamera();
    }
    drag.x = ev.clientX;
    drag.y = ev.clientY;
  });
  function endDrag(ev) {
    if (drag?.id !== ev.pointerId) return;
    suppressClick = drag.moved;
    drag = null;
  }
  for (const type of ["pointerup", "pointercancel", "lostpointercapture"]) listen(window, type, endDrag);
  listen(host, "click", (ev) => {
    if (!suppressClick || !ev.detail) return;
    suppressClick = false;
    ev.stopPropagation();
    ev.preventDefault();
  }, { capture: true });
  listen(host, "contextmenu", (ev) => {
    if (ev.target === canvas || ev.target.closest(".world3d-anchor")) ev.preventDefault();
  });
  listen(host, "wheel", (ev) => {
    if (ev.target !== canvas) return;
    ev.preventDefault();
    const pixels = ev.deltaY * (ev.deltaMode === 1 ? 16 : ev.deltaMode === 2 ? height : 1);
    zoom(Math.exp(clamp(pixels * 0.0015, -0.6, 0.6)), ev.clientX, ev.clientY);
  }, { passive: false });
  listen(overlay, "click", (ev) => {
    const label = ev.target.closest(".world3d-location");
    if (label && !label.hidden) onSelect?.(label.dataset.anchor.slice("location:".length));
  });

  function label(key, text, isHero = false) {
    const node = document.createElement(isHero ? "span" : "button");
    if (!isHero) node.type = "button";
    node.className = `world3d-anchor ${isHero ? "world3d-character" : "world3d-location"}`;
    node.dataset.anchor = key;
    node.textContent = text;
    node.hidden = true;
    return node;
  }

  function applyLocations(locations) {
    const points = locations.flatMap(loc => {
      const position = locationToTerrain(loc);
      return position ? [{ ...position, id: loc.id, name: loc.name, parent: loc.parent_id }] : [];
    });
    const key = JSON.stringify(points);
    if (key === previousCatalog) return;
    previousCatalog = key;
    settlement.clear();
    for (const { x, z, size } of anchorClusters(locations)) {
      const mesh = new T.Mesh(house, clay);
      mesh.scale.set(size, size * 0.72, size * 0.86);
      mesh.position.set(x, floor(x, z) + mesh.scale.y * 0.5, z);
      settlement.add(mesh);
    }
    anchors = points.map(({ id, name, x, z }) => {
      const node = label(`location:${id}`, name || `#${id}`);
      const pin = document.createElement("span");
      pin.className = "world3d-pin";
      pin.dataset.pin = node.dataset.anchor;
      pin.setAttribute("aria-hidden", "true");
      pin.hidden = true;
      return { position: new T.Vector3(x, floor(x, z) + 0.1, z), node, pin };
    });
    overlay.replaceChildren(...anchors.flatMap(a => [a.pin, a.node]));
    if (heroLabel) overlay.append(heroLabel);
  }

  function applyHero(self, pose) {
    const name = self?.name || "Ваш персонаж";
    if (heroKey !== self?.id || heroName !== name) {
      heroLabel?.remove();
      heroName = name;
      heroKey = self?.id;
      heroLabel = self ? label(`character:${heroKey}`, name, true) : null;
      if (heroLabel) overlay.append(heroLabel);
    }
    hero.visible = Boolean(pose);
    heroClusterTop = null;
    if (pose) {
      for (const mesh of settlement.children) {
        if (Math.abs(pose.x - mesh.position.x) > mesh.scale.x / 2
            || Math.abs(pose.z - mesh.position.z) > mesh.scale.z / 2) continue;
        heroClusterTop = Math.max(heroClusterTop ?? -Infinity, mesh.position.y + mesh.scale.y / 2);
      }
      const y = Math.max(floor(pose.x, pose.z) + 2.3, (heroClusterTop ?? -Infinity) + heroRadius + 0.35);
      hero.position.set(pose.x, y, pose.z);
    }
    if (heroLabel && !pose) heroLabel.hidden = true;
  }

  function project(position) {
    projected.copy(position).project(camera);
    if (projected.z < -1 || projected.z > 1
        || Math.abs(projected.x) > 0.94 || Math.abs(projected.y) > 0.94) return null;
    return { x: Math.round((1 + projected.x) * width / 2),
      y: Math.round((1 - projected.y) * height / 2) };
  }

  function place(node, point) {
    node.hidden = !point;
    if (point) {
      node.style.left = `${point.x}px`;
      node.style.top = `${point.y}px`;
    }
  }

  function exclusionRects() {
    const rect = overlay.getBoundingClientRect();
    const sx = width / rect.width, sy = height / rect.height;
    return [...(host.closest(".world-shell") || host).querySelectorAll(hudSelector)]
      .map(node => node.getBoundingClientRect())
      .filter(r => r.width && r.height)
      .map(r => ({
        left: (r.left - rect.left) * sx, right: (r.right - rect.left) * sx,
        top: (r.top - rect.top) * sy, bottom: (r.bottom - rect.top) * sy,
      }));
  }

  function fitLabel(point, w, h, topOffset, occupied) {
    if (!point) return null;
    const dx = Math.min(87, w + 4), dy = h + 4;
    const offsets = [[0, 0], [0, -dy], [0, dy], [-dx, 0], [dx, 0],
      [-dx, -dy], [dx, -dy], [-dx, dy], [dx, dy], [0, -2 * dy], [0, 2 * dy]];
    for (const [ox, oy] of offsets) {
      const x = point.x + ox, y = point.y + oy;
      const box = { left: x - w / 2 - 2, right: x + w / 2 + 2,
        top: y + topOffset - 2, bottom: y + topOffset + h + 2 };
      if (box.left < 0 || box.right > width || box.top < 0 || box.bottom > height
          || occupied.some(other => intersects(box, other))) continue;
      occupied.push(box);
      return { x, y };
    }
    return null;
  }

  function render() {
    renderer.info.reset();
    post.render();
    const occupied = exclusionRects();
    const hud = occupied.slice();
    const heroPoint = hero.visible ? project(hero.position) : null;
    const heroPlacement = heroLabel && fitLabel(heroPoint, heroLabel.offsetWidth,
      heroLabel.offsetHeight, 18, occupied);
    // Measure max-content boxes before writing positions; hidden labels still have layout.
    const placements = anchors.map(({ position, node, pin }) => {
      const groundPoint = project(position);
      if (!groundPoint) return { node, pin, pinPoint: null, labelPoint: null };
      const { x, y } = groundPoint;
      const pinBox = { left: x - 3, right: x + 3, top: y - 3, bottom: y + 3 };
      const pinPoint = hud.some(box => intersects(pinBox, box)) ? null : groundPoint;
      const h = node.offsetHeight;
      const labelPoint = fitLabel({ x, y: Math.round(y - h / 2 - 8) }, node.offsetWidth, h, -h / 2, occupied);
      return { node, pin, pinPoint, labelPoint };
    });
    if (heroLabel) place(heroLabel, heroPlacement);
    for (const { node, pin, pinPoint, labelPoint } of placements) {
      place(pin, pinPoint);
      place(node, labelPoint);
    }
    return {
      width: canvas.width, height: canvas.height, scale,
      triangles: renderer.info.render.triangles, drawCalls: renderer.info.render.drawCalls,
    };
  }

  const ready = initialize();
  return {
    ready, resize, render, applyLocations, applyHero,
    get renderer() { return renderer; },
    cameraState: () => ({ target: { x: target.x, y: target.y, z: target.z }, yaw, pitch, distance }),
    heroElevation: () => hero.visible
      ? { center: hero.position.y, bottom: hero.position.y - heroRadius, clusterTop: heroClusterTop } : null,
    north() { yaw = 0; updateCamera(); },
    focusHero() {
      if (!hero.visible) return;
      target.set(hero.position.x, 0, hero.position.z);
      distance = Math.min(distance, 72);
      updateCamera();
    },
    dispose() {
      if (drag && canvas.hasPointerCapture(drag.id)) canvas.releasePointerCapture(drag.id);
      drag = null;
      events.abort();
      canvas?.remove();
      overlay.remove();
      post?.dispose();
      pass.dispose();
      for (const resource of [land, house, hero.geometry, ocean.geometry,
        groundMaterial, clay, hero.material, ocean.material]) resource.dispose();
      // Only a successfully initialized instance is assigned to renderer.
      const release = () => { if (renderer) releaseRenderer(renderer, true); };
      ready.then(release, release);
    },
  };
}
