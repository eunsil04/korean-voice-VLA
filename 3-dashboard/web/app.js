"use strict";
// ArmStrong dashboard client. Read-only: it only receives state (SSE) and camera frames (MJPEG).

// Elements of a panel hidden by the current tab are detached from the page; look there too.
let DETACHED = [];
const $ = (id) => document.getElementById(id) || DETACHED.map((n) => n.querySelector(`#${id}`)).find(Boolean) || null;
const W = 1920, H = 1080;

// ---------------------------------------------------------------- layout
function fit() {
  const s = Math.min(window.innerWidth / W, window.innerHeight / H);
  const stage = $("stage");
  stage.style.transform = `scale(${s})`;
  stage.style.left = `${(window.innerWidth - W * s) / 2}px`;
  stage.style.top = `${(window.innerHeight - H * s) / 2}px`;
}
window.addEventListener("resize", fit);
fit();

// ---------------------------------------------------------------- fullscreen & cursor
function toggleFullscreen() {
  if (document.fullscreenElement) document.exitFullscreen();
  else document.documentElement.requestFullscreen().catch(() => {});
}
document.addEventListener("dblclick", toggleFullscreen);
document.addEventListener("keydown", (e) => { if (e.key === "f" || e.key === "F") toggleFullscreen(); });
let cursorTimer = null;
document.addEventListener("mousemove", () => {
  document.body.classList.remove("hide-cursor");
  clearTimeout(cursorTimer);
  cursorTimer = setTimeout(() => document.body.classList.add("hide-cursor"), 3000);
});

// ---------------------------------------------------------------- labels
const MIC = {
  listening: "듣는 중 · 다시 누르면 끝",
  processing: "인식 중",
  idle: "음성 입력 대기 중 · 버튼을 누르고 말씀하세요",
  error: "마이크가 연결되지 않았습니다",
  loading: "준비 중",
  off: "마이크가 연결되지 않았습니다",
  unlinked: "음성 입력 대기 중",
  tap_silent: "음성 입력 대기 중",
};
const STATE = {
  idle: "Idle", listening: "Listening", processing: "Processing", executing: "Executing",
  completed: "Completed", stopped: "Stopped", error: "Error",
};
// Only plain words on screen: 실행 중 / 실행 완료 / 정지 / 오류.
const PHASE = {
  preparing: "실행 중", start_pose: "실행 중", control: "실행 중", done_signal: "실행 중",
  stopping: "실행 중", returning: "실행 중",
  operator_done: "실행 완료", time_limit: "실행 완료",
  operator_stop: "정지", emergency_stop: "정지",
  error: "오류",
};
const HISTORY = {
  matched: "매칭됨", running: "실행 중", completed: "✓ 완료", stopped: "정지",
  error: "오류", rejected: "거절", not_started: "미시작",
};
const TRT = { ready: "준비됨", starting: "시작 중", failed: "실패", off: "꺼짐" };

// ---------------------------------------------------------------- waveform (driven by real mic RMS)
const BARS = 34;
const waveEl = $("wave");
const shape = Array.from({ length: BARS }, (_, i) => {
  const c = Math.sin(Math.PI * (i + 0.5) / BARS);
  return 0.25 + 0.75 * c * (0.55 + 0.45 * Math.abs(Math.sin(i * 2.3)));
});
for (let i = 0; i < BARS; i++) waveEl.appendChild(document.createElement("i"));
let levelTarget = 0, levelShown = 0, levelRec = false, phaseT = 0;
function drawWave() {
  levelShown += (levelTarget - levelShown) * (levelTarget > levelShown ? 0.55 : 0.15);
  phaseT += 0.18;
  const bars = waveEl.children;
  for (let i = 0; i < BARS; i++) {
    const jitter = 0.75 + 0.25 * Math.sin(phaseT + i * 1.7);
    bars[i].style.height = `${6 + 48 * shape[i] * levelShown * jitter}px`;
  }
  waveEl.classList.toggle("rec", levelRec);
  requestAnimationFrame(drawWave);
}
requestAnimationFrame(drawWave);
function onLevel(lv) {
  if (mode === "teleop") {
    // Leader-arm motion speed from LeLab's joint stream (0…1).
    levelTarget = Math.max(0, Math.min(1, lv.motion || 0));
    levelRec = levelTarget > 0.02;
    if (lv.joints) updateSim(lv.joints);
    return;
  }
  const db = lv.rms > 0 ? 20 * Math.log10(lv.rms) : -100;   // −60…−10 dBFS → 0…1
  levelTarget = Math.max(0, Math.min(1, (db + 60) / 50));
  levelRec = !!lv.rec;
}

// ---------------------------------------------------------------- mode tabs
const TEXT = {
  demo: {
    subtitle: "한국어 음성 기반 로봇 시연 시스템",
    title: "듣고, 이해하고,<br>움직이는 로봇",
    desc: "한국어 음성 명령을 이해하고,<br>실제 작업을 수행하는 로봇 시스템입니다.",
    live: "LIVE DEMO",
    history: "최근 명령 기록", input: "음성 입력", inIcon: "#i-mic", caption: "GR00T 입력 영상",
    steps: [["#i-wave", "음성 인식", "(Qwen3-ASR)"], ["#i-cube", "로봇 동작", "(VLA / GR00T N1.7)"],
            ["#i-done", "완료", "(실행 종료)"]],
    fields: ["작업", "대상 물체", "목표 위치"],
  },
  teleop: {
    subtitle: "리더암 기반 로봇 조작 체험 시스템",
    title: "직접 움직이면,<br>따라 움직이는 로봇",
    desc: "리더암을 손으로 움직이면,<br>로봇팔이 실시간으로 따라 움직입니다.",
    live: "LIVE TELEOP",
    history: "최근 조작 기록", input: "리더암 입력", inIcon: "#i-hand", caption: "실시간 영상",
    steps: [["#i-hand", "리더암 입력", "(SO101 Leader)"], ["#i-sync", "관절 변환", "(SO101 → Piper)"],
            ["#i-cube", "로봇 동작", "(Piper)"]],
    fields: ["작업", "조작 장치", "로봇"],
  },
};
const LAYOUT = {
  voice: document.querySelector(".voice"), process: document.querySelector(".process"),
  robot: document.querySelector(".robot"), sim: document.querySelector(".sim"),
  vlines: [...document.querySelectorAll("#lower .vline")],
};
window.__simView = LAYOUT.sim.querySelector("#sim-view");
window.__simCoord = LAYOUT.sim.querySelector("#sim-coord");   // sim.js loads after the panel may be detached
let mode = (location.hash === "#teleop" || (!location.hash && localStorage.getItem("armstrong-mode") === "teleop"))
  ? "teleop" : "demo";

function setMode(m) {
  mode = m;
  localStorage.setItem("armstrong-mode", m);
  history.replaceState(null, "", m === "teleop" ? "#teleop" : "#demo");
  const T = TEXT[m];
  $("t-subtitle").textContent = T.subtitle;
  $("t-title").innerHTML = T.title;
  document.fonts.ready.then(() => fitText($("t-title"), mode === "teleop" ? 52 : 70, 40, 2));
  $("t-desc").innerHTML = T.desc;
  $("t-history").textContent = T.history;
  $("t-live").textContent = T.live;
  $("t-input").textContent = T.input;
  $("t-in-icon").setAttribute("href", T.inIcon);
  for (const el of document.querySelectorAll(".cam-caption")) el.firstChild.textContent = `${T.caption} · `;
  T.steps.forEach(([icon, title, sub], i) => {
    const step = $(`s${i + 1}`);
    step.querySelector("svg use").setAttribute("href", icon);
    step.querySelector("b").textContent = title;
    step.querySelector("small").textContent = sub;
  });
  T.fields.forEach((label, i) => { $(`t-f${i + 1}`).textContent = label; });
  for (const b of document.querySelectorAll("#tabs button")) b.classList.toggle("on", b.dataset.mode === m);
  // Teleoperation: cameras take the whole upper row; title | hand button | history below.
  document.body.classList.toggle("mode-teleop", m === "teleop");
  const hero = document.querySelector(".hero"), recent = document.querySelector(".recent");
  const lower = $("lower"), [vl1, vl2] = LAYOUT.vlines;
  DETACHED = m === "teleop" ? [LAYOUT.process, LAYOUT.robot] : [LAYOUT.sim];
  if (m === "teleop") {
    lower.replaceChildren(hero, vl1, LAYOUT.voice, vl2, LAYOUT.sim);
    window.ArmSim?.redraw();
  }
  else {
    hero.appendChild(recent);
    $("upper").prepend(hero);
    lower.replaceChildren(LAYOUT.voice, vl1, LAYOUT.process, vl2, LAYOUT.robot);
  }
  if (m === "teleop") hero.querySelector(".recent") || hero.appendChild(recent);
  fitText($("t-title"), m === "teleop" ? 52 : 70, 40, 2);
  levelTarget = 0;
  if (state) render(state);
}
for (const b of document.querySelectorAll("#tabs button")) b.addEventListener("click", () => setMode(b.dataset.mode));

// Hand button (Teleoperation tab only): start / stop LeLab leader-arm teleoperation.
// Red mic button / Space bar: press the Piper panel's own 말하기 / 말하기 끝.
async function toggleMic() {
  if (!state || !connected || mode !== "demo") return;
  const mic = state.voice.mic;
  const action = mic === "listening" ? "stop" : (mic === "idle" || mic === "unlinked" || mic === "tap_silent") ? "start" : null;
  if (!action) return;
  try {
    const res = await fetch(`/api/voice/${action}`, { method: "POST" });
    const body = await res.json();
    if (!body.ok) showMicNotice(body.message || "지금은 사용할 수 없습니다");
  } catch (_) { showMicNotice("대시보드 서버에 연결할 수 없습니다"); }
}
let micNotice = null, micNoticeTimer = null;
function showMicNotice(text) {
  micNotice = text;
  clearTimeout(micNoticeTimer);
  micNoticeTimer = setTimeout(() => { micNotice = null; if (state) render(state); }, 4000);
  if (state) render(state);
}
$("mic-circle").addEventListener("click", async (e) => {
  e.stopPropagation();
  if (!state || !connected) return;
  if (mode === "demo") { toggleMic(); return; }
  if (mode !== "teleop" || !state.teleop) return;
  const t = state.teleop;
  if (t.pending || (!t.leader && !t.active)) return;
  try {
    await fetch(t.active ? "/api/teleop/stop" : "/api/teleop/start", { method: "POST" });
  } catch (_) { /* state stream shows the outcome */ }
});
$("mic-circle").addEventListener("dblclick", (e) => e.stopPropagation());   // no fullscreen toggle
document.addEventListener("keydown", (e) => {
  if (e.key === "1") setMode("demo");
  if (e.key === "2") setMode("teleop");
  // Space (Demo tab) = mic button: 말하기 / 말하기 끝.
  if (e.code === "Space" && !e.repeat && mode === "demo") {
    e.preventDefault();
    toggleMic();
  }
  // Esc (both tabs) = emergency stop: the panel's own Esc (trial stops where it is) + end teleoperation.
  if (e.key === "Escape" && !e.repeat && connected) {
    e.preventDefault();
    showMicNotice("정지 요청");                      // feedback at once; the result replaces it
    fetch("/api/estop", { method: "POST", keepalive: true })
      .then((r) => r.json())
      .then((b) => showMicNotice(b.ok ? `정지 · ${b.message}` : b.message))
      .catch(() => showMicNotice("대시보드 서버에 연결할 수 없습니다"));
  }
  // Enter on the Demo tab = the Piper panel's 작업 완료 button (the panel checks a trial is running).
  if (e.key === "Enter" && !e.repeat && mode === "demo" && connected) {
    e.preventDefault();
    fetch("/api/voice/done", { method: "POST" })
      .then((r) => r.json())
      .then((b) => showMicNotice(b.ok ? "작업 완료 요청" : (b.message || "지금은 사용할 수 없습니다")))
      .catch(() => showMicNotice("대시보드 서버에 연결할 수 없습니다"));
  }
});
window.addEventListener("hashchange", () => setMode(location.hash === "#teleop" ? "teleop" : "demo"));

// ---------------------------------------------------------------- helpers
function text(el, value, placeholder) {
  const empty = value === null || value === undefined || value === "";
  el.textContent = empty ? (placeholder ?? "–") : value;
  el.classList.toggle("placeholder", empty);
}
function fmtElapsed(s) {
  if (s === null || !isFinite(s) || s < 0) return "–";
  const m = Math.floor(s / 60);
  return `${String(m).padStart(2, "0")}:${(s - m * 60).toFixed(1).padStart(4, "0")}`;
}
function hhmm(t) {
  if (!t) return "";
  const d = new Date(t * 1000);
  return `${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`;
}
// Shrink an element's font until its text fits in maxLines (never clips mid-sentence).
function fitText(el, maxPx, minPx, maxLines) {
  let px = maxPx;
  el.style.fontSize = `${px}px`;
  const lh = parseFloat(getComputedStyle(el).lineHeight) / px;
  while (px > minPx && el.scrollHeight > px * lh * maxLines + 2) {
    px -= 1;
    el.style.fontSize = `${px}px`;
  }
}

function setStep(el, st, detail) {
  el.className = `step ${st}`;
  el.querySelector("em").textContent = detail || "";
}

// ---------------------------------------------------------------- render
let state = null, clockOffset = 0, connected = false;

function render(s) {
  state = s;
  clockOffset = s.server_time - Date.now() / 1000;
  renderCameras(s.cameras);
  if (mode === "teleop" && s.teleop) {
    renderTeleopSystem(s.teleop);
    renderTeleop(s.teleop);
  } else {
    renderSystem(s.system);
    renderVoice(s.voice);
    renderProcess(s.voice, s.robot);
    renderRobot(s.robot);
    renderHistory(s.history);
  }
}

// ---------------------------------------------------------------- teleoperation tab
// LeLab streams Piper joints as normalized −100…100 values; convert them exactly as
// lerobot_robot_piper does: hw = sign · (min + (pct+100)/200 · (max − min)) on oriented limits.
// J1/J3/J5/J6 limits were fitted from 277 recorded (target, measured) poses (error < 0.05°);
// J2 (0…180) and J4 (±100) never vary in those records and use the Piper datasheet values.
const PIPER_SIGNS = [-1, 1, 1, -1, 1, -1];
const PIPER_MIN = [-150, 0, -170, -100, -70, -180];
const PIPER_MAX = [150, 180, 0, 100, 70, 180];
let simLive = false;
function updateSim(joints) {
  const q = [];
  for (let i = 0; i < 6; i++) {
    const pct = joints[`joint_${i + 1}.pos`];
    if (typeof pct !== "number") return;
    q.push(PIPER_SIGNS[i] * (PIPER_MIN[i] + (pct + 100) / 200 * (PIPER_MAX[i] - PIPER_MIN[i])));
  }
  window.ArmSim?.setLive(q, joints["gripper.pos"]);
  if (!simLive) {
    simLive = true;
    const cap = $("sim-caption");
    cap.textContent = "실제 관절값으로 움직이는 Piper · 주황 점 = 그리퍼 끝 (받침 중심 기준, 격자 100 mm)";
    cap.classList.add("live");
  }
}
function simIdle(hadSession) {
  if (!simLive && !hadSession) return;
  simLive = false;
  window.ArmSim?.setIdle();
  const cap = $("sim-caption");
  cap.textContent = "마지막 자세 · 격자 100 mm · 조작이 시작되면 실제 움직임이 표시됩니다";
  cap.classList.remove("live");
}
const TELEOP_HOLD_S = 600;

function renderTeleopSystem(t) {
  const pill = $("sys-pill");
  if (!connected) {
    pill.className = "pill sys bad";
    $("sys-text").textContent = "OFFLINE";
    return;
  }
  pill.className = `pill sys ${t.ready ? "ok" : "warn"}`;
  $("sys-text").textContent = t.ready ? "SYSTEM ONLINE" : "NOT READY";
  pill.title = `LeLab 조작 프로그램: ${t.lelab === "on" ? "실행 중" : "꺼짐"}\n` +
    `리더암(SO101): ${t.leader ? "연결됨" : "연결 안 됨"}\nPiper CAN (${t.can_iface}): ${t.can ? "켜짐" : "꺼짐"}`;
}

function teleopEndedRecently(t) {
  const now = Date.now() / 1000 + clockOffset;
  return !t.active && t.session_end && now - t.session_end < TELEOP_HOLD_S;
}

function renderTeleop(t) {
  // input (hand button)
  const circle = t.pending ? "processing" : !t.leader ? "off" : t.active ? "listening" : "idle";
  $("mic-circle").className = `mic-circle ${circle}`;
  let status;
  if (t.pending === "launching") status = "준비 중…";
  else if (t.pending === "starting") status = "준비 중…";
  else if (t.pending === "stopping") status = "종료 중…";
  else if (t.error) status = t.error;
  else if (!t.leader) status = "리더암이 연결되지 않았습니다";
  else if (t.active) status = "다시 누르면 조작이 끝납니다";
  else status = "손 버튼을 누르면 조작이 시작됩니다";
  $("mic-text").textContent = status;
  $("mic-text").classList.toggle("bad", !t.pending && (!!t.error || !t.leader));
  waveEl.classList.toggle("na", !t.active);
  if (!t.active) { levelTarget = 0; simIdle(false); }

  const ko = $("ko"), en = $("en");
  en.classList.remove("bad");
  if (t.active) text(ko, "리더암 조작 중");
  else text(ko, null, "조작 대기 중");
  if (t.active && t.streaming) {
    const g = typeof t.gripper === "number" ? ` · 그리퍼 ${Math.round(t.gripper)}%` : "";
    const axes = t.joint_count - (typeof t.gripper === "number" ? 1 : 0);
    text(en, `관절 ${axes}축${g}`);
  } else if (t.active) text(en, null, "관절 데이터 수신 대기 중");
  else if (!t.leader) { text(en, "리더암 USB 연결을 확인해 주세요"); en.classList.add("bad"); }
  else text(en, null, "리더암을 잡고 천천히 움직여 보세요");
  fitText(ko, ko.classList.contains("placeholder") ? 30 : 38, 22, 2);
  fitText(en, 22, 15, 2);

  // process (middle)
  if (!t.leader) setStep($("s1"), "error", "연결 안 됨");
  else setStep($("s1"), t.active ? "done" : "idle", "연결됨");
  if (t.active) setStep($("s2"), t.streaming ? "done" : "active", t.streaming ? "" : "연결 중");
  else setStep($("s2"), "idle", "");
  if (t.active) setStep($("s3"), "active", "실행 중");
  else if (!t.can) setStep($("s3"), "error", "CAN 연결 안 됨");
  else if (teleopEndedRecently(t)) setStep($("s3"), "done", "실행 완료");
  else setStep($("s3"), "idle", "");

  // robot (right)
  const ended = teleopEndedRecently(t);
  const st = t.active ? "executing" : ended ? "completed" : "idle";
  $("state-badge").className = `state ${st}`;
  $("state-text").textContent = t.active ? "Teleoperating" : ended ? "Completed" : "Idle";
  $("bar").className = t.active ? "bar running" : ended ? "bar completed" : "bar";
  LAYOUT.robot.querySelector(".fields").classList.toggle("recent", !t.active);
  text($("task"), "Teleoperation");
  text($("obj"), "리더암");
  text($("dst"), "Piper");
  const res = $("result");
  res.classList.toggle("bad", !t.ready && !t.active);
  if (t.active) res.textContent = "리더암 원격 조작 세션 진행 중";
  else if (t.ready) res.textContent = ended ? "실행 완료" : "대기 중";
  else res.textContent = `준비 필요 · ${t.missing.join(", ")}`;

  // history (hero)
  const ol = $("history");
  ol.innerHTML = "";
  if (!t.history.length) {
    ol.innerHTML = '<li class="empty">아직 조작 기록이 없습니다</li>';
    return;
  }
  for (const h of t.history.slice(0, 3)) {
    const li = document.createElement("li");
    li.innerHTML = '<span class="t"></span><span class="c"></span><span class="s"></span>';
    li.querySelector(".t").textContent = hhmm(h.t);
    li.querySelector(".c").textContent = h.status === "running" ? "리더암 조작 세션" : `리더암 조작 세션 · ${fmtElapsed(h.duration)}`;
    const s = li.querySelector(".s");
    s.textContent = h.status === "running" ? "조작 중" : "✓ 완료";
    s.classList.add(h.status);
    ol.appendChild(li);
  }
}

function renderSystem(sys) {
  const pill = $("sys-pill");
  if (!connected) {
    pill.className = "pill sys bad";
    $("sys-text").textContent = "OFFLINE";
    return;
  }
  pill.className = `pill sys ${sys.ready ? "ok" : "warn"}`;
  $("sys-text").textContent = sys.ready ? "SYSTEM ONLINE" : "NOT READY";
  pill.title = `Piper 패널: ${sys.panel ? "실행 중" : "꺼짐"}\n카메라·로봇 연결(station): ${sys.station ? "연결됨" : "꺼짐"}\n` +
    `GR00T TensorRT 서버: ${TRT[sys.trt] || sys.trt}${sys.checkpoint ? ` (${sys.checkpoint})` : ""}\n` +
    `음성 인식: ${sys.voice}\n음성 탭: ${sys.tap}`;
}

function renderCameras(cams) {
  for (const key of ["fpv", "tpv"]) {
    const c = cams[key] || { status: "missing" };
    const card = document.querySelector(`.cam[data-cam="${key}"]`);
    const status = connected ? c.status : "disconnected";
    card.className = `cam ${status}`;
    card.querySelector(".live-text").textContent =
      status === "live" ? "LIVE" : status === "delayed" ? "DELAYED" : "NO SIGNAL";
    card.querySelector(".fps").textContent = c.fps ? `${c.fps.toFixed(0)} fps` : "–";
    let title = "카메라 신호 없음", detail = "";
    if (!connected) { title = "Jetson 연결 끊김"; detail = "대시보드 서버에 다시 연결하는 중입니다"; }
    else if (status === "offline") detail = "카메라·로봇 연결(robot.py station)이 꺼져 있습니다 · Piper 패널을 확인하세요";
    else if (status === "missing") detail = "station은 실행 중이지만 프레임이 아직 없습니다";
    else if (status === "lost") detail = `마지막 프레임 ${c.age?.toFixed(0)}초 전 · 카메라 연결을 확인하세요`;
    card.querySelector(".ov-title").textContent = title;
    card.querySelector(".ov-detail").textContent = detail;
  }
}

function renderVoice(v) {
  const usable = !!(state && state.system.voice_button);
  $("mic-circle").className = `mic-circle ${v.mic}${usable && (v.mic === "idle" || v.mic === "listening" || v.mic === "unlinked") ? " clickable" : ""}`;
  $("mic-text").textContent = micNotice || (v.mic === "idle" && !usable ? "음성 입력 대기 중" : (MIC[v.mic] || v.mic));
  $("mic-text").classList.toggle("bad", !!micNotice);
  const na = ["off", "unlinked", "tap_silent", "loading"].includes(v.mic);
  waveEl.classList.toggle("na", na);
  if (na || v.mic !== "listening") { levelRec = false; }
  if (na) { levelTarget = 0; levelShown = 0; for (const b of waveEl.children) b.style.height = "6px"; }

  const ko = $("ko");
  if (v.ko) text(ko, `“${v.ko}”`);
  else if (v.input === "panel") text(ko, null, "패널에서 직접 시작한 작업");
  else if (v.mic === "listening") text(ko, null, "말씀하세요…");
  else if (v.stages.asr.state === "active") text(ko, null, "받아쓰는 중…");
  else text(ko, null, "음성 입력 대기 중");

  const en = $("en");
  en.classList.remove("bad");
  if (v.stages.match.state === "error") { text(en, "다시 한 번 말씀해주세요"); en.classList.add("bad"); }
  else text(en, null, "");
  fitText(ko, ko.classList.contains("placeholder") ? 30 : 38, 22, 2);
  fitText(en, 22, 15, 2);
}

// Four tracked stages (mic, asr, match, vla) shown as three cards.
function renderProcess(v, r) {
  const { mic, asr, match, vla } = v.stages;
  // 1) 음성 인식: microphone + ASR + choosing the command (one step on screen)
  const errStage = [mic, asr, match].find((st) => st.state === "error");
  if (errStage) setStep($("s1"), "error", "오류");
  else if (asr.state === "skipped") setStep($("s1"), "skipped", "");
  else if (match.state === "done") setStep($("s1"), "done", "");
  else if ([mic, asr, match].some((st) => st.state === "active") || mic.state === "done") setStep($("s1"), "active", "인식 중");
  else setStep($("s1"), "idle", "");

  // 2) 로봇 동작, 3) 완료
  const t = r.trial;
  const current = t && r.task_source === "trial";
  if (vla.state === "error") { setStep($("s2"), "error", "오류"); setStep($("s3"), "idle", ""); }
  else if (vla.state === "active") { setStep($("s2"), "active", "실행 중"); setStep($("s3"), "idle", ""); }
  else if (current && !t.ended) { setStep($("s2"), "active", PHASE[t.phase] || "실행 중"); setStep($("s3"), "idle", ""); }
  else if (current && t.ended) {
    setStep($("s2"), t.outcome === "error" ? "error" : "done", t.outcome === "error" ? "오류" : "");
    if (t.outcome === "completed") setStep($("s3"), "done", "실행 완료");
    else if (t.outcome === "stopped") setStep($("s3"), "skipped", "정지");
    else setStep($("s3"), "error", "오류로 중단");
  } else { setStep($("s2"), "idle", ""); setStep($("s3"), "idle", ""); }
}

function renderRobot(r) {
  $("state-badge").className = `state ${r.state}`;
  $("state-text").textContent = STATE[r.state] || r.state;

  const t = r.trial;
  const bar = $("bar");
  if (r.state === "executing") bar.className = "bar running";
  else if (r.state === "processing" || r.state === "listening") bar.className = "bar waiting";
  else if (["completed", "stopped", "error"].includes(r.state)) bar.className = `bar ${r.state}`;
  else bar.className = "bar";

  const info = r.info;
  LAYOUT.robot.querySelector(".fields").classList.toggle("recent", r.task_source === "recent");
  if (info && info.parsed) {
    text($("task"), info.task.en);
    text($("obj"), info.object.ko || info.object.en);
    text($("dst"), info.destination.ko || info.destination.en);
  } else {
    text($("task"), r.instruction ? r.instruction : null, "–");
    text($("obj"), null, "–");
    text($("dst"), null, "–");
  }

  const res = $("result");
  res.classList.remove("bad");
  if (!t || r.task_source === "voice") {
    res.textContent = r.task_source === "voice" ? "실행 중" : "";
  } else if (r.task_source === "recent") {
    res.textContent = "최근 작업 기록 · 새 음성 명령을 기다리는 중";
  } else if (!t.ended) {
    res.textContent = t.stale ? "오류" : "실행 중";
    res.classList.toggle("bad", !!t.stale);
  } else {
    res.textContent = PHASE[t.phase] || "실행 완료";
    res.classList.toggle("bad", t.outcome === "error");
  }
}

function renderHistory(items) {
  const ol = $("history");
  ol.innerHTML = "";
  if (!items || !items.length) {
    ol.innerHTML = '<li class="empty">아직 명령이 없습니다</li>';
    return;
  }
  for (const h of items.slice(0, 3)) {
    const li = document.createElement("li");
    li.innerHTML = '<span class="t"></span><span class="c"></span><span class="s"></span>';
    li.querySelector(".t").textContent = hhmm(h.t);
    li.querySelector(".c").textContent = h.ko ? `“${h.ko}”` : (h.en || "–");
    li.querySelector(".c").title = [h.ko, h.en].filter(Boolean).join("\n");
    const s = li.querySelector(".s");
    s.textContent = HISTORY[h.status] || h.status;
    s.classList.add(h.status);
    ol.appendChild(li);
  }
}

// Execution time ticks locally between updates.
function tick() {
  if (state && mode === "teleop" && state.teleop) {
    const tp = state.teleop, el = $("timeline");
    const now = Date.now() / 1000 + clockOffset;
    if (tp.active && tp.session_start) {
      el.innerHTML = "";
      el.append("조작 시간 ", Object.assign(document.createElement("b"), { textContent: fmtElapsed(now - tp.session_start) }));
    } else if (teleopEndedRecently(tp) && tp.session_start) {
      el.innerHTML = "";
      el.append("조작 시간 ", Object.assign(document.createElement("b"), { textContent: fmtElapsed(tp.session_end - tp.session_start) }));
    } else el.textContent = "대기 중";
  } else if (state) {
    const r = state.robot, t = r.trial, el = $("timeline");
    if (t && t.started && r.task_source === "trial") {
      const now = Date.now() / 1000 + clockOffset;
      const end = t.ended ? (t.end_time || now) : now;
      el.innerHTML = "";
      el.append("실행 시간 ", Object.assign(document.createElement("b"), { textContent: fmtElapsed(end - t.started) }));
    } else {
      el.textContent = r.state === "processing" || r.state === "listening" ? "실행 중" : "대기 중";
    }
  }
  setTimeout(tick, 100);
}
tick();

// ---------------------------------------------------------------- connections
function startStreams() {
  // Start MJPEG only after the page has loaded, so a camera without frames never keeps it "loading".
  if (document.readyState !== "complete") {
    window.addEventListener("load", startStreams, { once: true });
    return;
  }
  for (const img of document.querySelectorAll(".cam img")) {
    img.onerror = () => setTimeout(() => { img.src = `${img.dataset.src}?t=${Date.now()}`; }, 1000);
    img.src = `${img.dataset.src}?t=${Date.now()}`;
  }
}

function connect() {
  const es = new EventSource("/api/events");
  es.addEventListener("state", (e) => {
    const wasConnected = connected;
    connected = true;
    render(JSON.parse(e.data));
    if (!wasConnected) startStreams();
  });
  es.addEventListener("level", (e) => onLevel(JSON.parse(e.data)));
  es.onerror = () => {
    if (connected) {
      connected = false;
      if (state) render(state);
    }
    if (es.readyState === EventSource.CLOSED) { es.close(); setTimeout(connect, 1000); }
  };
}
setMode(mode);
connect();
