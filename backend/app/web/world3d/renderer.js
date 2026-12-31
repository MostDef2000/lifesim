import * as T from "../vendor/three/three.webgpu.js";
import * as N from "../vendor/three/three.tsl.js";
import { buildFrame, makeHit, ndcFromClient, normalizeRequestPoint } from "./bridge.js";
import { CAMERA_INITIAL, createCamera } from "./camera.js";
import { createInputController } from "./input.js";
import { createOverlay, expandRect } from "./overlay.js";
import { bandVisibility } from "./lod.js";
import { createMaterialPalette, formDescriptors, scatterItems } from "./materials.js";
import { ISLAND_PLANE, terrain } from "./terrain.js";

const clamp = (n, low, high) => Math.max(low, Math.min(high, n));
const heroRadius = 1.05;
const heroAxes = [[1, 0, 0], [-1, 0, 0], [0, 1, 0], [0, -1, 0], [0, 0, 1], [0, 0, -1]];
// CI headless GPU adapter requests can hang; retry explicitly with labeled WebGL2.
const INIT_TIMEOUT_MS = 8000;
// HUD/card obstacles excluded from label fitting and card placement.
const hudSelector = ".m3-hero, .world3d-diag, .world-pill, .m3-toppill, .world3d-compass,"
  + " .world3d-help-btn, .world3d-help, .world-panel, .welcome-card, .place-context,"
  + " .place-topbar, .world3d-chat-dock, .topbar.m3-hud";
const intersects = (a, b) => a.left < b.right && a.right > b.left
  && a.top < b.bottom && a.bottom > b.top;
const keyKind = (key) => {
  const text = String(key || "");
  const cut = text.indexOf(":");
  return cut >= 0 ? text.slice(0, cut) : "";
};

export function createRenderer(host, { onSelectEntity, onMoveLocation, onCancelContext,
  onFailure, onBackgroundClick, onLensRequest, isLensOpen, onEntityAction, onPicked,
  onLensSelection, onLensCancel }) {
  let renderer, canvas, post;
  let disposedStage = false;
  let frameRevision = 0;
  let cameraVersion = 0;
  let cameraSignature = "";
  let visibleEntityIds = [];
  const overlay = createOverlay(host, {
    onSelectEntity: (key) => onSelectEntity?.(key),
    onMoveLocation: (locationId) => onMoveLocation?.(locationId),
    onCloseCard: () => onCancelContext?.(),
    onEntityAction,
  });

  const scene = new T.Scene();
  scene.background = new T.Color(0xa6aa9a);
  scene.fog = new T.FogExp2(0xa6aa9a, 0.0026);
  scene.add(new T.HemisphereLight(0xffefd0, 0x4e5e55, 1.65));
  const sun = new T.DirectionalLight(0xffdd9d, 2.2);
  sun.position.set(-38, 48, -22);
  scene.add(sun);

  const camera = new T.PerspectiveCamera(42, 1, 0.2, 650);
  const cam = createCamera({ initial: CAMERA_INITIAL });
  let width = 0, height = 0, scale = 1;
  const { H, floor, trail } = terrain({});
  const { w, h, cx, cz, segments } = ISLAND_PLANE;
  const land = new T.PlaneGeometry(w, h, segments, segments).rotateX(-Math.PI / 2);
  const vertices = land.attributes.position;
  const colors = [];
  const color = new T.Color();
  for (let i = 0; i < vertices.count; i++) {
    const x = vertices.getX(i) + cx, z = vertices.getZ(i) + cz;
    // The authored deck replaces the heightfield's flat dock placeholder.
    const y = H(x, z);
    vertices.setXYZ(i, x, y, z);
    color.setHex(y < 0.28 ? 0xb59a69 : trail(x, z) < 0.7 ? 0xad8a54 : 0x637b54);
    color.multiplyScalar(clamp(0.82 + y / 16, 0.63, 1.12));
    colors.push(color.r, color.g, color.b);
  }
  land.setAttribute("color", new T.Float32BufferAttribute(colors, 3));
  land.computeVertexNormals();
  const groundMaterial = new T.MeshStandardMaterial({ vertexColors: true, flatShading: true });
  const landMesh = new T.Mesh(land, groundMaterial);
  // #491: lens surface tags (kind/part only — no entity identity here).
  landMesh.userData.lensSurface = { surfaceKind: "terrain", surfacePart: "terrain" };
  scene.add(landMesh);
  const ocean = new T.Mesh(new T.PlaneGeometry(800, 800).rotateX(-Math.PI / 2),
    new T.MeshStandardMaterial({ color: 0x436a74, roughness: 0.85 }));
  ocean.position.y = -0.02;
  ocean.userData.lensSurface = { surfaceKind: "water", surfacePart: "water" };
  scene.add(ocean);

  /* #490 D1: snapshot-driven environment cosmetics. Lighting/fog/wet
     sheen come ONLY from the accepted snapshot (weather + time phase);
     animation below is cosmetic phase only and never integrates hidden
     elapsed time (per-frame delta is clamped and reset on suspend). */
  const envState = {
    phase: "day", enabled: false, precipitation: 0, wind: 0,
    cloudiness: 0, visibility: 20, temperature: 15, raining: false,
  };
  let cosmeticT = 0;
  let lastCosmeticNow = null;
  /* Phase palette rationale (#490 round2): before #490 the renderer had
     NO time-phase lighting — one constant day rig (bg 0xa6aa9a, warm sun
     2.2, hemi 1.65) at every game hour. #490 D1 adds snapshot phases:
     day keeps the base rig; dawn/dusk warm the sun (golden hour) and
     raise window/lantern emissive; night is a readable moonlit rig —
     dark blue-grey sky with denser fog, a pale hazy-moon sun, and warm
     emissive windows + pier lantern carrying local warmth. Night must
     stay legible (avatars/labels are gameplay), so darkness is carried
     by background/fog color while the moon rig keeps subjects readable;
     the post grade normalizes luminance, so sky/fog color and the warm
     local lights are what separate night from day on screen. */
  const PHASE_LIGHT = {
    day: { bg: 0xa6aa9a, fog: 0.0026, sun: 0xffdd9d, sunI: 2.2, hemiI: 1.65, window: 0.25, lantern: 0.4 },
    dawn: { bg: 0xb8a58e, fog: 0.0032, sun: 0xffc98a, sunI: 1.6, hemiI: 1.3, window: 0.9, lantern: 1.2 },
    dusk: { bg: 0x9a7a5e, fog: 0.0038, sun: 0xffa050, sunI: 1.9, hemiI: 1.55, window: 1.6, lantern: 2.0 },
    night: { bg: 0x2f3b47, fog: 0.0055, sun: 0xe8d9b8, sunI: 1.65, hemiI: 1.6, window: 2.0, lantern: 2.4 },
  };
  const hemiLight = scene.children.find((c) => c.isHemisphereLight);
  function applyEnvironment() {
    const spec = PHASE_LIGHT[envState.phase] || PHASE_LIGHT.day;
    const cloud = envState.enabled ? Math.min(1, Math.max(0, envState.cloudiness || 0)) : 0;
    const rainDim = envState.raining ? 0.55 : 1 - cloud * 0.35;
    scene.background.setHex(spec.bg);
    if (envState.raining) scene.background.lerp(new T.Color(0x6d7a7c), 0.35);
    scene.fog.color.copy(scene.background);
    let fogDensity = spec.fog * (1 + cloud * 0.6 + (envState.raining ? 0.5 : 0));
    if (envState.enabled && envState.visibility < 1) fogDensity = Math.max(fogDensity, 0.012);
    scene.fog.density = fogDensity;
    sun.color.setHex(spec.sun);
    sun.intensity = spec.sunI * rainDim;
    if (hemiLight) hemiLight.intensity = spec.hemiI * (envState.raining ? 0.8 : 1);
    if (materialsRef) {
      const wet = envState.raining ? 0.35 : 0.85;
      if (materialsRef.dock) materialsRef.dock.roughness = wet;
      if (materialsRef.wood) materialsRef.wood.roughness = envState.raining ? 0.55 : 0.85;
      if (materialsRef.plaster) materialsRef.plaster.roughness = envState.raining ? 0.6 : 0.9;
      if (materialsRef.window) {
        materialsRef.window.emissiveIntensity = spec.window + (envState.raining ? 0.3 : 0);
      }
      if (materialsRef.lantern) materialsRef.lantern.emissiveIntensity = spec.lantern;
    }
    ocean.material.roughness = envState.raining ? 0.45 : 0.85;
    // #490 round2: soft lantern falloff (short radius, low intensity) —
    // a warm pool at the deck head, never a hard disc on the ground.
    if (lanternLight) lanternLight.intensity = spec.lantern > 1 ? 3 : 0;
    if (rainMesh) rainMesh.visible = envState.raining;
    if (glareMesh) {
      glareMesh.material.opacity = envState.phase === "night" ? 0.05
        : envState.raining ? 0.08 : 0.16;
    }
  }
  function setEnvironment(next = {}) {
    const w = next.weather || null;
    envState.phase = ["day", "dawn", "dusk", "night"].includes(next.phase) ? next.phase : "day";
    envState.enabled = !!(w && w.enabled);
    envState.precipitation = envState.enabled ? Number(w.precipitation) || 0 : 0;
    envState.wind = envState.enabled ? Number(w.wind) || 0 : 0;
    envState.cloudiness = envState.enabled ? Number(w.cloudiness) || 0 : 0;
    envState.visibility = envState.enabled ? Number(w.visibility) ?? 20 : 20;
    envState.temperature = envState.enabled ? Number(w.temperature) || 0 : 0;
    envState.raining = envState.enabled && envState.precipitation > 0.5;
    applyEnvironment();
  }
  function resetCosmeticClock() { lastCosmeticNow = null; }
  let materialsRef = null;
  let lanternLight = null;
  let rainMesh = null;
  let glareMesh = null;

  /* #479 PR-4B: ink-and-gold palette + simple authored forms/scatter. */
  const palette = createMaterialPalette(T, { document });
  const materials = palette.materials;
  materialsRef = materials;
  const unitBox = new T.BoxGeometry(1, 1, 1);
  // Triangular prism with a level base at y=0 and the ridge along depth (Z).
  const roofGeo = new T.CylinderGeometry(1, 1, 1, 3, 1);
  roofGeo.rotateX(-Math.PI / 2).translate(0, 0.5, 0).scale(1 / Math.sqrt(3), 2 / 3, 1);
  const avatarGeo = new T.OctahedronGeometry(0.58);
  const playerGeo = new T.CylinderGeometry(0.43, 0.49, 1.1, 10);
  const detailGeo = new T.RingGeometry(0.6, 0.74, 18);
  detailGeo.rotateX(-Math.PI / 2);
  const scatterGeos = [];

  const clusters = new T.Group();    // low settlement mass and pier, including far
  const houses = new T.Group();      // individual buildings (LOD mid+)
  const scatterGroup = new T.Group(); // deciduous scatter (batched, LOD mid+)
  const avatarGroup = new T.Group();  // NPC/player avatars
  const creatureGroup = new T.Group(); // #477 PR-6 resident creatures (Exila)
  const objectGroup = new T.Group();  // projected objects (LOD mid+)
  const objectDetail = new T.Group(); // crate edge bands (LOD near)
  const detailGroup = new T.Group();  // near-band detail rings
  const foamGroup = new T.Group();    // #490 pooled foam at actual pilings
  const ropeGroup = new T.Group();    // #490 near-only pier rope
  const corridorGroup = new T.Group(); // #490 ground corridor tint ribbon
  scene.add(clusters, houses, scatterGroup, avatarGroup, creatureGroup,
    objectGroup, objectDetail, detailGroup, foamGroup, ropeGroup, corridorGroup);

  /* #490 D1: shared cosmetic resources (one batched rain draw, pooled
     foam rings, one water glare plane). No per-drop meshes. */
  const windowGeo = new T.BoxGeometry(0.28, 0.34, 0.03);
  const lanternGeo = new T.SphereGeometry(0.14, 10, 8);
  const foamGeo = new T.RingGeometry(0.3, 0.46, 14);
  foamGeo.rotateX(-Math.PI / 2);
  const foamMat = new T.MeshBasicMaterial({ color: 0xeef6f2, transparent: true, opacity: 0.55, depthWrite: false });
  const corridorMat = new T.MeshBasicMaterial({ color: 0xd8c48f, transparent: true, opacity: 0.28, depthWrite: false });
  const ropeMat = new T.MeshStandardMaterial({ color: 0x8a6a44, roughness: 0.9 });
  const glareGeo = new T.PlaneGeometry(12, 3.2);
  glareGeo.rotateX(-Math.PI / 2);
  glareMesh = new T.Mesh(glareGeo, new T.MeshBasicMaterial({
    color: 0xffe9bb, transparent: true, opacity: 0.16, depthWrite: false,
  }));
  glareMesh.position.set(16, 0.06, 0);
  glareMesh.visible = false;
  scene.add(glareMesh);
  const RAIN_COUNT = 240;
  const rainGeo = new T.BoxGeometry(0.02, 0.55, 0.02);
  const rainMat = new T.MeshBasicMaterial({ color: 0xcfe0e8, transparent: true, opacity: 0.55 });
  rainMesh = new T.InstancedMesh(rainGeo, rainMat, RAIN_COUNT);
  rainMesh.visible = false;
  rainMesh.frustumCulled = false;
  scene.add(rainMesh);
  const rainDrops = [];
  {
    let seed = 490;
    const rnd = () => {
      seed = (seed * 1664525 + 1013904223) >>> 0;
      return seed / 4294967296;
    };
    for (let i = 0; i < RAIN_COUNT; i++) {
      rainDrops.push({
        x: -34 + rnd() * 52, y: rnd() * 14, z: -22 + rnd() * 44,
        speed: 8 + rnd() * 4,
      });
    }
  }
  const rainDummy = new T.Object3D();
  const foamPatches = [];
  const ropeMeshes = [];
  let ropeDisposed = 0; // #490 round2: regression counter for rebuild leaks
  let lanternMeshes = [];

  const hero = new T.Mesh(new T.OctahedronGeometry(heroRadius),
    new T.MeshBasicMaterial({ color: 0xffc972 }));
  hero.visible = false;
  scene.add(hero);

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
    overlay.el.before(canvas);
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
  let previousCatalog, anchorsByKey = new Map();
  let heroLabel = null, heroKey, heroName, heroPose = null, heroClusterTop = null;
  let heroRoofTop = null, heroSurfaceY = null, heroBounds = null;
  let avatarScreens = new Map();
  const characterMeshes = new Map();
  const creatureMeshes = new Map();
  const objectMeshes = new Map();
  const eventMarkersState = new Map();
  let currentBand = "far";
  let houseBoxes = [], pierDecks = [], clusterBoxes = [], rebuildCount = 0;
  let anchorsVisible = true;
  let formsSignature = "";
  let scatterBuilt = false;
  let scatterCounts = { trees: 0, rocks: 0 };
  let overlayDirty = false;
  let selectedKey = null;
  const objectFocusNodes = new Map();
  // #479 PR-4E: the route chip rect from the previous frame joins the label
  // fitting obstacles; the scoring list excludes it (chip avoids labels, then
  // labels avoid the chip on the next frame).
  let chipObstacle = null;
  let pinObstacle = null;
  let lastObstacles = [];
  let lastLabelRects = [];
  let lastHudRects = [];

  const aspectCompensation = () => cam.aspectCompensation();
  const effectiveDistance = () => cam.effectiveDistance();
  function updateCamera() {
    const position = cam.position();
    const center = cam.targetCenter();
    camera.position.set(position.x, position.y, position.z);
    camera.lookAt(center.x, center.y, center.z);
    camera.updateMatrixWorld();
  }

  function resize(w, h) {
    width = w;
    height = h;
    scale = Math.min(window.devicePixelRatio || 1, 1.5);
    camera.aspect = w / h;
    cam.setAspect(camera.aspect);
    camera.updateProjectionMatrix();
    renderer.setPixelRatio(scale);
    renderer.setSize(w, h, false);
    updateCamera();
  }

  function pointOnGround(x, y) {
    const ndc = ndcFromClient({ x, y }, canvas.getBoundingClientRect());
    if (!ndc) return null;
    ray.setFromCamera(ndc, camera);
    return ray.ray.intersectPlane(ground, new T.Vector3());
  }

  function shift(from, to) {
    if (!from || !to) return;
    if (cam.panGround(from, to)) updateCamera();
  }

  function zoom(factor, x, y) {
    const before = x === undefined ? null : pointOnGround(x, y);
    const changed = cam.zoom(factor);
    updateCamera();
    if (before && changed) shift(before, pointOnGround(x, y));
    return changed;
  }

  // Input controller (gesture arbitration: modal > card > scene).
  const input = createInputController({
    host,
    getCanvas: () => canvas,
    overlay,
    isCardOpen: () => Boolean(overlay.getCard())
      || Boolean(host.ownerDocument.getElementById?.("poi-card")),
    handlers: {
      screenToGround: (x, y) => (canvas ? pointOnGround(x, y) : null),
      panGround: shift,
      rotate(dx, dy) {
        cam.rotate(dx, dy);
        updateCamera();
      },
      zoomAt: (factor, x, y) => zoom(factor, x, y),
      atDistanceLimit: () => cam.atDistanceLimit(),
      isLensOpen,
      lensWheel(x, y) {
        if (!isLensOpen?.()) onLensRequest?.(getInteractionFrame({ x, y }), { x, y });
      },
      keyPan(dx, dy) {
        if (!canvas) return;
        const rect = canvas.getBoundingClientRect();
        const x = rect.left + width / 2, y = rect.top + height / 2;
        shift(pointOnGround(x, y), pointOnGround(x + dx, y + dy));
      },
      keyZoom: (factor) => zoom(factor),
      pickEntity: (x, y) => hitEntity({ x, y }, canvas?.getBoundingClientRect())?.entityId,
      onPickEntity: (key, x, y) => {
        onSelectEntity?.(key);
        onPicked?.(key, x, y);
      },
      onCanvasMiss: () => onBackgroundClick?.(),
      cancelContext: () => onCancelContext?.(),
      // #491: lens-mode gesture bridge (input owns consumption; the
      // runtime captures pixels + hit in one rendered frame).
      lensGuard: () => ({ cameraVersion: getCameraContract()?.version ?? null, frameRevision }),
      lensSelection: (start, end) => onLensSelection?.(start, end),
      lensCancel: (source) => onLensCancel?.(source),
    },
  });

  function syncOverlay() {
    if (!overlayDirty) return;
    overlayDirty = false;
    const kids = [];
    for (const anchor of anchorsByKey.values()) kids.push(anchor.pin, anchor.node);
    for (const rec of characterMeshes.values()) kids.push(rec.label);
    for (const rec of creatureMeshes.values()) kids.push(rec.label);
    if (heroLabel) kids.push(heroLabel);
    for (const marker of eventMarkersState.values()) kids.push(marker.node);
    for (const node of objectFocusNodes.values()) kids.push(node);
    overlay.sync(kids);
  }

  function applyBandToScene() {
    const vis = bandVisibility(currentBand);
    anchorsVisible = vis.anchors;
    clusters.visible = vis.clusters;
    houses.visible = vis.houses;
    scatterGroup.visible = vis.props;
    objectGroup.visible = vis.props;
    detailGroup.visible = vis.characterDetail;
    objectDetail.visible = vis.objectDetail;
    ropeGroup.visible = vis.characterDetail; // #490: rope is near-only
  }

  function applyLodBand(band) {
    if (!band || band === currentBand) return;
    currentBand = band;
    applyBandToScene();
    placeHero();
  }

  function box(group, material, x, y, z, width, height, depth) {
    const mesh = new T.Mesh(unitBox, material);
    mesh.scale.set(width, height, depth);
    mesh.position.set(x, y, z);
    group.add(mesh);
    return mesh;
  }

  const within = (x, z, mesh, halfW = mesh.scale.x / 2, halfD = mesh.scale.z / 2) =>
    Math.abs(x - mesh.position.x) <= halfW && Math.abs(z - mesh.position.z) <= halfD;
  const meshTop = (mesh) => mesh.position.y + mesh.scale.y / 2;

  function surfaceY(x, z) {
    // Sample the heightfield actually drawn, not the legacy fixed-height dock.
    let y = H(x, z);
    for (const { group, top } of clusterBoxes) {
      if (within(x, z, group)) y = Math.max(y, top);
    }
    for (const { deck } of pierDecks) {
      if (within(x, z, deck)) y = Math.max(y, meshTop(deck));
    }
    return y;
  }

  function rebuildForms(locations) {
    const signature = JSON.stringify((locations || []).map(
      (l) => [l.id, l.type, l.x, l.y, l.parent_id]));
    if (signature === formsSignature) return false;
    formsSignature = signature;
    clusters.clear();
    houses.clear();
    foamGroup.clear();
    // #490 round2 MAJOR-1: rope TubeGeometry is per-rebuild (not shared) —
    // dispose every old rope geometry before clearing, or each forms
    // rebuild leaks one GPU geometry. Foam/corridor/windows use shared
    // geometries (foamGeo/unitBox/windowGeo) and must NOT be disposed here.
    for (const rope of ropeMeshes) { rope.geometry.dispose(); ropeDisposed += 1; }
    ropeGroup.clear();
    corridorGroup.clear();
    foamPatches.length = 0;
    ropeMeshes.length = 0;
    lanternMeshes = [];
    if (lanternLight) { scene.remove(lanternLight); lanternLight = null; }
    houseBoxes = [];
    clusterBoxes = [];
    pierDecks = [];
    for (const form of formDescriptors(locations)) {
      const baseY = H(form.x, form.z);
      if (form.kind === "house") {
        const group = new T.Group();
        const body = new T.Mesh(unitBox, materials.plaster);
        body.scale.set(form.width, form.height, form.depth);
        body.position.y = baseY + form.height / 2;
        const roofH = form.height * 0.45;
        const roof = new T.Mesh(roofGeo, materials.roof);
        roof.scale.set(form.width * 1.15, roofH, form.depth * 1.15);
        roof.position.y = baseY + form.height;
        body.userData.lensSurface = { surfaceKind: "structure", surfacePart: "house", locationId: form.locationId };
        roof.userData.lensSurface = { surfaceKind: "structure", surfacePart: "roof", locationId: form.locationId };
        group.add(body, roof);
        // #490 D1: warm emissive windows on the frontage (+Z) wall.
        for (const wx of [-form.width * 0.22, form.width * 0.22]) {
          const win = new T.Mesh(windowGeo, materials.window);
          win.position.set(wx, baseY + form.height * 0.55, form.depth / 2 + 0.02);
          group.add(win);
        }
        group.position.set(form.x, 0, form.z);
        houses.add(group);
        houseBoxes.push({
          locationId: form.locationId, group, body, roof,
          halfW: form.width / 2, halfD: form.depth / 2,
          top: roof.position.y + roofH,
        });
      } else if (form.kind === "pier") {
        const bottom = baseY + 0.04;
        const deck = box(clusters, materials.dock, form.x + form.length / 2,
          bottom + 0.13, form.z, form.length, 0.26, form.width);
        deck.userData.lensSurface = { surfaceKind: "deck", surfacePart: "deck", locationId: form.locationId };
        const pilings = [];
        const water = ocean.position.y;
        const edge = form.shore - form.x;
        const halfWidth = form.width / 2;
        // Outer side faces, proud of the deck edge, in lit timber.
        const lateral = halfWidth + 0.06;
        const thickness = 0.24;
        for (const dx of [edge + 0.45, Math.max(form.length / 2, edge + 0.9), form.length - 0.4]) {
          for (const side of [-1, 1]) {
            const pilingMesh = box(clusters, materials.piling, form.x + dx,
              (bottom + water) / 2, form.z + side * lateral, thickness, bottom - water, thickness);
            pilingMesh.userData.lensSurface = { surfaceKind: "piling", surfacePart: "piling", locationId: form.locationId };
            pilings.push(pilingMesh);
          }
        }
        pierDecks.push({ locationId: form.locationId, deck, pilings, shore: form.shore,
          halfWidth, lateral, thickness });
        // #490 D1: pooled foam rings at the ACTUAL piling coordinates.
        for (const p of pilings) {
          const foam = new T.Mesh(foamGeo, foamMat);
          foam.position.set(p.position.x, water + 0.05, p.position.z);
          foamGroup.add(foam);
          foamPatches.push(foam);
        }
        // #490 D1: near-only rope sagging between the water-side pilings.
        const ropePilings = pilings.filter((p) => p.position.z > form.z);
        if (ropePilings.length >= 2) {
          const pts = [];
          ropePilings.forEach((p, i) => {
            pts.push(new T.Vector3(p.position.x, bottom + 0.18, p.position.z));
            if (i < ropePilings.length - 1) {
              const q = ropePilings[i + 1];
              pts.push(new T.Vector3((p.position.x + q.position.x) / 2,
                bottom - 0.08, (p.position.z + q.position.z) / 2));
            }
          });
          const ropeGeo = new T.TubeGeometry(new T.CatmullRomCurve3(pts), 16, 0.035, 5, false);
          const rope = new T.Mesh(ropeGeo, ropeMat);
          ropeGroup.add(rope);
          ropeMeshes.push(rope);
        }
        // #490 D1: pier lantern at the deck head + sheltered workbench
        // canopy on the landward row (the rain work slot).
        const deckTop = bottom + 0.26;
        const post = box(clusters, materials.woodDark, form.x + 0.3, deckTop + 0.8, form.z - 1.0, 0.09, 1.6, 0.09);
        const lamp = new T.Mesh(lanternGeo, materials.lantern);
        lamp.position.set(form.x + 0.3, deckTop + 1.68, form.z - 1.0);
        clusters.add(lamp);
        lanternMeshes.push(lamp, post);
        if (!lanternLight) {
          lanternLight = new T.PointLight(0xffc06a, 0, 7, 2);
          scene.add(lanternLight);
        }
        lanternLight.position.copy(lamp.position);
        const benchX = form.x + 0.4, benchZ = form.z - 0.48;
        box(clusters, materials.wood, benchX, deckTop + 0.35, benchZ, 1.5, 0.7, 0.8);
        for (const px of [-0.65, 0.65]) for (const pz of [-0.45, 0.45]) {
          box(clusters, materials.woodDark, benchX + px, deckTop + 0.85, benchZ + pz, 0.08, 1.7, 0.08);
        }
        box(clusters, materials.roof, benchX, deckTop + 1.78, benchZ, 1.9, 0.09, 1.4);
        // Broad water glare sits just past the deck end.
        glareMesh.position.set(form.x + form.length + 5, water + 0.08, form.z);
        glareMesh.visible = true;
      } else {
        const group = box(clusters, materials.wood, form.x, baseY + form.height / 2,
          form.z, form.width, form.height, form.depth);
        group.userData.lensSurface = { surfaceKind: "structure", surfacePart: "cluster", locationId: form.locationId };
        clusterBoxes.push({ group, top: meshTop(group) });
      }
    }
    // #490 D1: ground corridor tint along garden/trail/station/pier anchors
    // (settlement -> garden -> trail -> station -> pier), following terrain.
    {
      const byType = new Map();
      for (const loc of locations || []) {
        if (loc && loc.type) byType.set(String(loc.type), loc);
      }
      const formById = new Map();
      for (const f of formDescriptors(locations)) formById.set(String(f.locationId), f);
      const chain = ["settlement", "garden", "trail", "station", "pier"]
        .map((t) => byType.get(t)).filter(Boolean)
        .map((loc) => formById.get(String(loc.id)) || null).filter(Boolean);
      for (let i = 0; i + 1 < chain.length; i++) {
        const a = chain[i], b = chain[i + 1];
        const mx = (a.x + b.x) / 2, mz = (a.z + b.z) / 2;
        const len = Math.hypot(b.x - a.x, b.z - a.z);
        if (!(len > 0.1)) continue;
        const seg = new T.Mesh(unitBox, corridorMat);
        seg.scale.set(len, 0.04, 1.1);
        seg.position.set(mx, surfaceY(mx, mz) + 0.05, mz);
        seg.rotation.y = -Math.atan2(b.z - a.z, b.x - a.x);
        corridorGroup.add(seg);
      }
    }
    applyBandToScene();
    return true;
  }

  function buildScatter() {
    if (scatterBuilt) return;
    scatterBuilt = true;
    const avoid = [...anchorsByKey.values()].map(
      (a) => ({ x: a.position.x, z: a.position.z, r: 4 }));
    const items = scatterItems({
      seed: 479, count: 48, minX: -46, maxX: 4, minZ: -26, maxZ: 26,
      types: ["tree", "tree", "rock"], avoid,
    });
    const trees = items.filter((it) => it.kind === "tree");
    const rocks = items.filter((it) => it.kind === "rock");
    const dummy = new T.Object3D();
    const treeGeo = new T.ConeGeometry(0.55, 1.7, 6);
    if (trees.length) {
      const mesh = new T.InstancedMesh(treeGeo, materials.leaf, trees.length);
      trees.forEach((it, i) => {
        dummy.position.set(it.x, floor(it.x, it.z) + 0.85 * it.scale, it.z);
        dummy.rotation.set(0, it.rot, 0);
        dummy.scale.set(it.scale, it.scale, it.scale);
        dummy.updateMatrix();
        mesh.setMatrixAt(i, dummy.matrix);
      });
      mesh.instanceMatrix.needsUpdate = true;
      scatterGroup.add(mesh);
      scatterCounts.trees = trees.length;
      scatterGeos.push({ mesh, geo: treeGeo });
    } else treeGeo.dispose();
    const rockGeo = new T.IcosahedronGeometry(0.42, 0);
    if (rocks.length) {
      const mesh = new T.InstancedMesh(rockGeo, materials.stone, rocks.length);
      rocks.forEach((it, i) => {
        dummy.position.set(it.x, floor(it.x, it.z) + 0.22 * it.scale, it.z);
        dummy.rotation.set(it.rot, it.rot * 0.5, 0);
        dummy.scale.set(it.scale, it.scale * 0.7, it.scale);
        dummy.updateMatrix();
        mesh.setMatrixAt(i, dummy.matrix);
      });
      mesh.instanceMatrix.needsUpdate = true;
      scatterGroup.add(mesh);
      scatterCounts.rocks = rocks.length;
      scatterGeos.push({ mesh, geo: rockGeo });
    } else rockGeo.dispose();
  }

  function objectMaterialFor(type) {
    const t = String(type || "");
    if (t.includes("bread")) return materials.bread;
    if (t.includes("crate") || t.includes("wood")) return materials.crate;
    if (t.includes("gold") || t.includes("keepsake")) return materials.gold;
    return materials.object;
  }

  function clearFrontage(x, z, pad, anchor) {
    // Minimal exit from any house footprint: nearest side wins (ties prefer
    // frontage +Z), unless that leaves the own-plot radius; never wander south
    // through one house into another pocket.
    let px = x, pz = z;
    for (let pass = 0; pass < 4; pass++) {
      let moved = false;
      for (const { group, halfW, halfD } of houseBoxes) {
        const limitX = halfW + pad, limitZ = halfD + pad;
        if (Math.abs(px - group.position.x) >= limitX
            || Math.abs(pz - group.position.z) >= limitZ) continue;
        const exits = [
          { x: px, z: group.position.z + limitZ },
          { x: px, z: group.position.z - limitZ },
          { x: group.position.x + limitX, z: pz },
          { x: group.position.x - limitX, z: pz },
        ].map((c) => ({ ...c, d: Math.hypot(c.x - px, c.z - pz) }))
          .sort((a, b) => a.d - b.d || a.x - b.x || a.z - b.z);
        const allowed = anchor
          ? exits.filter((c) => Math.hypot(c.x - anchor.x, c.z - anchor.z) <= 2.5 + 1e-9)
          : [];
        const pick = (allowed.length ? allowed : exits)[0];
        px = pick.x;
        pz = pick.z;
        moved = true;
      }
      if (!moved) break;
    }
    return [px, pz];
  }

  const plotAnchor = (data) => Number.isFinite(data?.anchorX) && Number.isFinite(data?.anchorZ)
    ? { x: data.anchorX, z: data.anchorZ } : null;

  function placeOccupant(rec) {
    const { role } = rec.data;
    const [x, z] = clearFrontage(rec.data.x, rec.data.z, 0.2, plotAnchor(rec.data));
    const y = surfaceY(x, z);
    rec.mesh.position.set(x, y + (role === "player" ? 0.55 : 0.58 * 0.77), z);
    rec.detail.position.set(x, y + 0.05, z);
    rec.base.position.copy(rec.detail.position);
  }

  /* #477 PR-6: Exila avatar — elongated body sphere, head sphere, cone ears,
     striped torus tail (canvas texture) and light paw boxes. Shared materials
     and geometries live for the renderer lifetime (one palette entry, no
     per-entity texture disposal while cached bindings still reference it). */
  let exilaShared = null;

  function exilaResources() {
    if (exilaShared) return exilaShared;
    const fur = new T.MeshStandardMaterial({ color: 0xd8ceb6, roughness: 0.85 });
    const furDark = new T.MeshStandardMaterial({ color: 0xa86c3c, roughness: 0.85 });
    const light = new T.MeshStandardMaterial({
      color: 0xfff6e2, emissive: 0xffe9bf, emissiveIntensity: 0.6, roughness: 0.75,
    });
    // Tail: alternating dark/light tabby bands along the tube length.
    const tailCanvas = document.createElement("canvas");
    tailCanvas.width = 128;
    tailCanvas.height = 16;
    const tctx = tailCanvas.getContext("2d");
    if (tctx) {
      for (let i = 0; i < 8; i += 1) {
        tctx.fillStyle = i % 2 === 0 ? "#e6dcc4" : "#3f352c";
        tctx.fillRect(i * 16, 0, 16, 16);
      }
    }
    const tailTexture = new T.CanvasTexture(tailCanvas);
    if (T.SRGBColorSpace !== undefined) tailTexture.colorSpace = T.SRGBColorSpace;
    const tailMaterial = new T.MeshStandardMaterial({
      map: tailTexture, roughness: 0.85,
    });
    // Head face (u=0.5 is +X, the cat's facing direction): light muzzle
    // patch, nose, eye patches + eyes, forehead tabby stripes.
    const headCanvas = document.createElement("canvas");
    headCanvas.width = 256;
    headCanvas.height = 256;
    const hctx = headCanvas.getContext("2d");
    if (hctx) {
      hctx.fillStyle = "#c2b498";
      hctx.fillRect(0, 0, 256, 256);
      // Canvas y maps polar theta from the sphere top (y=0) to bottom
      // (y=256). Features sit at theta ~35-75 deg (y 55-115) so the face
      // reads from the high-pitch camera; forehead stripes sit above eyes.
      hctx.fillStyle = "#4a3f35";
      for (const sx of [92, 114, 136, 158]) hctx.fillRect(sx, 30, 14, 26);
      hctx.fillStyle = "#6b5d4c";
      for (const ex of [94, 162]) {
        hctx.beginPath();
        hctx.ellipse(ex, 76, 24, 14, 0, 0, Math.PI * 2);
        hctx.fill();
      }
      hctx.fillStyle = "#1f252d";
      for (const ex of [94, 162]) {
        hctx.beginPath();
        hctx.ellipse(ex, 76, 10, 11, 0, 0, Math.PI * 2);
        hctx.fill();
      }
      hctx.fillStyle = "#fff6e0";
      hctx.beginPath();
      hctx.ellipse(128, 100, 56, 16, 0, 0, Math.PI * 2);
      hctx.fill();
      hctx.fillStyle = "#2a2f37";
      hctx.beginPath();
      hctx.moveTo(118, 88);
      hctx.lineTo(138, 88);
      hctx.lineTo(128, 100);
      hctx.closePath();
      hctx.fill();
      hctx.strokeStyle = "#5a4a3a";
      hctx.lineWidth = 3;
      hctx.beginPath();
      hctx.moveTo(128, 100);
      hctx.lineTo(128, 109);
      hctx.moveTo(128, 109);
      hctx.quadraticCurveTo(117, 114, 110, 108);
      hctx.moveTo(128, 109);
      hctx.quadraticCurveTo(139, 114, 146, 108);
      hctx.stroke();
    }
    const headTexture = new T.CanvasTexture(headCanvas);
    if (T.SRGBColorSpace !== undefined) headTexture.colorSpace = T.SRGBColorSpace;
    const headMaterial = new T.MeshStandardMaterial({
      map: headTexture, roughness: 0.85,
    });
    const bodyGeo = new T.SphereGeometry(0.3, 16, 12);
    const headGeo = new T.SphereGeometry(0.33, 18, 14);
    const earGeo = new T.ConeGeometry(0.23, 0.56, 4);
    const tailCurve = new T.CatmullRomCurve3([
      new T.Vector3(0, 0.5, -0.82),
      new T.Vector3(0.3, 0.52, -0.68),
      new T.Vector3(0.64, 0.68, -0.24),
      new T.Vector3(0.92, 0.92, 0.2),
      new T.Vector3(1.02, 1.2, 0.52),
      new T.Vector3(0.88, 1.44, 0.72),
    ]);
    const tailGeo = new T.TubeGeometry(tailCurve, 36, 0.12, 8, false);
    const pawGeo = new T.BoxGeometry(0.32, 0.176, 0.256);
    exilaShared = {
      fur, furDark, light, tailMaterial, tailTexture, headMaterial, headTexture,
      bodyGeo, headGeo, earGeo, tailGeo, pawGeo,
      dispose() {
        for (const m of [fur, furDark, light, tailMaterial, headMaterial]) m.dispose();
        tailTexture.dispose();
        headTexture.dispose();
        for (const g of [bodyGeo, headGeo, earGeo, tailGeo, pawGeo]) g.dispose();
      },
    };
    return exilaShared;
  }

  function createExilaAvatar(key) {
    const {
      fur, furDark, light, tailMaterial, headMaterial,
      bodyGeo, headGeo, earGeo, tailGeo, pawGeo,
    } = exilaResources();
    const group = new T.Group();
    // The cat's local face is +Z; render() yaws the group at the camera each
    // frame so the muzzle/ears read from any orbit angle.
    const body = new T.Mesh(bodyGeo, fur);
    body.scale.set(1.25, 1.3, 3.1);   // ~1.9 unit long body
    body.position.set(0, 0.48, 0);
    const head = new T.Mesh(headGeo, headMaterial);
    head.position.set(0, 0.9, 1.12);
    // Sphere UV u=0.5 (muzzle centre) is +X locally — rotate the head so the
    // texture front faces the group's +Z facing direction.
    head.rotation.y = -Math.PI / 2;
    const earL = new T.Mesh(earGeo, furDark);
    earL.position.set(0.42, 1.52, 1.12);
    earL.rotation.z = -0.32;
    const earR = new T.Mesh(earGeo, furDark);
    earR.position.set(-0.42, 1.52, 1.12);
    earR.rotation.z = 0.32;
    const tail = new T.Mesh(tailGeo, tailMaterial);
    // Front paws sit at the chest front beside/below the head so the
    // high-pitch mobile framing shows them (ground-level paws would be hidden
    // behind the frontage roof). Rear paws stay on the ground.
    const paws = [
      [0.52, 0.3, 1.15], [-0.52, 0.3, 1.15], [0.15, 0.085, -0.55], [-0.15, 0.085, -0.55],
    ].map(([px, py, pz]) => {
      const paw = new T.Mesh(pawGeo, light);
      paw.position.set(px, py, pz);
      return paw;
    });
    const meshes = [body, head, earL, earR, tail, ...paws];
    // #491: front paws carry the paw_key detail (D5); other parts name
    // themselves for creature_part envelopes.
    const lensParts = ["body", "head", "ear", "ear", "tail", "paw_key", "paw_key", "paw", "paw"];
    meshes.forEach((part, index) => {
      part.userData.entityKey = key;
      part.userData.lensPart = lensParts[index] || "body";
      group.add(part);
    });
    return {
      group, meshes, mesh: body,
      dispose() { group.removeFromParent(); },
    };
  }

  function creaturePoint(rec) {
    return {
      x: rec.group.position.x, y: rec.group.position.y + 0.8,
      z: rec.group.position.z,
    };
  }

  function projectCreaturePoints(rec, localPoints) {
    if (!rec) return null;
    const g = rec.group.position;
    const yaw = rec.group.rotation.y;
    const cos = Math.cos(yaw), sin = Math.sin(yaw);
    const pts = [];
    for (const [lx, ly, lz] of localPoints) {
      const wx = g.x + lx * cos + lz * sin;
      const wz = g.z - lx * sin + lz * cos;
      const p = project({ x: wx, y: g.y + ly, z: wz });
      if (p) pts.push(p);
    }
    if (!pts.length) return null;
    return {
      left: Math.min(...pts.map(p => p.x)), right: Math.max(...pts.map(p => p.x)),
      top: Math.min(...pts.map(p => p.y)), bottom: Math.max(...pts.map(p => p.y)),
    };
  }

  function creatureHeadBounds(rec) {
    return projectCreaturePoints(rec, [
      [0.7, 0.9, 1.12], [-0.7, 0.9, 1.12], [0, 1.86, 1.12], [0, 0.57, 1.12],
      [0, 0.9, 1.45], [0, 1.62, 1.3], [0.72, 1.78, 1.12], [-0.72, 1.78, 1.12],
    ]);
  }

  function creaturePawsBounds(rec) {
    // Visible front paws only (rear paws are occluded under the body in the
    // high-pitch front view and would skew the card-clearance rect).
    const pts = [];
    for (const [cx, cz] of [[0.52, 1.15], [-0.52, 1.15]]) {
      for (const dx of [-0.16, 0.16]) {
        for (const dz of [-0.128, 0.128]) {
          pts.push([cx + dx, 0.212, cz + dz], [cx + dx, 0.388, cz + dz]);
        }
      }
    }
    return projectCreaturePoints(rec, pts);
  }

  /* Tight rotated cat silhouette bounds (head/ears + paws); the lateral tail
     is reserved as per-point obstacle rects so its lateral arc does not
     inflate the vertical top used for the ear-anchored label. */
  function creatureWorldBounds(rec) {
    const head = creatureHeadBounds(rec);
    const paws = creaturePawsBounds(rec);
    if (!head) return paws;
    if (!paws) return head;
    // Visible silhouette top is the ear tips: rear paws project above the
    // head only because they are further from the camera and are occluded by
    // the body, so they never lift the bounds top.
    return {
      left: Math.min(head.left, paws.left), right: Math.max(head.right, paws.right),
      top: head.top, bottom: Math.max(head.bottom, paws.bottom),
    };
  }

  function creatureTailRects(rec) {
    const pts = [[0, 0.5, -0.82], [0.3, 0.52, -0.68], [0.64, 0.68, -0.24],
      [0.92, 0.92, 0.2], [1.02, 1.2, 0.52], [0.88, 1.44, 0.72]];
    const r = 0.14;
    const rects = [];
    for (const [tx, ty, tz] of pts) {
      const b = projectCreaturePoints(rec, [
        [tx - r, ty - r, tz - r], [tx + r, ty - r, tz - r],
        [tx - r, ty + r, tz - r], [tx + r, ty + r, tz - r],
        [tx - r, ty - r, tz + r], [tx + r, ty - r, tz + r],
        [tx - r, ty + r, tz + r], [tx + r, ty + r, tz + r],
      ]);
      if (b) rects.push(b);
    }
    return rects;
  }

  function placeCreature(rec) {
    // Full exila footprint (body + head + lateral tail reach) clears house
    // walls with a 2.0 pad so the tail arc never intersects a building.
    const [x, z] = clearFrontage(rec.data.x, rec.data.z, 2.0);
    rec.group.position.set(x, surfaceY(x, z), z);
  }

  /* Face the cat at the camera azimuth every frame (local face is +Z). */
  function faceCreaturesToCamera() {
    if (!creatureMeshes.size) return;
    const eye = cam.position();
    for (const rec of creatureMeshes.values()) {
      const p = rec.group.position;
      rec.group.rotation.y = Math.atan2(eye.x - p.x, eye.z - p.z);
    }
  }

  function placeObject(rec) {
    const [x, z] = clearFrontage(rec.data.x, rec.data.z, 0.2, plotAnchor(rec.data));
    rec.mesh.position.set(x, surfaceY(x, z) + rec.mesh.scale.y / 2, z);
    rec.edge.position.copy(rec.mesh.position);
    rec.edge.position.y += rec.mesh.scale.x * 0.35;
  }

  /* Apply reconciled entity ops (pure registry output). Interactive entities
     keep individual meshes + stable keys; only decorative scatter is batched. */
  function applyEntityOps(ops, context = {}) {
    const formsChanged = context.locations && rebuildForms(context.locations);
    let anchorsChanged = false;
    for (const op of ops || []) {
      const key = op.key;
      if (key.startsWith("location:")) {
        if (op.op === "remove") {
          const rec = anchorsByKey.get(key);
          if (rec) {
            rec.node.remove(); rec.pin.remove();
            anchorsByKey.delete(key);
            anchorsChanged = true;
          }
          continue;
        }
        const data = op.entity.data;
        let rec = anchorsByKey.get(key);
        if (!rec) {
          const id = String(data.id);
          const node = overlay.createLabel(key, data.name || `#${id}`);
          const pin = document.createElement("span");
          pin.className = "world3d-pin";
          pin.dataset.pin = key;
          pin.setAttribute("aria-hidden", "true");
          pin.hidden = true;
          rec = { id, key, name: data.name, node, pin, position: new T.Vector3() };
          anchorsByKey.set(key, rec);
          anchorsChanged = true;
        } else if (rec.name !== data.name) {
          rec.name = data.name;
          rec.node.textContent = data.name || `#${data.id}`;
        }
        rec.position.set(data.x, surfaceY(data.x, data.z) + 0.1, data.z);
      } else if (key.startsWith("character:")) {
        if (op.op === "remove" || op.entity?.data?.role === "hero") {
          const rec = characterMeshes.get(key);
          if (rec) {
            avatarGroup.remove(rec.mesh);
            avatarGroup.remove(rec.base);
            detailGroup.remove(rec.detail);
            rec.label.remove();
            characterMeshes.delete(key);
            overlayDirty = true;
          }
          continue;
        }
        const data = op.entity.data;
        let rec = characterMeshes.get(key);
        if (!rec) {
          const mesh = new T.Mesh(avatarGeo, materials.npc);
          mesh.userData.entityKey = key;
          const detail = new T.Mesh(detailGeo, materials.gold);
          const base = new T.Mesh(detailGeo, materials.npc);
          base.scale.setScalar(0.57);
          rec = { mesh, base, detail, data,
            label: overlay.createLabel(key, data.name, "occupant") };
          avatarGroup.add(mesh, base);
          detailGroup.add(detail);
          characterMeshes.set(key, rec);
          overlayDirty = true;
        } else if (op.op === "rebuild") {
          rebuildCount += 1;
        }
        const player = data.role === "player";
        const size = player ? 1 : 0.77;
        rec.mesh.geometry = player ? playerGeo : avatarGeo;
        rec.mesh.material = player ? materials.character : materials.npc;
        rec.mesh.scale.setScalar(size);
        rec.base.visible = !player;
        rec.detail.material = rec.mesh.material;
        rec.detail.scale.setScalar(size);
        rec.label.textContent = data.name;
        rec.label.setAttribute("aria-label", `Житель: ${data.name}`);
        rec.data = data;
        placeOccupant(rec);
      } else if (key.startsWith("creature:")) {
        if (op.op === "remove") {
          const rec = creatureMeshes.get(key);
          if (rec) {
            rec.dispose();
            rec.label.remove();
            creatureMeshes.delete(key);
            overlayDirty = true;
          }
          continue;
        }
        const data = op.entity.data;
        let rec = creatureMeshes.get(key);
        if (!rec) {
          const built = createExilaAvatar(key);
          rec = {
            group: built.group, meshes: built.meshes, mesh: built.mesh,
            dispose: built.dispose, data,
            label: overlay.createLabel(key, data.name, "character"),
          };
          creatureGroup.add(rec.group);
          creatureMeshes.set(key, rec);
          overlayDirty = true;
        }
        rec.data = data;
        rec.label.textContent = data.name;
        // Center-anchored for the Exila label (the generic occupant transform
        // offsets +18px down) so label-fit geometry matches its real rect.
        rec.label.style.transform = "translate(-50%, -50%)";
        rec.label.setAttribute("aria-label", `Персонаж: ${data.name}`);
        placeCreature(rec);
      } else if (key.startsWith("object:")) {
        if (op.op === "remove") {
          const rec = objectMeshes.get(key);
          if (rec) {
            objectGroup.remove(rec.mesh);
            objectDetail.remove(rec.edge);
            objectMeshes.delete(key);
          }
          const focus = objectFocusNodes.get(key);
          if (focus) {
            focus.remove();
            objectFocusNodes.delete(key);
            overlayDirty = true;
          }
          continue;
        }
        const data = op.entity.data;
        let rec = objectMeshes.get(key);
        if (!rec) {
          const mesh = new T.Mesh(unitBox, objectMaterialFor(data.objectType));
          mesh.userData.entityKey = key;
          const edge = new T.Mesh(unitBox, materials.woodDark);
          rec = { mesh, edge, data };
          objectGroup.add(mesh);
          objectDetail.add(edge);
          objectMeshes.set(key, rec);
        } else if (op.op === "rebuild") {
          rebuildCount += 1;
          rec.mesh.material = objectMaterialFor(data.objectType);
        }
        rec.data = data;
        let focus = objectFocusNodes.get(key);
        if (!focus) {
          focus = overlay.createObjectFocus(key, data.name || data.objectType || key);
          objectFocusNodes.set(key, focus);
          overlayDirty = true;
        }
        focus.textContent = data.name || data.objectType || key;
        focus.setAttribute("aria-label",
          `Предмет: ${data.name || data.objectType || key}`);
        const s = data.objectType?.includes("shed") ? 0.95 : 0.74;
        rec.mesh.scale.set(s, s * 1.15, s);
        rec.edge.visible = data.objectType?.includes("crate") || false;
        rec.edge.scale.set(s * 1.03, s * 0.17, s * 1.03);
        placeObject(rec);
      }
    }
    if (formsChanged) {
      for (const { position: p } of anchorsByKey.values()) p.y = surfaceY(p.x, p.z) + 0.1;
      for (const rec of characterMeshes.values()) placeOccupant(rec);
      for (const rec of creatureMeshes.values()) placeCreature(rec);
      for (const rec of objectMeshes.values()) placeObject(rec);
    }
    if (scatterBuilt === false && anchorsByKey.size) buildScatter();
    if (anchorsChanged) overlayDirty = true;
    applyBandToScene();
    syncOverlay();
  }

  function applyEventMarkers(markers) {
    const next = new Map();
    for (const marker of markers || []) {
      const key = String(marker.locationId);
      let rec = eventMarkersState.get(key);
      if (!rec) {
        const node = document.createElement("span");
        node.className = "world3d-event-marker";
        node.setAttribute("aria-hidden", "true");
        node.dataset.locationId = key;
        node.hidden = true;
        rec = { node, data: marker };
        eventMarkersState.set(key, rec);
        overlayDirty = true;
      }
      rec.data = marker;
      rec.node.textContent = marker.count > 1 ? String(marker.count) : "!";
      rec.node.title = marker.title || "";
      rec.node.classList.toggle("critical", Boolean(marker.critical));
      next.set(key, rec);
    }
    for (const [key, rec] of [...eventMarkersState]) {
      if (!next.has(key)) {
        rec.node.remove();
        eventMarkersState.delete(key);
        overlayDirty = true;
      }
    }
    syncOverlay();
  }

  function applyHero(self, pose) {
    const name = self?.name || "Ваш персонаж";
    if (heroKey !== self?.id || heroName !== name) {
      heroLabel?.remove();
      heroName = name;
      heroKey = self?.id;
      if (heroKey !== undefined) hero.userData.entityKey = `character:${heroKey}`;
      heroLabel = self
        ? overlay.createLabel(`character:${heroKey}`, name, "character") : null;
      if (heroLabel) overlayDirty = true;
    }
    heroPose = pose;
    hero.visible = Boolean(pose);
    placeHero();
    if (heroLabel && !pose) heroLabel.hidden = true;
    syncOverlay();
  }

  function placeHero() {
    if (!heroPose) return;
    const { x, z } = heroPose;
    heroSurfaceY = surfaceY(x, z);
    const roofTops = houses.visible
      ? houseBoxes.filter(({ group, halfW, halfD }) => within(x, z, group, halfW, halfD))
        .map(box => box.top) : [];
    heroRoofTop = roofTops.length ? Math.max(...roofTops) : null;
    heroClusterTop = Math.max(heroSurfaceY, ...roofTops);
    const bottom = Math.max(heroSurfaceY, (heroRoofTop ?? -Infinity) + 0.35);
    hero.position.set(x, bottom + heroRadius, z);
  }

  function project(position) {
    projected.copy(position).project(camera);
    if (projected.z < -1 || projected.z > 1
        || Math.abs(projected.x) > 0.94 || Math.abs(projected.y) > 0.94) return null;
    return { x: Math.round((1 + projected.x) * width / 2),
      y: Math.round((1 - projected.y) * height / 2) };
  }

  function projectHeroBounds() {
    const box = { left: Infinity, top: Infinity, right: -Infinity, bottom: -Infinity };
    const p = hero.position;
    for (const [dx, dy, dz] of heroAxes) {
      projected.set(p.x + dx * heroRadius, p.y + dy * heroRadius, p.z + dz * heroRadius)
        .project(camera);
      const x = (1 + projected.x) * width / 2;
      const y = (1 - projected.y) * height / 2;
      box.left = Math.min(box.left, x - 2);
      box.right = Math.max(box.right, x + 2);
      box.top = Math.min(box.top, y - 2);
      box.bottom = Math.max(box.bottom, y + 2);
    }
    return box;
  }

  function projectExtents(center, extents, pad = 2) {
    const box = { left: Infinity, top: Infinity, right: -Infinity, bottom: -Infinity };
    for (const [dx, dy, dz] of [[0, 0, 0], ...extents]) {
      projected.set(center.x + dx, center.y + dy, center.z + dz).project(camera);
      const x = (1 + projected.x) * width / 2;
      const y = (1 - projected.y) * height / 2;
      box.left = Math.min(box.left, x - pad);
      box.right = Math.max(box.right, x + pad);
      box.top = Math.min(box.top, y - pad);
      box.bottom = Math.max(box.bottom, y + pad);
    }
    return box;
  }

  function bodyExtents(rec) {
    if (rec.data && rec.data.role === "exila") {
      return [[1.3, 0, 0], [-0.8, 0, 0], [0, 1.05, 0], [0, -0.9, 0],
        [0, 0, 1.45], [0, 0, -1.25]];
    }
    const player = rec.data.role === "player";
    const s = rec.mesh.scale.x;
    const rx = (player ? 0.49 : 0.58) * s;
    const ry = (player ? 0.55 : 0.58) * s;
    return [[rx, 0, 0], [-rx, 0, 0], [0, ry, 0], [0, -ry, 0], [0, 0, rx], [0, 0, -rx]];
  }

  const unionBox = (a, b) => (!a ? b : !b ? a : {
    left: Math.min(a.left, b.left), right: Math.max(a.right, b.right),
    top: Math.min(a.top, b.top), bottom: Math.max(a.bottom, b.bottom),
  });

  /* #479 PR-4F: projected screen footprint of a selected entity (overlay-
     local pixels). The pier uses its whole deck + piling width; houses use
     their footprint; other entities a bounded box around their mesh. */
  function entityFootprintRect(key) {
    if (!key) return null;
    if (key.startsWith("location:")) {
      const id = key.slice("location:".length);
      const pier = pierDecks.find((p) => String(p.locationId) === id);
      if (pier) {
        const deck = pier.deck;
        const hx = deck.scale.x / 2;
        const hy = deck.scale.y / 2;
        const hz = Math.max(deck.scale.z / 2, pier.lateral + pier.thickness / 2);
        const center = { x: deck.position.x, y: deck.position.y, z: deck.position.z };
        const ext = [];
        for (const sx of [-hx, hx]) for (const sy of [-hy, hy]) for (const sz of [-hz, hz]) {
          ext.push([sx, sy, sz]);
        }
        return projectExtents(center, ext, 0);
      }
      let out = null;
      for (const house of houseBoxes.filter((h) => String(h.locationId) === id)) {
        const center = { x: house.group.position.x, y: 0, z: house.group.position.z };
        const ext = [];
        for (const sx of [-house.halfW, house.halfW]) {
          for (const sz of [-house.halfD, house.halfD]) {
            ext.push([sx, 0, sz], [sx, house.top, sz]);
          }
        }
        out = unionBox(out, projectExtents(center, ext, 0));
      }
      if (out) return out;
      const rec = anchorsByKey.get(key);
      if (rec) {
        const r = 1.2;
        return projectExtents(rec.position, [
          [r, 0, r], [-r, 0, r], [r, 0, -r], [-r, 0, -r], [0, 0.8, 0],
        ], 0);
      }
      return null;
    }
    if (key.startsWith("character:")) {
      const mesh = hero.visible && heroKey !== undefined && key === `character:${heroKey}`
        ? hero : characterMeshes.get(key)?.mesh;
      if (!mesh) return null;
      const s = mesh.scale?.x || 1;
      return projectExtents(mesh.position, [
        [s, 0, 0], [-s, 0, 0], [0, s, 0], [0, -s, 0], [0, 0, s], [0, 0, -s],
      ], 0);
    }
    if (key.startsWith("creature:")) {
      const rec = creatureMeshes.get(key);
      if (!rec) return null;
      return projectExtents(creaturePoint(rec), [
        [1.3, 0, 1.45], [-0.8, 0, 1.45], [1.3, 0, -1.25], [-0.8, 0, -1.25],
        [0, 1.0, 0], [0, -0.6, 0],
      ], 0);
    }
    if (key.startsWith("object:")) {
      const mesh = objectMeshes.get(key)?.mesh;
      if (!mesh) return null;
      const hx = mesh.scale.x / 2, hy = mesh.scale.y / 2, hz = mesh.scale.z / 2;
      const ext = [];
      for (const sx of [-hx, hx]) for (const sy of [-hy, hy]) for (const sz of [-hz, hz]) {
        ext.push([sx, sy, sz]);
      }
      return projectExtents(mesh.position, ext, 0);
    }
    return null;
  }

  function ringExtents(rec) {
    const r = 0.74 * rec.detail.scale.x;
    return [[r, 0, 0], [-r, 0, 0], [0, 0, r], [0, 0, -r], [0, 0.08, 0], [0, -0.08, 0]];
  }

  const OCCUPANT_LABEL_RADIUS = 40;

  /* Near-body label slots: deterministic angular scan from the body
     projection; strict pass avoids every avatar/ring/label/HUD rect. Only if
     no slot is free may the own ground ring be overlapped (never own body);
     otherwise the label stays hidden. */
  function fitOccupantLabel(point, screen, w, h, occupied) {
    const body = screen?.bodyBounds || null;
    const ring = screen?.ringBounds || null;
    const bx = body ? Math.max(point.x - body.left, body.right - point.x) : 16;
    const by = body ? Math.max(point.y - body.top, body.bottom - point.y) : 16;
    const hw = w / 2 + 2, hh = h / 2 + 2;
    const sweep = (allowOwnRing) => {
      let best = null;
      for (let k = 0; k < 16; k += 1) {
        const angle = -Math.PI / 2 + k * Math.PI / 8;
        const ux = Math.cos(angle), uy = Math.sin(angle);
        const rx = Math.abs(ux) > 1e-6 ? (bx + hw) / Math.abs(ux) : Infinity;
        const ry = Math.abs(uy) > 1e-6 ? (by + hh) / Math.abs(uy) : Infinity;
        for (let r = Math.min(rx, ry); r <= OCCUPANT_LABEL_RADIUS + 1e-9; r += 0.5) {
          if (best && r >= best.d - 1e-9) break;
          const x = point.x + ux * r, y = point.y + uy * r;
          const box = { left: x - hw, right: x + hw, top: y - hh, bottom: y + hh };
          if (box.left < 0 || box.right > width || box.top < 0 || box.bottom > height) continue;
          if (occupied.some((other) => (allowOwnRing ? other !== ring : true)
            && intersects(box, other))) continue;
          if (!best || r < best.d - 1e-9) best = { x, y, d: r, box };
          break;
        }
      }
      return best;
    };
    const chosen = sweep(false) || sweep(true);
    if (!chosen) return null;
    occupied.push(chosen.box);
    return { x: chosen.x, y: chosen.y };
  }

  function heroBoundsOnPage() {
    if (!heroBounds) return null;
    const view = overlay.el.getBoundingClientRect();
    return {
      left: view.left + heroBounds.left * view.width / width,
      right: view.left + heroBounds.right * view.width / width,
      top: view.top + heroBounds.top * view.height / height,
      bottom: view.top + heroBounds.bottom * view.height / height,
    };
  }

  function place(node, point) {
    node.hidden = !point;
    if (point) {
      node.style.left = `${point.x}px`;
      node.style.top = `${point.y}px`;
    }
  }

  function exclusionRects() {
    const rect = overlay.el.getBoundingClientRect();
    const sx = width / rect.width, sy = height / rect.height;
    const root = host.closest(".world-shell, .place-shell, .world3d-conversation-shell") || host;
    return [...root.querySelectorAll(hudSelector)]
      .map(node => ({ node, r: node.getBoundingClientRect() }))
      .filter(({ r }) => r.width && r.height)
      .map(({ node, r }) => ({
        left: (r.left - rect.left) * sx, right: (r.right - rect.left) * sx,
        top: (r.top - rect.top) * sy, bottom: (r.bottom - rect.top) * sy,
        ...(node.matches(".welcome-card") ? { welcome: true } : {}),
      }));
  }

  /* 16-angle sweep (<=64px) used for the Exila label only; blocked rects are
     honoured exactly (welcome-modal rect can be filtered by the caller). */
  function fitExilaLabel(point, w, h, blocked, maxRadius = 64) {
    if (!point) return null;
    const hw = w / 2 + 2, hh = h / 2 + 2;
    for (let k = 0; k < 16; k += 1) {
      const angle = -Math.PI / 2 + k * Math.PI / 8;
      const ux = Math.cos(angle), uy = Math.sin(angle);
      for (let r = 2; r <= maxRadius + 1e-9; r += 2) {
        const x = point.x + ux * r, y = point.y + uy * r;
        const box = { left: x - hw, right: x + hw, top: y - hh, bottom: y + hh };
        if (box.left < 0 || box.right > width || box.top < 0 || box.bottom > height) continue;
        if (blocked.some(other => intersects(box, other))) continue;
        return { x, y, box };
      }
    }
    return null;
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

  /* #479 PR-4E round 4: when no slot avoids the opaque route chip the label
     HIDES (never sits under the chip) — honest declutter; the chip already
     hard-rejects label rects while any alternative slot exists. */
  function fitLabelAvoidingChip(point, w, h, topOffset, occupied) {
    if (!chipObstacle) return fitLabel(point, w, h, topOffset, occupied);
    const withChip = [...occupied, chipObstacle];
    const placed = fitLabel(point, w, h, topOffset, withChip);
    if (!placed) return null;
    occupied.push(withChip[withChip.length - 1]);
    return placed;
  }

  function fitMarker(labelRect, occupied) {
    if (!labelRect) return null;
    const { left, right, top, bottom } = labelRect;
    // 16px badge, with clearance outside the fitted label's padded box.
    for (const [x, y] of [[right + 10, top], [left - 10, top],
      [right + 10, bottom], [left - 10, bottom],
      [right, top - 10], [left, top - 10], [right, bottom + 10], [left, bottom + 10]]) {
      const box = { left: x - 9, right: x + 9, top: y - 9, bottom: y + 9 };
      if (box.left < 0 || box.right > width || box.top < 0 || box.bottom > height
          || occupied.some(other => intersects(box, other))) continue;
      occupied.push(box);
      return { x, y };
    }
    return null;
  }

  function projectEntityPosition(key) {
    if (!key) return null;
    if (key.startsWith("location:")) {
      const rec = anchorsByKey.get(key);
      if (!rec || !anchorsVisible) return null;
      return project(rec.position);
    }
    if (key.startsWith("character:")) {
      if (hero.visible && heroKey !== undefined && key === `character:${heroKey}`) {
        return project(hero.position);
      }
      const rec = characterMeshes.get(key);
      return rec ? project(rec.mesh.position) : null;
    }
    if (key.startsWith("creature:")) {
      const rec = creatureMeshes.get(key);
      return rec ? project(creaturePoint(rec)) : null;
    }
    if (key.startsWith("object:")) {
      const rec = objectMeshes.get(key);
      return rec ? project(rec.mesh.position) : null;
    }
    return null;
  }

  function entityMeshes() {
    const meshes = [];
    if (hero.visible && heroKey !== undefined) meshes.push(hero);
    for (const rec of characterMeshes.values()) {
      if (rec.mesh.visible && avatarGroup.visible) meshes.push(rec.mesh);
    }
    for (const rec of creatureMeshes.values()) {
      if (rec.group.visible && creatureGroup.visible) meshes.push(...rec.meshes);
    }
    for (const rec of objectMeshes.values()) {
      if (rec.mesh.visible && objectGroup.visible) meshes.push(rec.mesh);
    }
    return meshes;
  }

  function hitEntity(point, rect) {
    const ndc = ndcFromClient(point, rect);
    if (!ndc || Math.abs(ndc.x) > 1 || Math.abs(ndc.y) > 1) return null;
    ray.setFromCamera(ndc, camera);
    const label = host.ownerDocument.elementFromPoint(point.x, point.y)?.closest("[data-anchor]");
    const anchor = label && host.contains(label) && anchorsByKey.get(label.dataset.anchor);
    if (anchor) return makeHit({ entityId: anchor.key, point: anchor.position, origin: ray.ray.origin });
    const [meshHit] = ray.intersectObjects(entityMeshes(), false);
    if (meshHit?.object.userData.entityKey) {
      const hit = makeHit({ entityId: meshHit.object.userData.entityKey,
        point: meshHit.point, depth: meshHit.distance });
      if (hit && meshHit.object.userData.lensPart) hit.surfacePart = meshHit.object.userData.lensPart;
      return hit;
    }
    // Projected location pins are DOM overlays, not raycastable meshes.
    const localX = (point.x - rect.left) * width / rect.width;
    const localY = (point.y - rect.top) * height / rect.height;
    let best = null;
    if (anchorsVisible) {
      for (const [key, rec] of anchorsByKey) {
        if (rec.pin.hidden && rec.node.hidden) continue;
        const point = project(rec.position);
        if (!point) continue;
        const d = Math.hypot(point.x - localX, point.y - localY);
        if (d <= 20 && (!best || d < best.d)) best = { key, d, position: rec.position };
      }
    }
    return best && makeHit({ entityId: best.key, point: best.position, origin: ray.ray.origin });
  }

  /* R5 (#503): camera contract — copied values plus a version that advances
     ONLY when pose or projection changes (never per rendered frame). */
  function getCameraContract() {
    if (disposedStage || !canvas) return null;
    const snapshot = cam.snapshot();
    const position = cam.position();
    const target = cam.targetCenter();
    const projectionMatrix = camera.projectionMatrix.toArray();
    const zoom = {
      distance: snapshot.distance,
      effectiveDistance: snapshot.effectiveDistance,
      atLimit: cam.atDistanceLimit(),
    };
    const signature = JSON.stringify([
      position.x, position.y, position.z,
      target.x, target.y, target.z,
      snapshot.yaw, snapshot.pitch, snapshot.distance,
      snapshot.effectiveDistance, zoom.atLimit, projectionMatrix,
    ]);
    if (signature !== cameraSignature) {
      cameraSignature = signature;
      cameraVersion += 1;
    }
    return {
      position: { ...position }, target: { ...target },
      yaw: snapshot.yaw, pitch: snapshot.pitch,
      distance: snapshot.distance, effectiveDistance: snapshot.effectiveDistance,
      zoom, projectionMatrix, version: cameraVersion,
    };
  }

  /* R5 (#503): point pick — rejects nonfinite/outside-viewport/HUD-intercepted
     points, reuses the label lookup + raycast hit logic, and returns a copied
     world point (never screen coords or fabricated ground). */
  function pickPoint(clientX, clientY) {
    if (disposedStage || !canvas) return null;
    const x = Number(clientX), y = Number(clientY);
    if (!Number.isFinite(x) || !Number.isFinite(y)) return null;
    const rect = canvas.getBoundingClientRect();
    if (!(rect.width > 0) || !(rect.height > 0)) return null;
    if (x < rect.left || x > rect.right || y < rect.top || y > rect.bottom) return null;
    const top = host.ownerDocument.elementFromPoint?.(x, y);
    if (!top) return null;
    const label = top.closest?.("[data-anchor]");
    const labelHit = Boolean(label && host.contains(label)
      && anchorsByKey.has(label.dataset.anchor));
    const objectLabel = top.closest?.(".world3d-object-focus");
    const objectHit = Boolean(objectLabel && host.contains(objectLabel));
    if (top !== canvas && !labelHit && !objectHit) return null;
    const hit = hitEntity({ x, y }, rect);
    if (!hit) return null;
    return {
      hit,
      frameRevision,
      viewportBounds: {
        left: rect.left, top: rect.top, width: rect.width, height: rect.height,
        right: rect.right, bottom: rect.bottom,
      },
    };
  }

  /* #491: surface raycast for lens selections that miss every entity.
     Walks tagged meshes (terrain/water/deck/piling/structure); a ray that
     hits nothing is sky at a far point along the ray. */
  function hitSurface(point, rect) {
    const ndc = ndcFromClient(point, rect);
    if (!ndc || Math.abs(ndc.x) > 1 || Math.abs(ndc.y) > 1) return null;
    ray.setFromCamera(ndc, camera);
    const hits = ray.intersectObjects([landMesh, ocean, clusters, houses], true);
    for (const hit of hits) {
      let node = hit.object;
      while (node && !node.userData?.lensSurface) node = node.parent;
      if (node) {
        const tag = node.userData.lensSurface;
        return {
          entityId: null,
          point: [hit.point.x, hit.point.y, hit.point.z],
          depth: hit.distance,
          surfaceKind: tag.surfaceKind,
          surfacePart: tag.surfacePart,
          locationId: tag.locationId ?? null,
        };
      }
    }
    const far = ray.ray.origin.clone().add(ray.ray.direction.clone().multiplyScalar(120));
    return {
      entityId: null,
      point: [far.x, far.y, far.z],
      depth: 120,
      surfaceKind: "sky",
      surfacePart: "sky",
      locationId: null,
    };
  }

  /* #491 D1: sibling of pickPoint (pick shape/null semantics unchanged).
     Resolves hit + pixels in ONE rendered frame: renders once, raycasts,
     then copies only the crop from the backing store (real backing/CSS
     ratios). Point = 20% crop; drag = rect. No continuous readback. */
  function captureLensSelection(start, end) {
    if (disposedStage || !canvas || !post) return null;
    const sx = Number(start?.x), sy = Number(start?.y);
    const ex = Number(end?.x ?? start?.x), ey = Number(end?.y ?? start?.y);
    if (![sx, sy, ex, ey].every(Number.isFinite)) return null;
    const rect = canvas.getBoundingClientRect();
    if (!(rect.width > 0) || !(rect.height > 0)) return null;
    const cx = (sx + ex) / 2, cy = (sy + ey) / 2;
    if (cx < rect.left || cx > rect.right || cy < rect.top || cy > rect.bottom) return null;
    const top = host.ownerDocument.elementFromPoint?.(cx, cy);
    if (!top) return null;
    const label = top.closest?.("[data-anchor]");
    const labelHit = Boolean(label && host.contains(label)
      && anchorsByKey.has(label.dataset.anchor));
    const objectLabel = top.closest?.(".world3d-object-focus");
    const objectHit = Boolean(objectLabel && host.contains(objectLabel));
    if (top !== canvas && !labelHit && !objectHit) return null;
    render();
    if (disposedStage || !canvas) return null;
    const hit = hitEntity({ x: cx, y: cy }, rect) || hitSurface({ x: cx, y: cy }, rect);
    if (!hit) return null;
    const moved = Math.hypot(ex - sx, ey - sy) >= 5;
    let cropX, cropY, cropW, cropH;
    if (!moved) {
      cropW = rect.width * 0.2;
      cropH = rect.height * 0.2;
      cropX = clamp(cx - cropW / 2, rect.left, Math.max(rect.left, rect.right - cropW));
      cropY = clamp(cy - cropH / 2, rect.top, Math.max(rect.top, rect.bottom - cropH));
    } else {
      cropX = clamp(Math.min(sx, ex), rect.left, rect.right);
      cropY = clamp(Math.min(sy, ey), rect.top, rect.bottom);
      cropW = clamp(Math.abs(ex - sx), 0, rect.right - cropX);
      cropH = clamp(Math.abs(ey - sy), 0, rect.bottom - cropY);
    }
    if (!(cropW > 0) || !(cropH > 0)) return null;
    const bx = canvas.width / rect.width;
    const by = canvas.height / rect.height;
    const copyW = Math.max(1, Math.round(cropW * bx));
    const copyH = Math.max(1, Math.round(cropH * by));
    const copy = host.ownerDocument.createElement("canvas");
    copy.width = copyW;
    copy.height = copyH;
    const ctx = copy.getContext("2d");
    if (!ctx) return null;
    ctx.drawImage(canvas,
      (cropX - rect.left) * bx, (cropY - rect.top) * by, cropW * bx, cropH * by,
      0, 0, copyW, copyH);
    let cropDataUrl = null;
    try { cropDataUrl = copy.toDataURL("image/png"); } catch { return null; }
    if (!cropDataUrl || cropDataUrl.length < 80) return null;
    const contract = getCameraContract();
    if (!contract) return null;
    const to10000 = (v, span) => Math.round(clamp(v / span, 0, 1) * 1000) * 10;
    const rx = to10000(cropX - rect.left, rect.width);
    const ry = to10000(cropY - rect.top, rect.height);
    const rw = Math.max(10, to10000(cropW, rect.width));
    const rh = Math.max(10, to10000(cropH, rect.height));
    return {
      hit,
      cropDataUrl,
      crop: { width: copyW, height: copyH },
      moved,
      rect: moved
        ? { kind: "rect", x: rx, y: ry, w: rw, h: rh }
        : { kind: "point", x: to10000(cx - rect.left, rect.width), y: to10000(cy - rect.top, rect.height), w: 2000, h: 2000 },
      camera: {
        position: contract.position, target: contract.target,
        fov: camera.fov, yaw: contract.yaw, pitch: contract.pitch,
        distance: contract.distance,
      },
      viewport: { w: rect.width, h: rect.height },
      viewportBounds: {
        left: rect.left, top: rect.top, width: rect.width, height: rect.height,
        right: rect.right, bottom: rect.bottom,
      },
      frameRevision,
    };
  }

  function getInteractionFrame(options) {
    const rect = canvas?.getBoundingClientRect();
    const snapshot = cam.snapshot();
    return buildFrame({
      camera: { ...snapshot, position: cam.position(), projectionMatrix: camera.projectionMatrix.toArray() },
      viewport: rect,
      visibleEntityIds,
      hit: hitEntity(normalizeRequestPoint(options, rect), rect),
      frameRevision,
      extra: {
        ...input.getInteractionFrame(),
        zoom: {
          distance: snapshot.distance,
          effectiveDistance: snapshot.effectiveDistance,
          atLimit: cam.atDistanceLimit(),
        },
      },
    });
  }

  const frustum = new T.Frustum();
  const viewProjection = new T.Matrix4();

  /* #490 D1: cosmetic animation step. Delta is clamped to 50ms and the
     clock resets on suspend, so hidden elapsed time is never integrated;
     an event/snapshot change never replays an animation. */
  function stepCosmetics() {
    const now = (typeof performance !== "undefined" && performance.now)
      ? performance.now() : Date.now();
    let dt = 0;
    if (lastCosmeticNow !== null) dt = Math.min(0.05, Math.max(0, (now - lastCosmeticNow) / 1000));
    lastCosmeticNow = now;
    cosmeticT += dt;
    const t = cosmeticT;
    const windAmp = 1 + (envState.enabled ? envState.wind : 0) * 0.06;
    ocean.position.y = -0.02 + Math.sin(t * 0.8) * 0.03 * windAmp;
    foamPatches.forEach((foam, i) => {
      const s = 1 + 0.18 * Math.sin(t * 2 + i * 1.3);
      foam.scale.set(s, 1, s);
      foam.position.y = ocean.position.y + 0.07;
    });
    if (glareMesh.visible) {
      glareMesh.position.y = ocean.position.y + 0.08;
      glareMesh.position.z += Math.sin(t * 0.3) * 0.002 * windAmp;
    }
    if (envState.raining && rainMesh) {
      const slant = (envState.wind || 0) * 0.03;
      rainDrops.forEach((d, i) => {
        d.y -= d.speed * dt;
        d.x += dt * (envState.wind || 0) * 0.4;
        if (d.y < 0) { d.y = 13 + (i % 5); d.x = -34 + ((i * 37) % 52); }
        if (d.x > 18) d.x = -34;
        rainDummy.position.set(d.x, d.y, d.z);
        rainDummy.rotation.set(0, 0, slant);
        rainDummy.updateMatrix();
        rainMesh.setMatrixAt(i, rainDummy.matrix);
      });
      rainMesh.instanceMatrix.needsUpdate = true;
    }
  }

  function render() {
    renderer.info.reset();
    stepCosmetics();
    faceCreaturesToCamera();
    post.render();
    const occupied = exclusionRects();
    const hud = occupied.slice();
    // #479 PR-4E round 3: the destination pin (head+stem+«Цель» badge) is a
    // hard obstacle for label fitting — labels displace or hide, never sit
    // under the pin.
    if (pinObstacle) occupied.push(pinObstacle);
    const heroPoint = anchorsVisible && hero.visible ? project(hero.position) : null;
    heroBounds = heroPoint ? projectHeroBounds() : null;
    if (heroBounds) occupied.push(heroBounds);
    // Avatar bodies and ground rings are reserved before any label is fitted.
    avatarScreens = new Map();
    if (hero.visible && heroKey !== undefined) {
      avatarScreens.set(`character:${heroKey}`, {
        body: heroPoint, bodyBounds: heroBounds, ringBounds: null,
      });
    }
    for (const [key, rec] of characterMeshes) {
      const visible = rec.mesh.visible && avatarGroup.visible;
      if (!visible) continue;
      const bodyBounds = projectExtents(rec.mesh.position, bodyExtents(rec));
      const ringBounds = projectExtents(rec.detail.position, ringExtents(rec));
      occupied.push(bodyBounds, ringBounds);
      avatarScreens.set(key, {
        body: project(rec.mesh.position), bodyBounds, ringBounds,
      });
    }
    // #477 PR-6: resident creatures reserve their FULL rotated bounds
    // (head/ears/lateral tail) so labels and location pins clear the cat.
    for (const [key, rec] of creatureMeshes) {
      if (!(rec.group.visible && creatureGroup.visible)) continue;
      const point = creaturePoint(rec);
      const bodyBounds = creatureWorldBounds(rec)
        || projectExtents(point, bodyExtents(rec));
      rec.tailRects = creatureTailRects(rec);
      occupied.push(bodyBounds, ...rec.tailRects);
      avatarScreens.set(key, { body: project(point), bodyBounds, ringBounds: null });
    }
    // Occupant labels are anchored tightly to their own body, so fit them
    // before the flexible location labels claim the space around a pin.
    // #477 UI F3: the Exila label gets hero-like priority — placed first, and
    // if no strictly clear slot exists it still reserves the spot above her
    // head (location labels then flow around it).
    const labelRects = [];
    const occupantPlacements = [];
    const welcomeRect = occupied.find((r) => r.welcome) || null;
    const noWelcome = welcomeRect
      ? occupied.filter((r) => r !== welcomeRect) : occupied;
    const hudNoWelcome = welcomeRect
      ? hud.filter((r) => r !== welcomeRect) : hud;
    for (const [key, rec] of creatureMeshes) {
      const { label } = rec;
      const cp = creaturePoint(rec);
      let pos = null;
      if (anchorsVisible && detailGroup.visible && label.textContent) {
        const w = label.offsetWidth || 64;
        const h = label.offsetHeight || 20;
        const point = project(cp);
        const catBounds = avatarScreens.get(key)?.bodyBounds || null;
        const headBounds = creatureHeadBounds(rec);
        const hw = w / 2 + 2, hh = h / 2 + 2;
        // Round 10: anchor label bottom 20px above the ear tips (actual rect
        // gap lands ~22px, inside the 16-24px target), clear of the cat bounds,
        // lateral tail obstacle rects and HUD.
        let fit = null;
        if (headBounds) {
          const cx = (headBounds.left + headBounds.right) / 2;
          const cy = headBounds.top - 20 - hh;
          const box = { left: cx - hw, right: cx + hw, top: cy - hh, bottom: cy + hh };
          const inView = box.left >= 0 && box.right <= width
            && box.top >= 0 && box.bottom <= height;
          const hitsCat = catBounds ? intersects(box, catBounds) : false;
          const tailRects = rec.tailRects || [];
          const hitsTail = tailRects.some((o) => intersects(box, o));
          const hitsHud = hudNoWelcome.some((o) => intersects(box, o));
          if (inView && !hitsCat && !hitsTail && !hitsHud) fit = { x: cx, y: cy, box };
        }
        if (!fit) {
          const labelBlocked = occupied;
          let swept = fitExilaLabel(point, w, h, labelBlocked, 64);
          if (!swept && welcomeRect) swept = fitExilaLabel(point, w, h, noWelcome, 64);
          if (swept) fit = swept;
        }
        if (!fit) {
          const baseX = point ? point.x : width / 2;
          const baseY = catBounds ? catBounds.top - hh - 20
            : (point ? point.y - 40 : height / 2);
          for (const dx of [0, -w, w, -2 * w, 2 * w]) {
            const x = baseX + dx;
            const box = { left: x - hw, right: x + hw,
              top: baseY - hh, bottom: baseY + hh };
            if (box.left < 0 || box.right > width || box.top < 0 || box.bottom > height) continue;
            if (hudNoWelcome.some((other) => intersects(box, other))) continue;
            fit = { x, y: baseY, box };
            break;
          }
        }
        if (fit) {
          pos = { x: fit.x, y: fit.y };
          occupied.push(fit.box);
          labelRects.push(fit.box);
        }
      }
      occupantPlacements.push({ label, pos });
    }
    for (const [key, rec] of characterMeshes) {
      const { label } = rec;
      const point = anchorsVisible && detailGroup.visible && label.textContent
        ? project(rec.mesh.position) : null;
      const before = occupied.length;
      const pos = point && fitOccupantLabel(point, avatarScreens.get(key),
        label.offsetWidth, label.offsetHeight, occupied);
      if (pos && occupied.length > before) labelRects.push(occupied[occupied.length - 1]);
      occupantPlacements.push({ label, pos });
    }
    const heroPlacement = heroLabel && fitLabel(heroPoint, heroLabel.offsetWidth,
      heroLabel.offsetHeight, 18, occupied);
    if (heroPlacement) labelRects.push(occupied[occupied.length - 1]);
    // Measure max-content boxes before writing positions; hidden labels still have layout.
    const fittedLabels = new Map();
    const placements = [...anchorsByKey.values()].map(({ id, position, node, pin }) => {
      const groundPoint = anchorsVisible ? project(position) : null;
      if (!groundPoint) return { node, pin, pinPoint: null, labelPoint: null };
      const { x, y } = groundPoint;
      const pinBox = { left: x - 3, right: x + 3, top: y - 3, bottom: y + 3 };
      const pinPoint = hud.some(box => intersects(pinBox, box)) ? null : groundPoint;
      const h = node.offsetHeight;
      const labelPoint = fitLabelAvoidingChip(
        { x, y: Math.round(y - h / 2 - 8) }, node.offsetWidth, h, -h / 2, occupied);
      if (labelPoint) {
        const box = occupied[occupied.length - 1];
        fittedLabels.set(id, box);
        labelRects.push(box);
      }
      return { node, pin, pinPoint, labelPoint };
    });
    if (heroLabel) place(heroLabel, heroPlacement);
    for (const { node, pin, pinPoint, labelPoint } of placements) {
      place(pin, pinPoint);
      place(node, labelPoint);
    }
    for (const { label, pos } of occupantPlacements) place(label, pos);
    for (const [id, marker] of eventMarkersState) {
      place(marker.node, fitMarker(fittedLabels.get(id), occupied));
    }
    // Card placement (#479 PR-4C): the POI card (owned by app.js) or the
    // overlay entity card picks an unobstructed side of the selected entity;
    // mobile falls back to a docked sheet. Hero bounds + HUD rects are the
    // obstacles so the card never covers the hero face/hands area.
    const card = overlay.getCard()
      || (selectedKey ? host.ownerDocument.getElementById?.("poi-card") : null);
    const cardKey = overlay.getCard() ? overlay.getCardKey() : selectedKey;
    const anchorPoint = cardKey ? projectEntityPosition(cardKey) : null;
    if (card && anchorPoint) {
      const footprint = cardKey ? entityFootprintRect(cardKey) : null;
      overlay.placeCard(card, {
        anchorRect: {
          left: anchorPoint.x - 6, right: anchorPoint.x + 6,
          top: anchorPoint.y - 6, bottom: anchorPoint.y + 6,
        },
        anchorKind: keyKind(cardKey),
        cardSize: { width: card.offsetWidth || 280, height: card.offsetHeight || 96 },
        hudRects: hud,
        labelRects: labelRects.map((rect) => ({
          left: rect.left, right: rect.right, top: rect.top, bottom: rect.bottom,
        })),
        entityRects: footprint ? [{
          left: footprint.left, right: footprint.right,
          top: footprint.top, bottom: footprint.bottom,
        }] : [],
        heroRect: heroBounds,
        viewport: { width, height },
        mobile: (host.clientWidth || width) <= 720,
      });
    }
    // #479 PR-4C near-band thoughts bubble: anchored to the hero projection
    // (not the DOM #player-marker, which does not exist in 3D mode).
    const thoughts = host.querySelector(".world3d-thoughts");
    if (thoughts && heroPoint && heroBounds) {
      thoughts.style.left = `${Math.round(heroPoint.x)}px`;
      thoughts.style.top = `${Math.round(heroBounds.top)}px`;
    }
    lastObstacles = occupied
      .filter((rect) => rect !== chipObstacle && rect)
      .map((rect) => ({
        left: rect.left, right: rect.right, top: rect.top, bottom: rect.bottom,
      }));
    lastLabelRects = labelRects.map((rect) => ({
      left: rect.left, right: rect.right, top: rect.top, bottom: rect.bottom,
    }));
    lastHudRects = hud.map((rect) => ({
      left: rect.left, right: rect.right, top: rect.top, bottom: rect.bottom,
    }));
    viewProjection.multiplyMatrices(camera.projectionMatrix, camera.matrixWorldInverse);
    frustum.setFromProjectionMatrix(viewProjection, camera.coordinateSystem);
    visibleEntityIds = entityMeshes().filter(mesh => frustum.intersectsObject(mesh))
      .map(mesh => mesh.userData.entityKey);
    for (const rec of anchorsByKey.values()) {
      if (!rec.node.hidden || !rec.pin.hidden) visibleEntityIds.push(rec.key);
    }
    frameRevision += 1;
    return {
      width: canvas.width, height: canvas.height, scale,
      triangles: renderer.info.render.triangles, drawCalls: renderer.info.render.drawCalls,
      band: currentBand,
    };
  }

  function entitySummary() {
    const characters = [];
    const screenOf = (key) => {
      const screen = avatarScreens.get(key);
      return screen ? {
        body: screen.body, bodyBounds: screen.bodyBounds, ringBounds: screen.ringBounds,
      } : null;
    };
    if (hero.visible && heroKey !== undefined) {
      characters.push({
        key: `character:${heroKey}`, id: heroKey, role: "hero", visible: hero.visible,
        x: hero.position.x, z: hero.position.z,
        shape: hero.geometry.type, color: hero.material.color.getHex(),
        projection: screenOf(`character:${heroKey}`),
      });
    }
    for (const [key, rec] of characterMeshes) {
      characters.push({
        key, id: rec.data.id, role: rec.data.role,
        activity: rec.data.activity ?? null, slot: rec.data.slot ?? null,
        visible: rec.mesh.visible && avatarGroup.visible,
        x: rec.mesh.position.x, z: rec.mesh.position.z,
        anchorX: rec.data.anchorX ?? null, anchorZ: rec.data.anchorZ ?? null,
        shape: rec.mesh.geometry.type, color: rec.mesh.material.color.getHex(),
        baseRingVisible: rec.base.visible && avatarGroup.visible,
        detailVisible: rec.detail.visible && detailGroup.visible,
        terrainY: H(rec.mesh.position.x, rec.mesh.position.z),
        surfaceY: surfaceY(rec.mesh.position.x, rec.mesh.position.z),
        baseY: rec.base.position.y, ringY: rec.detail.position.y,
        ringLift: rec.detail.position.y - surfaceY(rec.mesh.position.x, rec.mesh.position.z),
        projection: screenOf(key),
      });
    }
    for (const [key, rec] of creatureMeshes) {
      const p = creaturePoint(rec);
      characters.push({
        key, id: rec.data.id, role: rec.data.role || "exila",
        visible: rec.group.visible && creatureGroup.visible,
        x: p.x, z: p.z,
        anchorX: rec.data.anchorX ?? null, anchorZ: rec.data.anchorZ ?? null,
        shape: "CatGroup", color: rec.mesh.material.color.getHex(),
        baseRingVisible: false, detailVisible: detailGroup.visible,
        terrainY: H(p.x, p.z), surfaceY: surfaceY(p.x, p.z),
        baseY: p.y, ringY: p.y, ringLift: 0,
        projection: screenOf(key),
      });
    }
    characters.sort((a, b) => String(a.key).localeCompare(String(b.key)));
    const objects = [...objectMeshes.entries()].map(([key, rec]) => ({
      key,
      id: rec.data.id,
      locationId: rec.data.locationId,
      objectType: rec.data.objectType,
      visualInstanceId: rec.data.visualInstanceId,
      appearanceVersion: rec.data.appearanceVersion,
      x: rec.mesh.position.x, z: rec.mesh.position.z,
      anchorX: rec.data.anchorX ?? null, anchorZ: rec.data.anchorZ ?? null,
      bottom: rec.mesh.position.y - rec.mesh.scale.y / 2,
      surfaceY: surfaceY(rec.mesh.position.x, rec.mesh.position.z),
      visible: rec.mesh.visible && objectGroup.visible,
      size: rec.mesh.scale.x, color: rec.mesh.material.color.getHex(),
      edgeVisible: rec.edge.visible && objectDetail.visible,
    })).sort((a, b) => a.key.localeCompare(b.key));
    const markers = [...eventMarkersState.values()].map((rec) => ({
      locationId: rec.data.locationId,
      critical: rec.data.critical,
      count: rec.data.count,
      text: rec.node.textContent,
      className: rec.node.className,
    })).sort((a, b) => String(a.locationId).localeCompare(String(b.locationId)));
    return {
      locations: anchorsByKey.size,
      characters,
      objects,
      forms: {
        houses: houseBoxes.length, piers: pierDecks.length,
        visibleClusters: clusters.visible ? clusterBoxes.length : 0,
        visiblePiers: clusters.visible ? pierDecks.length : 0,
        visibleHouses: houses.visible ? houseBoxes.length : 0,
        housePositions: houseBoxes.map(({ locationId, group, halfW, halfD, body, roof }) => ({
          locationId, x: group.position.x, z: group.position.z,
          halfW, halfD, wallLight: body.material.emissiveIntensity,
          roofLight: roof.material.emissiveIntensity,
        })),
        pierPositions: pierDecks.map(({ locationId, deck, pilings, shore, halfWidth, lateral, thickness }) => {
          const anchorX = deck.position.x - deck.scale.x / 2;
          const waterEnd = deck.position.x + deck.scale.x / 2;
          return {
            locationId, x: deck.position.x, z: deck.position.z, anchorX, shore, waterEnd,
            halfWidth, deckY: meshTop(deck), pilings: pilings.length,
            pilingLateral: lateral, pilingOuter: lateral + thickness / 2,
            pilingThickness: thickness,
            pilingLit: pilings[0]?.material.emissiveIntensity ?? 0,
            anchorHeight: H(anchorX, deck.position.z), waterHeight: H(waterEnd, deck.position.z),
            pilingBottom: pilings[0].position.y - pilings[0].scale.y / 2,
          };
        }),
      },
      scatter: { trees: scatterCounts.trees, rocks: scatterCounts.rocks },
      environment: {
        phase: envState.phase, enabled: envState.enabled,
        precipitation: envState.precipitation, wind: envState.wind,
        cloudiness: envState.cloudiness, visibility: envState.visibility,
        raining: envState.raining,
        fogDensity: scene.fog.density,
        sunIntensity: sun.intensity,
        sunColor: sun.color.getHex(),
        ropeDisposed,
        windowLight: materials.window?.emissiveIntensity ?? null,
        lanternLight: materials.lantern?.emissiveIntensity ?? null,
        dockRoughness: materials.dock?.roughness ?? null,
        foamPatches: foamPatches.length,
        ropes: ropeMeshes.length,
        ropeVisible: ropeGroup.visible,
        rainVisible: !!(rainMesh && rainMesh.visible),
        rainCount: RAIN_COUNT,
        cosmeticT,
      },
      markers,
      band: currentBand,
      rebuilds: rebuildCount,
    };
  }

  const ready = initialize();
  const groundPoint = new T.Vector3();
  return {
    ready, resize, render, applyEntityOps, applyHero, applyEventMarkers,
    applyLodBand, entitySummary, effectiveDistance,
    get renderer() { return renderer; },
    getCamera: getCameraContract,
    pickPoint,
    captureLensSelection,
    cancelLensGesture: () => input.cancelLensDrag?.(),
    lensDragging: () => Boolean(input.isLensDragging?.()),
    memory: () => ({
      geometries: renderer?.info?.memory?.geometries ?? 0,
      textures: renderer?.info?.memory?.textures ?? 0,
    }),
    setInputEnabled(enabled) { input.setEnabled(Boolean(enabled)); },
    setOverlaySuspended(next) { overlay.setSuspended(Boolean(next)); },
    cameraState: () => cam.snapshot(),
    heroElevation: () => hero.visible
      ? { center: hero.position.y, bottom: hero.position.y - heroRadius,
          clusterTop: heroClusterTop, surfaceY: heroSurfaceY, roofTop: heroRoofTop,
          screenBounds: heroBoundsOnPage() } : null,
    north() { cam.north(); updateCamera(); },
    focusHero() {
      if (!hero.visible) return;
      if (cam.focusOn(hero.position.x, hero.position.z, 72)) updateCamera();
    },
    focusEntity(key, maxDistance = 30, options = {}) {
      const rec = key?.startsWith("creature:") ? creatureMeshes.get(key) : null;
      if (!rec) return false;
      const cap = Number.isFinite(maxDistance) ? maxDistance : 30;
      // Bias the target toward the camera: portrait viewports shift ~1.0
      // world unit so the cat frame sits well above the mobile player card;
      // desktop keeps the 0.2 framing used by the accepted close-up proof.
      // Optional test-only { bias, pitch } overrides keep the production
      // framing defaults untouched.
      const aspect = width > 0 && height > 0 ? width / height : 1;
      let bias = aspect < 1 ? 0.8 : 0.2;
      if (options && Number.isFinite(options.bias)) bias = options.bias;
      const yaw = cam.snapshot().yaw;
      const tx = rec.group.position.x + Math.sin(yaw) * bias;
      const tz = rec.group.position.z + Math.cos(yaw) * bias;
      if (!cam.focusOn(tx, tz, cap)) return false;
      if (options && Number.isFinite(options.pitch)) {
        const currentPitch = cam.snapshot().pitch;
        cam.rotate(0, (options.pitch - currentPitch) / 0.007);
      }
      updateCamera();
      return true;
    },
    /* Debug projection: screen rect covering the cat's head + ears (overlay-
       local pixels), used by tests to keep the label clear of the head. */
    projectCreatureHead(key) {
      const rec = key?.startsWith("creature:") ? creatureMeshes.get(key) : null;
      return rec ? creatureHeadBounds(rec) : null;
    },
    projectCreatureBounds(key) {
      const rec = key?.startsWith("creature:") ? creatureMeshes.get(key) : null;
      return rec ? creatureWorldBounds(rec) : null;
    },
    projectCreaturePaws(key) {
      const rec = key?.startsWith("creature:") ? creatureMeshes.get(key) : null;
      return rec ? creaturePawsBounds(rec) : null;
    },
    retargetCamera(x, z) {
      if (!cam.retarget(x, z)) return false;
      updateCamera();
      return true;
    },
    /* Place view: target the place anchor and dolly to the near-band cap
       (yaw/pitch preserved; the world origin — including distance — is
       restored only through the validated return). */
    placeCamera(x, z, maxDistance = 40) {
      if (!cam.focusOn(x, z, maxDistance)) return false;
      updateCamera();
      return true;
    },
    saveCameraOrigin() { return cam.saveOrigin(); },
    restoreCameraOrigin(consume = true) {
      if (!cam.restoreOrigin(consume)) return false;
      updateCamera();
      return true;
    },
    dropCameraOrigin() { cam.dropOrigin(); },
    setSelectionKey(key) { selectedKey = key || null; },
    getSelectionKey: () => selectedKey,
    setEnvironment,
    resetCosmeticClock,
    showEntityCard(spec) { return overlay.showCard(spec); },
    updateEntityCard(spec) { return overlay.updateCard(spec); },
    hideEntityCard() { overlay.hideCard(); },
    isCardOpen: () => Boolean(overlay.getCard()),
    toggleHelp() { overlay.toggleHelp(); },
    closeHelp() { overlay.closeHelp(); },
    isHelpOpen: () => overlay.isHelpOpen(),
    getInteractionFrame,
    /* Projected screen point (overlay-local px) of an entity key. */
    projectEntity(key) { return projectEntityPosition(key); },
    projectFootprint(key) { return entityFootprintRect(key); },
    /* Projected screen point (overlay-local px) of a ground point (y=0). */
    projectGround(x, z) {
      groundPoint.set(x, 0, z);
      return project(groundPoint);
    },
    /* #479 PR-4E: projected screen point on the terrain surface (slightly
       lifted) so the route polyline follows the island instead of y=0. */
    projectTerrain(x, z) {
      groundPoint.set(x, surfaceY(x, z) + 0.15, z);
      return project(groundPoint);
    },
    obstacleRects: () => ({
      all: lastObstacles, labels: lastLabelRects, hud: lastHudRects,
    }),
    setChipObstacle(rect) {
      chipObstacle = rect
        ? { left: rect.left, right: rect.right, top: rect.top, bottom: rect.bottom }
        : null;
    },
    setPinObstacle(rect) {
      pinObstacle = rect
        ? { left: rect.left, right: rect.right, top: rect.top, bottom: rect.bottom }
        : null;
    },
    entityData(key) {
      if (key?.startsWith("location:")) {
        const rec = anchorsByKey.get(key);
        return rec ? { key, kind: "location", id: rec.id, name: rec.name } : null;
      }
      if (key?.startsWith("character:")) {
        if (heroKey !== undefined && key === `character:${heroKey}`) {
          return { key, kind: "character", id: heroKey, name: heroName || "",
            role: "hero", locationId: heroPose?.locId ?? null };
        }
        const rec = characterMeshes.get(key);
        return rec ? { key, kind: "character", id: rec.data.id, name: rec.data.name || "",
          role: rec.data.role, locationId: rec.data.locationId ?? null,
          activity: rec.data.activity ?? null, slot: rec.data.slot ?? null } : null;
      }
      if (key?.startsWith("creature:")) {
        const rec = creatureMeshes.get(key);
        return rec ? { key, kind: "creature", id: rec.data.id,
          name: rec.data.name || "", role: rec.data.role || "exila",
          locationId: rec.data.locationId ?? null } : null;
      }
      if (key?.startsWith("object:")) {
        const rec = objectMeshes.get(key);
        return rec ? { key, kind: "object", id: rec.data.id,
          name: rec.data.name || rec.data.objectType || "",
          objectType: rec.data.objectType || "",
          locationId: rec.data.locationId ?? null } : null;
      }
      return null;
    },
    dispose() {
      if (disposedStage) return;
      disposedStage = true;
      input.dispose();
      events.abort();
      canvas?.remove();
      canvas = null;
      overlay.dispose();
      post?.dispose();
      post = null;
      pass.dispose();
      for (const rec of creatureMeshes.values()) rec.dispose();
      creatureMeshes.clear();
      for (const rec of characterMeshes.values()) rec.label.remove();
      characterMeshes.clear();
      for (const rec of anchorsByKey.values()) { rec.node.remove(); rec.pin.remove(); }
      anchorsByKey = new Map();
      for (const node of objectFocusNodes.values()) node.remove();
      objectFocusNodes.clear();
      for (const rec of eventMarkersState.values()) rec.node.remove();
      eventMarkersState.clear();
      heroLabel?.remove();
      heroLabel = null;
      objectMeshes.clear();
      houseBoxes = [];
      pierDecks = [];
      clusterBoxes = [];
      previousCatalog = undefined;
      selectedKey = null;
      visibleEntityIds = [];
      lastObstacles = [];
      lastLabelRects = [];
      lastHudRects = [];
      chipObstacle = null;
      pinObstacle = null;
      avatarScreens = new Map();
      exilaShared?.dispose();
      exilaShared = null;
      // Scatter instances own their instanced buffers as well as geometries.
      for (const item of scatterGeos) {
        item.geo.dispose();
        item.mesh?.dispose?.();
      }
      scatterGeos.length = 0;
      // #490 cosmetic resources: rope tubes own their geometries.
      for (const rope of ropeMeshes) rope.geometry.dispose();
      ropeMeshes.length = 0;
      foamPatches.length = 0;
      rainMesh?.dispose?.();
      for (const resource of [land, ocean.geometry, unitBox, roofGeo, avatarGeo, playerGeo, detailGeo,
        hero.geometry, groundMaterial, ocean.material, hero.material,
        windowGeo, lanternGeo, foamGeo, foamMat, corridorMat, ropeMat,
        glareGeo, glareMesh.material, rainGeo, rainMat]) resource.dispose();
      palette.dispose();
      // Only a successfully initialized instance is assigned to renderer.
      const release = () => { if (renderer) releaseRenderer(renderer, true); };
      ready.then(release, release);
    },
  };
}
