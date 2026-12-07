// Piper arm 3D view driven by the live joint values LeLab streams during teleoperation.
// Geometry comes from the official piper_sdk modified-DH parameters (dh_is_offset=1), the same
// ones /mnt/ssd/voice-gr00t/piper_bench/guard.py uses for its forward kinematics. Links are drawn
// as simple solids between joint frames; it is a kinematic model, not the CAD shape of the arm.
import * as THREE from "./vendor/three.module.min.js";

const PI = Math.PI;
// a [mm], alpha [rad], theta offset [rad], d [mm]
const DH = [
  [0, 0, 0, 123],
  [0, -PI / 2, -PI * 172.22 / 180, 0],
  [285.03, 0, -102.78 / 180 * PI, 0],
  [-21.98, PI / 2, 0, 250.75],
  [0, -PI / 2, 0, 0],
  [0, PI / 2, 0, 91],
];

// Gripper tip = flange + tool length along the approach axis (safety.json "tool_length_mm",
// the point guard.py keeps above the table).
const TOOL_MM = 135.8;
// Floor grid in the robot base frame [mm]: x forward −150…450, y left −300…300, 100 mm cells.
const GRID = { x0: -150, x1: 450, y0: -300, y1: 300, step: 100 };
// Axis triad drawn at the front-left grid corner so the arm never hides it; coordinates themselves
// are always relative to the base centre (0, 0, 0).
const TRIAD = [GRID.x0, GRID.y0, 0];
const AXIS = { x: ["X", "#d64538", [160, 0, 0]], y: ["Y", "#2f9e44", [0, 160, 0]], z: ["Z", "#2f7fd1", [0, 0, 160]] };
const add3 = (a, b) => [a[0] + b[0], a[1] + b[1], a[2] + b[2]];
const axisEnd = (end) => add3(TRIAD, end);
const labelAt = ([x, y, z]) => add3(TRIAD, z ? [0, 0, z + 34] : x ? [x + 34, 0, 0] : [0, y + 34, 0]);
const TRAIL_MAX = 120;

const container = document.getElementById("sim-view") || window.__simView;
const coordEl = document.getElementById("sim-coord") || window.__simCoord;
// WebGL when available; otherwise the same kinematics drawn with Canvas 2D (no blank panel).
let renderer = null, ctx2d = null;
try {
  renderer = new THREE.WebGLRenderer({ antialias: true, alpha: true });
  renderer.setClearColor(0x000000, 0);
  container.appendChild(renderer.domElement);
} catch (_) {
  renderer = null;
  const canvas = document.createElement("canvas");
  container.appendChild(canvas);
  ctx2d = canvas.getContext("2d");
}
const surface = () => (renderer ? renderer.domElement : ctx2d.canvas);

const scene = new THREE.Scene();
scene.add(new THREE.HemisphereLight(0xffffff, 0xd9d5cf, 2.2));
const sun = new THREE.DirectionalLight(0xffffff, 1.6);
sun.position.set(1.5, 2.5, 1.2);
scene.add(sun);

const camera = new THREE.PerspectiveCamera(30, 2, 0.01, 10);
camera.position.set(0.98, 0.66, 0.92);
camera.lookAt(0.15, 0.17, 0);

// Robot frame: DH is z-up in millimetres; the world is y-up in metres.
const root = new THREE.Group();
root.rotation.x = -PI / 2;
root.scale.setScalar(0.001);
scene.add(root);

const mat = {
  link: new THREE.MeshStandardMaterial({ color: 0x2c2c2c, roughness: 0.55, metalness: 0.2 }),
  joint: new THREE.MeshStandardMaterial({ color: 0x484848, roughness: 0.45, metalness: 0.25 }),
  base: new THREE.MeshStandardMaterial({ color: 0x1d1d1d, roughness: 0.6 }),
  finger: new THREE.MeshStandardMaterial({ color: 0x5c5c5c, roughness: 0.4 }),
  floor: new THREE.MeshStandardMaterial({ color: 0xe6e3de, roughness: 1 }),
  ring: new THREE.MeshStandardMaterial({ color: 0x9a9893, roughness: 0.5 }),
};

const floor = new THREE.Mesh(new THREE.PlaneGeometry(GRID.x1 - GRID.x0, GRID.y1 - GRID.y0), mat.floor);
floor.position.set((GRID.x0 + GRID.x1) / 2, (GRID.y0 + GRID.y1) / 2, -1);
root.add(floor);
{
  const pts = [];
  for (let x = GRID.x0; x <= GRID.x1; x += GRID.step) pts.push(x, GRID.y0, 0, x, GRID.y1, 0);
  for (let y = GRID.y0; y <= GRID.y1; y += GRID.step) pts.push(GRID.x0, y, 0, GRID.x1, y, 0);
  const g = new THREE.BufferGeometry();
  g.setAttribute("position", new THREE.Float32BufferAttribute(pts, 3));
  root.add(new THREE.LineSegments(g, new THREE.LineBasicMaterial({ color: 0xc9c4bc })));
}
function label(text, color) {
  const cv = document.createElement("canvas");
  cv.width = cv.height = 64;
  const c = cv.getContext("2d");
  c.font = "bold 44px Pretendard, sans-serif";
  c.fillStyle = color;
  c.textAlign = "center";
  c.textBaseline = "middle";
  c.fillText(text, 32, 34);
  const sp = new THREE.Sprite(new THREE.SpriteMaterial({ map: new THREE.CanvasTexture(cv), depthTest: false }));
  sp.scale.set(44, 44, 1);
  return sp;
}
for (const [name, color, end] of Object.values(AXIS)) {
  const g = new THREE.BufferGeometry().setFromPoints([new THREE.Vector3(...add3(TRIAD, [0, 0, 1])), new THREE.Vector3(...axisEnd(end))]);
  root.add(new THREE.Line(g, new THREE.LineBasicMaterial({ color, depthTest: false })));
  const sp = label(name, color);
  sp.position.set(...labelAt(end));
  root.add(sp);
}
const tipMat = new THREE.MeshBasicMaterial({ color: 0xe8590c });
const tipDot = new THREE.Mesh(new THREE.SphereGeometry(12, 20, 14), tipMat);
const tipFoot = new THREE.Mesh(new THREE.RingGeometry(9, 15, 28), new THREE.MeshBasicMaterial({ color: 0xe8590c, side: THREE.DoubleSide }));
const dropGeo = new THREE.BufferGeometry().setFromPoints([new THREE.Vector3(), new THREE.Vector3()]);
const drop = new THREE.Line(dropGeo, new THREE.LineBasicMaterial({ color: 0xe8590c, transparent: true, opacity: 0.55 }));
const trailGeo = new THREE.BufferGeometry();
trailGeo.setAttribute("position", new THREE.BufferAttribute(new Float32Array(TRAIL_MAX * 3), 3));
trailGeo.setDrawRange(0, 0);
const trailLine = new THREE.Line(trailGeo, new THREE.LineBasicMaterial({ color: 0xe8590c, transparent: true, opacity: 0.45 }));
root.add(tipDot, tipFoot, drop, trailLine);
const base = new THREE.Mesh(new THREE.BoxGeometry(150, 150, 50), mat.base);
base.position.z = 25;
root.add(base);
const ring = new THREE.Mesh(new THREE.TorusGeometry(60, 6, 12, 48), mat.ring);
ring.position.z = 52;
root.add(ring);

function fixed(geo, material) {
  const m = new THREE.Mesh(geo, material);
  m.matrixAutoUpdate = false;
  root.add(m);
  return m;
}
const unitCyl = new THREE.CylinderGeometry(1, 1, 1, 28);
const links = [0, 1, 2, 3, 4, 5].map(() => fixed(unitCyl, mat.link));
const joints = [0, 1, 2, 3, 4, 5].map(() => fixed(unitCyl, mat.joint));
const palm = fixed(new THREE.BoxGeometry(1, 1, 1), mat.link);
const fingers = [fixed(new THREE.BoxGeometry(1, 1, 1), mat.finger), fixed(new THREE.BoxGeometry(1, 1, 1), mat.finger)];

const Y = new THREE.Vector3(0, 1, 0);
function segment(mesh, a, b, radius) {
  const dir = new THREE.Vector3().subVectors(b, a);
  const len = dir.length();
  mesh.visible = len > 1;
  if (!mesh.visible) return;
  const q = new THREE.Quaternion().setFromUnitVectors(Y, dir.clone().normalize());
  mesh.matrix.compose(a.clone().add(b).multiplyScalar(0.5), q, new THREE.Vector3(radius, len, radius));
}
const toZ = new THREE.Matrix4().makeRotationX(PI / 2);   // cylinder axis Y → frame Z
function along(mesh, frame, offsetZ, sx, sy, sz, offset = new THREE.Vector3()) {
  const local = new THREE.Matrix4().makeTranslation(offset.x, offset.y, offsetZ);
  mesh.matrix.copy(frame).multiply(local).multiply(new THREE.Matrix4().makeScale(sx, sy, sz));
}

function frames(qdeg) {
  const out = [new THREE.Matrix4()];
  let T = new THREE.Matrix4();
  DH.forEach(([a, alpha, theta, d], i) => {
    const q = qdeg[i] * PI / 180 + theta;
    const M = new THREE.Matrix4().makeRotationX(alpha)
      .multiply(new THREE.Matrix4().makeTranslation(a, 0, 0))
      .multiply(new THREE.Matrix4().makeRotationZ(q))
      .multiply(new THREE.Matrix4().makeTranslation(0, 0, d));
    T = T.clone().multiply(M);
    out.push(T);
  });
  return out;
}

function pose(qdeg, grip) {
  const F = frames(qdeg);
  const P = F.map((m) => new THREE.Vector3().setFromMatrixPosition(m));
  const radii = [42, 36, 32, 28, 26, 24];
  P.forEach((p, i) => { if (i < 6) segment(links[i], i === 0 ? new THREE.Vector3(0, 0, 50) : P[i], P[i + 1], radii[i]); });
  const housing = [[46, 90], [44, 96], [38, 84], [32, 70], [30, 64], [28, 40]];
  for (let i = 0; i < 6; i++) {
    const [r, h] = housing[i];
    joints[i].matrix.copy(F[i + 1]).multiply(toZ).multiply(new THREE.Matrix4().makeScale(r, h, r));
  }
  // Gripper on the flange (frame 6, approach axis +z, fingers open along y).
  const f6 = F[6];
  along(palm, f6, 30, 70, 110, 50);
  const spread = 8 + Math.max(0, Math.min(100, grip)) / 100 * 32;    // mm per finger
  along(fingers[0], f6, 85, 22, 14, 60, new THREE.Vector3(0, spread, 0));
  along(fingers[1], f6, 85, 22, 14, 60, new THREE.Vector3(0, -spread, 0));
  const tip = new THREE.Vector3(0, 0, TOOL_MM).applyMatrix4(f6);
  tipDot.position.copy(tip);
  tipFoot.position.set(tip.x, tip.y, 1);
  dropGeo.attributes.position.setXYZ(0, tip.x, tip.y, tip.z);
  dropGeo.attributes.position.setXYZ(1, tip.x, tip.y, 0);
  dropGeo.attributes.position.needsUpdate = true;
  return { F, P, spread, tip };
}

let trail = [];
function pushTrail(tip) {
  const last = trail[trail.length - 1];
  if (last && last.distanceTo(tip) < 2) return;
  trail.push(tip.clone());
  if (trail.length > TRAIL_MAX) trail.shift();
  const arr = trailGeo.attributes.position.array;
  trail.forEach((p, i) => arr.set([p.x, p.y, p.z], i * 3));
  trailGeo.attributes.position.needsUpdate = true;
  trailGeo.setDrawRange(0, trail.length);
}
let coordText = "";
function showCoord(tip) {
  if (!coordEl) return;
  const t = `${Math.round(tip.x)}|${Math.round(tip.y)}|${Math.round(tip.z)}`;
  if (t === coordText) return;
  coordText = t;
  const [x, y, z] = t.split("|");
  coordEl.innerHTML = `<span class="ax x">X</span>${x} <span class="ax y">Y</span>${y} <span class="ax z">Z</span>${z} <small>mm</small>`;
}

// Canvas 2D fallback: project the same frames with the same camera, draw back-to-front.
function draw2D({ F, P, spread, tip }) {
  const w = container.clientWidth, h = container.clientHeight;
  root.updateMatrixWorld(true);
  camera.updateMatrixWorld(true);   // WebGL's render() does this; the 2D path must do it itself
  const proj = (v) => {
    const p = v.clone().applyMatrix4(root.matrixWorld).project(camera);
    return { x: (p.x + 1) / 2 * w, y: (1 - p.y) / 2 * h, z: p.z };
  };
  const px = 1 / (camera.position.length() * Math.tan(camera.fov * PI / 360)) * h / 2 * 0.001;  // mm → px (approx.)
  const c = ctx2d;
  c.clearRect(0, 0, w, h);
  const o = proj(new THREE.Vector3(0, 0, 0)), rx = proj(new THREE.Vector3(330, 0, 0)), ry = proj(new THREE.Vector3(0, 330, 0));
  const V = (x, y, z) => proj(new THREE.Vector3(x, y, z));
  const corners = [V(GRID.x0, GRID.y0, 0), V(GRID.x1, GRID.y0, 0), V(GRID.x1, GRID.y1, 0), V(GRID.x0, GRID.y1, 0)];
  c.fillStyle = "#e6e3de";
  c.beginPath();
  corners.forEach((p, i) => (i ? c.lineTo(p.x, p.y) : c.moveTo(p.x, p.y)));
  c.closePath();
  c.fill();
  c.strokeStyle = "#c9c4bc";
  c.lineWidth = 1;
  c.beginPath();
  for (let x = GRID.x0; x <= GRID.x1; x += GRID.step) { const a = V(x, GRID.y0, 0), b = V(x, GRID.y1, 0); c.moveTo(a.x, a.y); c.lineTo(b.x, b.y); }
  for (let y = GRID.y0; y <= GRID.y1; y += GRID.step) { const a = V(GRID.x0, y, 0), b = V(GRID.x1, y, 0); c.moveTo(a.x, a.y); c.lineTo(b.x, b.y); }
  c.stroke();
  const items = [];
  const seg = (a, b, r, color) => items.push({ a: proj(a), b: proj(b), r: r * px, color });
  seg(new THREE.Vector3(0, 0, 0), new THREE.Vector3(0, 0, 50), 80, "#1d1d1d");
  const radii = [42, 36, 32, 28, 26, 24];
  for (let i = 0; i < 6; i++) seg(i === 0 ? new THREE.Vector3(0, 0, 50) : P[i], P[i + 1], radii[i], "#2c2c2c");
  const f6 = F[6], at = (x, y, z) => new THREE.Vector3(x, y, z).applyMatrix4(f6);
  seg(at(0, 0, 5), at(0, 0, 55), 45, "#2c2c2c");
  seg(at(0, spread, 55), at(0, spread, 115), 10, "#5c5c5c");
  seg(at(0, -spread, 55), at(0, -spread, 115), 10, "#5c5c5c");
  for (let i = 1; i <= 6; i++) items.push({ dot: proj(P[i]), r: [46, 44, 38, 32, 30, 28][i - 1] * px, color: "#484848" });
  items.sort((p, q) => ((q.dot || q.a).z + (q.b || q.dot || q.a).z) - ((p.dot || p.a).z + (p.b || p.dot || p.a).z));
  c.lineCap = "round";
  for (const it of items) {
    c.strokeStyle = c.fillStyle = it.color;
    if (it.dot) { c.beginPath(); c.arc(it.dot.x, it.dot.y, it.r, 0, 2 * PI); c.fill(); continue; }
    c.lineWidth = Math.max(2, it.r * 2);
    c.beginPath(); c.moveTo(it.a.x, it.a.y); c.lineTo(it.b.x, it.b.y); c.stroke();
  }
  c.fillStyle = live ? "#2f9e44" : "#9a9893";
  c.beginPath(); c.arc(o.x, o.y, 6, 0, 2 * PI); c.fill();
  // axes and labels on top
  c.lineWidth = 2;
  c.font = "bold 14px Pretendard, sans-serif";
  c.textAlign = "center";
  c.textBaseline = "middle";
  for (const [name, color, end] of Object.values(AXIS)) {
    const s0 = V(...TRIAD), e = V(...axisEnd(end)), l = V(...labelAt(end));
    c.strokeStyle = c.fillStyle = color;
    c.beginPath(); c.moveTo(s0.x, s0.y); c.lineTo(e.x, e.y); c.stroke();
    c.fillText(name, l.x, l.y);
  }
  // trail, drop line, tip
  c.strokeStyle = "rgba(232, 89, 12, .45)";
  c.lineWidth = 2;
  c.beginPath();
  trail.forEach((p, i) => { const q = proj(p); i ? c.lineTo(q.x, q.y) : c.moveTo(q.x, q.y); });
  c.stroke();
  const t = proj(tip), f = V(tip.x, tip.y, 0);
  c.setLineDash([4, 3]);
  c.beginPath(); c.moveTo(t.x, t.y); c.lineTo(f.x, f.y); c.stroke();
  c.setLineDash([]);
  c.strokeStyle = c.fillStyle = "#e8590c";
  c.beginPath(); c.ellipse(f.x, f.y, 6, 3, 0, 0, 2 * PI); c.stroke();
  c.beginPath(); c.arc(t.x, t.y, 5.5, 0, 2 * PI); c.fill();
}

// ------------------------------------------------------------- state + loop
const REST = [0, 0, 0, 0, 0, 0];
let target = REST.slice(), shown = REST.slice(), grip = 0, gripShown = 0, live = false, dirty = true;

function resize() {
  const w = container.clientWidth, h = container.clientHeight;
  if (!w || !h) return;
  const scale = Math.min(window.innerWidth / 1920, window.innerHeight / 1080);   // stage is CSS-scaled
  const ratio = (window.devicePixelRatio || 1) * scale;
  if (renderer) {
    renderer.setPixelRatio(ratio);
    renderer.setSize(w, h, false);
  } else {
    ctx2d.canvas.width = Math.round(w * ratio);
    ctx2d.canvas.height = Math.round(h * ratio);
    ctx2d.setTransform(ratio, 0, 0, ratio, 0, 0);
  }
  surface().style.width = `${w}px`;
  surface().style.height = `${h}px`;
  camera.aspect = w / h;
  camera.updateProjectionMatrix();
  dirty = true;
}
new ResizeObserver(resize).observe(container);
window.addEventListener("resize", resize);

let lastT = performance.now();
function loop(now = performance.now()) {
  // Time-based smoothing (~60 ms), so the model keeps up at any frame rate.
  const k = 1 - Math.exp(-Math.max(0, now - lastT) / 60);
  lastT = now;
  let moving = false;
  for (let i = 0; i < 6; i++) {
    const d = target[i] - shown[i];
    if (Math.abs(d) > 0.05) { shown[i] += d * k; moving = true; } else shown[i] = target[i];
  }
  if (Math.abs(grip - gripShown) > 0.2) { gripShown += (grip - gripShown) * k; moving = true; }
  if ((moving || dirty) && container.isConnected && container.clientWidth) {
    const geo = pose(shown, gripShown);
    if (live) pushTrail(geo.tip);
    showCoord(geo.tip);
    if (renderer) renderer.render(scene, camera); else draw2D(geo);
    dirty = false;
  }
  requestAnimationFrame(loop);
}
pose(shown, gripShown);
requestAnimationFrame(loop);

window.ArmSim = {
  /** Hardware joint angles [deg] (6) and gripper opening 0–100. */
  setLive(qdeg, gripper) {
    target = qdeg.slice(0, 6);
    if (typeof gripper === "number") grip = gripper;
    if (!live) {
      live = true;
      mat.ring.color.set(0x2f9e44);
      trail = [];                          // new session: start a fresh trail
      trailGeo.setDrawRange(0, 0);
      dirty = true;
    }
  },
  setIdle() {
    if (live) { live = false; mat.ring.color.set(0x9a9893); dirty = true; }
  },
  redraw() { resize(); dirty = true; },
};
