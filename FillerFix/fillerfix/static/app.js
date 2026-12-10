"use strict";
// FillerFix 人機協作介面

const $ = (s) => document.querySelector(s);
const state = {
  user: "", jobId: null, analysis: null, decisions: {}, filter: "all", activeId: null,
  zoom: 1, view: "original", render: null, stopAt: null, events: [],
};
const TIER_NAME = { auto: "建議修正", review: "需人工確認", report: "僅供參考" };

// ---------- 小工具 ----------
const fmt = (t) => `${Math.floor(t / 60)}:${(t % 60).toFixed(1).padStart(4, "0")}`;
const css = (name) => getComputedStyle(document.documentElement).getPropertyValue(name).trim();
const esc = (s) => String(s ?? "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
async function api(path, opts = {}) {
  const r = await fetch(path, opts);
  if (!r.ok) {
    let msg = r.statusText;
    try { msg = (await r.json()).detail || msg; } catch (_) {}
    throw new Error(msg);
  }
  return r.json();
}
function log(type, extra = {}) {
  if (!state.jobId) return;
  state.events.push({ t: Date.now(), type, ...extra });
}
async function flushEvents() {
  if (!state.jobId || !state.events.length) return;
  const events = state.events.splice(0);
  try {
    await api(`/api/jobs/${state.jobId}/events`, {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ events }),
    });
  } catch (_) { state.events.unshift(...events); }
}
setInterval(flushEvents, 5000);
const media = () => (state.analysis && !state.analysis.has_video ? $("#audio") : $("#video"));

// ---------- 使用者 ----------
async function loadUsers() {
  const users = await api("/api/users");
  $("#userlist").innerHTML = users.map((u) => `<option value="${esc(u)}">`).join("");
  const saved = localStorageGet("fillerfix.user");
  if (saved) { $("#user").value = saved; state.user = saved; }
}
function localStorageGet(k) { try { return localStorage.getItem(k); } catch (_) { return null; } }
function localStorageSet(k, v) { try { localStorage.setItem(k, v); } catch (_) {} }
$("#user").addEventListener("change", (e) => { state.user = e.target.value.trim(); localStorageSet("fillerfix.user", state.user); });

// ---------- 上傳 ----------
const drop = $("#drop");
["dragover", "dragenter"].forEach((ev) => drop.addEventListener(ev, (e) => { e.preventDefault(); drop.classList.add("over"); }));
["dragleave", "drop"].forEach((ev) => drop.addEventListener(ev, () => drop.classList.remove("over")));
drop.addEventListener("drop", (e) => { e.preventDefault(); if (e.dataTransfer.files[0]) upload(e.dataTransfer.files[0]); });
$("#file").addEventListener("change", (e) => { if (e.target.files[0]) upload(e.target.files[0]); });

async function upload(file) {
  state.user = $("#user").value.trim();
  if (!state.user) { alert("請先在右上角輸入使用者名稱（用於個人慣用語檔案）"); $("#user").focus(); return; }
  localStorageSet("fillerfix.user", state.user);
  const fd = new FormData();
  fd.append("file", file);
  fd.append("user", state.user);
  showProgress("#progress", "#progressFill", "#progressText", 0, "上傳中…");
  try {
    const { id } = await api("/api/jobs", { method: "POST", body: fd });
    location.hash = `job=${id}`;
    await waitJob(id, "#progress", "#progressFill", "#progressText", ["ready", "done"]);
    await openJob(id);
  } catch (e) {
    $("#progressText").textContent = "錯誤：" + e.message;
  }
}
function showProgress(box, fill, text, frac, msg) {
  $(box).classList.remove("hidden");
  $(fill).style.width = `${Math.round(frac * 100)}%`;
  $(text).textContent = msg;
}
async function waitJob(id, box, fill, text, doneStates) {
  for (;;) {
    const st = await api(`/api/jobs/${id}`);
    showProgress(box, fill, text, st.progress || 0, `${st.stage || ""}（${Math.round((st.progress || 0) * 100)}%）`);
    if (doneStates.includes(st.state)) return st;
    if (st.state === "error") throw new Error(st.stage);
    await new Promise((r) => setTimeout(r, 1000));
  }
}

// ---------- 開啟工作 ----------
async function openJob(id) {
  state.jobId = id;
  const [analysis, st] = await Promise.all([api(`/api/jobs/${id}/analysis`), api(`/api/jobs/${id}`)]);
  state.analysis = analysis;
  state.user = analysis.user;
  $("#user").value = analysis.user;
  state.decisions = analysis.decisions || Object.fromEntries(analysis.edits.map((e) => [e.id, e.tier === "auto"]));
  state.render = st.render || null;
  state.view = "original";
  $("#upload").classList.add("hidden");
  $("#workspace").classList.remove("hidden");
  $("#fileTitle").textContent = analysis.filename;
  const v = $("#video"), a = $("#audio");
  if (analysis.has_video) {
    v.classList.remove("hidden"); a.classList.add("hidden");
    v.src = `/api/jobs/${id}/files/preview.mp4`;
  } else {
    a.classList.remove("hidden"); v.classList.add("hidden");
    a.src = `/api/jobs/${id}/files/preview.wav`;
  }
  renderMetrics();
  renderList();
  drawTimeline();
  renderDownloads();
  document.querySelectorAll("#abSwitch button").forEach((x) => x.classList.toggle("on", x.dataset.v === "original"));
  log("analysis_loaded", { edits: analysis.edits.length });
}

// ---------- 左欄：指標 ----------
function renderMetrics() {
  const m = state.analysis.metrics;
  $("#pVal").textContent = Math.round(m.P);
  const arc = $("#gaugeArc");
  const len = arc.getTotalLength();
  arc.style.strokeDasharray = `${len}`;
  arc.style.strokeDashoffset = `${len * (1 - m.P / 100)}`;
  arc.style.stroke = m.P >= 80 ? "#2e8b57" : m.P >= 60 ? css("--review") : css("--auto");
  $("#lVal").textContent = `${m.L.toFixed(1)}%`;
  $("#densVal").textContent = `${m.filler_density.toFixed(1)}%`;
  $("#fpmVal").textContent = m.fillers_per_minute.toFixed(1);
  $("#cpmVal").textContent = Math.round(m.speech_rate_cpm);
  $("#pauseVal").textContent = `${m.long_pause_count} 次`;
  $("#meanPauseVal").textContent = `${m.mean_pause.toFixed(2)} 秒`;
  $("#advice").innerHTML = m.advice.map((t) => `<li>${esc(t)}</li>`).join("");
  const terms = Object.entries(m.term_counts);
  const max = Math.max(1, ...terms.map(([, c]) => c));
  $("#termBars").innerHTML = terms.length
    ? terms.slice(0, 8).map(([t, c]) => `<div class="term-bar"><span>${esc(t)}</span><div class="b" style="width:${(100 * c) / max}%"></div><span>${c}</span></div>`).join("")
    : `<p class="muted">沒有偵測到贅詞</p>`;
  drawRateChart();
}
function drawRateChart() {
  const cv = $("#rateChart");
  const curve = state.analysis.speech_rate.curve;
  const dpr = window.devicePixelRatio || 1;
  const w = cv.clientWidth, h = 120;
  cv.width = w * dpr; cv.height = h * dpr;
  const g = cv.getContext("2d");
  g.scale(dpr, dpr);
  g.clearRect(0, 0, w, h);
  if (!curve.length) return;
  const maxV = Math.max(60, ...curve.map((c) => c.cpm)) * 1.1;
  const pad = { l: 30, r: 6, t: 8, b: 18 };
  const X = (i) => pad.l + (curve.length === 1 ? 0 : (i / (curve.length - 1)) * (w - pad.l - pad.r));
  const Y = (v) => h - pad.b - (v / maxV) * (h - pad.t - pad.b);
  g.strokeStyle = css("--line"); g.fillStyle = css("--muted"); g.font = "10px sans-serif";
  for (const v of [0, Math.round(maxV / 2)]) {
    g.beginPath(); g.moveTo(pad.l, Y(v)); g.lineTo(w - pad.r, Y(v)); g.stroke();
    g.fillText(String(v), 2, Y(v) + 3);
  }
  g.fillText("時間（每 10 秒）", pad.l, h - 4);
  g.strokeStyle = css("--accent"); g.lineWidth = 2; g.beginPath();
  curve.forEach((c, i) => (i ? g.lineTo(X(i), Y(c.cpm)) : g.moveTo(X(i), Y(c.cpm))));
  g.stroke();
  g.fillStyle = css("--accent");
  curve.forEach((c, i) => { g.beginPath(); g.arc(X(i), Y(c.cpm), 2.5, 0, 7); g.fill(); });
}

// ---------- 中欄：時間軸 ----------
const timeline = $("#timeline");
function drawTimeline() {
  if (!state.analysis) return;
  const wrap = $("#timelineWrap");
  const dpr = window.devicePixelRatio || 1;
  const w = Math.max(wrap.clientWidth - 2, 200) * state.zoom, h = 96;
  timeline.style.width = `${w}px`; timeline.style.height = `${h}px`;
  timeline.width = w * dpr; timeline.height = h * dpr;
  const g = timeline.getContext("2d");
  g.scale(dpr, dpr);
  const dur = state.analysis.duration;
  const X = (t) => (t / dur) * w;
  const peaks = state.analysis.waveform;
  const mid = 52;
  g.fillStyle = css("--report");
  peaks.forEach((p, i) => {
    const x = (i / peaks.length) * w;
    const hh = Math.max(1, p * 34);
    g.fillRect(x, mid - hh, Math.max(1, w / peaks.length), hh * 2);
  });
  for (const e of state.analysis.edits) {
    const color = e.type === "pause" ? css("--pause") : css(`--${e.tier}`);
    const x0 = X(e.start), x1 = Math.max(X(e.end), x0 + 3);
    const on = !!state.decisions[e.id];
    g.globalAlpha = on ? 0.55 : 0.18;
    g.fillStyle = color;
    g.fillRect(x0, 14, x1 - x0, 76);
    g.globalAlpha = 1;
    g.strokeStyle = color; g.lineWidth = e.id === state.activeId ? 2.5 : 1;
    g.strokeRect(x0, 14, x1 - x0, 76);
  }
  g.fillStyle = css("--muted"); g.font = "10px sans-serif";
  const step = dur > 600 ? 60 : dur > 120 ? 15 : dur > 30 ? 5 : 2;
  for (let t = 0; t <= dur; t += step) g.fillText(fmt(t).replace(/\.\d$/, ""), X(t) + 2, 10);
  // 播放指示線（原始時間軸）
  const m = media();
  let t = m.currentTime || 0;
  if (state.view === "corrected" && state.render) t = corrToOrig(t);
  g.strokeStyle = css("--accent"); g.lineWidth = 2;
  g.beginPath(); g.moveTo(X(t), 12); g.lineTo(X(t), h); g.stroke();
}
timeline.addEventListener("click", (ev) => {
  const rect = timeline.getBoundingClientRect();
  const t = ((ev.clientX - rect.left) / rect.width) * state.analysis.duration;
  const hit = state.analysis.edits.find((e) => t >= e.start - 0.05 && t <= e.end + 0.05);
  if (hit) selectEdit(hit.id, true);
  seekOriginal(t);
});
$("#zoom").addEventListener("input", (e) => { state.zoom = +e.target.value; drawTimeline(); });
window.addEventListener("resize", () => { drawTimeline(); if (state.analysis) drawRateChart(); });
["timeupdate", "seeked", "play"].forEach((ev) => {
  $("#video").addEventListener(ev, onTime); $("#audio").addEventListener(ev, onTime);
});
function onTime() {
  const m = media();
  if (state.stopAt !== null && m.currentTime >= state.stopAt) { m.pause(); state.stopAt = null; }
  drawTimeline();
}
function seekOriginal(t) {
  const m = media();
  m.currentTime = state.view === "corrected" && state.render ? origToCorr(t) : t;
}

// 原始 ↔ 修正後時間換算（修正後每個剪接點插入固定長度的過渡）
function gapLen() {
  const r = state.render;
  if (!r || !r.cut_points.length) return 0;
  return (r.output_duration - (r.original_duration - r.removed_seconds)) / r.cut_points.length;
}
function origToCorr(t) {
  const r = state.render; let off = 0;
  for (const [a, b] of r.removals) {
    if (t >= b) off += (b - a) - gapLen();
    else if (t > a) return a - off;
  }
  return t - off;
}
function corrToOrig(t) {
  const r = state.render; let off = 0;
  for (const [a, b] of r.removals) {
    const ca = a - off;
    if (t < ca) break;
    off += (b - a) - gapLen();
    if (t < ca + gapLen()) return b;
  }
  return t + off;
}

// ---------- 右欄：人機協作清單 ----------
function renderList() {
  const list = $("#editList");
  const items = state.analysis.edits.filter((e) => state.filter === "all" || e.tier === state.filter);
  list.innerHTML = items.map((e) => {
    const on = !!state.decisions[e.id];
    const ctx = esc(e.context || "").replace(/【(.*?)】/, "<mark>$1</mark>");
    const cls = e.type === "pause" ? "pause" : e.tier;
    return `<li class="edit ${cls} ${e.id === state.activeId ? "active" : ""}" data-id="${e.id}">
      <div class="row1"><span class="term">${esc(e.term)}</span>
        <span>${e.personal ? '<span class="badge personal">個人慣用語</span> ' : ""}<span class="badge">${e.type === "pause" ? "停頓" : TIER_NAME[e.tier]}</span></span></div>
      <div class="time">${fmt(e.start)} – ${fmt(e.end)}</div>
      ${ctx ? `<div class="ctx">${ctx}</div>` : ""}
      <div class="conf">信心度 <div class="cb"><div style="width:${Math.round(e.confidence * 100)}%"></div></div> ${e.confidence.toFixed(2)}</div>
      ${e.reasons && e.reasons.length ? `<div class="why">${esc(e.reasons.join("、"))}</div>` : ""}
      <div class="actions">
        <button type="button" class="small play">▶ 試聽</button>
        <button type="button" class="small acc ${on ? "on" : ""}">✓ 修正</button>
        <button type="button" class="small rej ${on ? "" : "on"}">✕ 保留</button>
      </div></li>`;
  }).join("") || `<li class="muted">這個分類沒有項目</li>`;
  const n = Object.values(state.decisions).filter(Boolean).length;
  $("#selCount").textContent = `已選 ${n} / ${state.analysis.edits.length} 處`;
}
$("#editList").addEventListener("click", (ev) => {
  const li = ev.target.closest(".edit");
  if (!li) return;
  const id = li.dataset.id;
  const e = state.analysis.edits.find((x) => x.id === id);
  if (ev.target.classList.contains("play")) {
    setAB("original");
    const m = media();
    m.currentTime = Math.max(0, e.start - 1.0);
    state.stopAt = e.end + 1.0;
    m.play();
    log("preview", { id });
  } else if (ev.target.classList.contains("acc") || ev.target.classList.contains("rej")) {
    const val = ev.target.classList.contains("acc");
    if (state.decisions[id] !== val) log("decision", { id, value: val, tier: e.tier });
    state.decisions[id] = val;
  }
  selectEdit(id, false);
});
function selectEdit(id, scroll) {
  state.activeId = id;
  renderList();
  drawTimeline();
  if (scroll) {
    const el = document.querySelector(`.edit[data-id="${id}"]`);
    if (el) el.scrollIntoView({ block: "nearest", behavior: "smooth" });
  }
}
$("#tabs").addEventListener("click", (ev) => {
  const b = ev.target.closest("button");
  if (!b) return;
  state.filter = b.dataset.f;
  document.querySelectorAll("#tabs button").forEach((x) => x.classList.toggle("on", x === b));
  renderList();
});
$("#acceptAuto").addEventListener("click", () => {
  state.analysis.edits.forEach((e) => { if (e.tier === "auto") state.decisions[e.id] = true; });
  log("bulk", { action: "accept_auto" }); renderList(); drawTimeline();
});
$("#rejectAll").addEventListener("click", () => {
  state.analysis.edits.forEach((e) => { state.decisions[e.id] = false; });
  log("bulk", { action: "reject_all" }); renderList(); drawTimeline();
});

// ---------- 輸出 ----------
$("#btnRender").addEventListener("click", async () => {
  log("render_click", { accepted: Object.values(state.decisions).filter(Boolean).length });
  await flushEvents();
  try {
    await api(`/api/jobs/${state.jobId}/render`, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ decisions: state.decisions, transition: $("#transition").value }),
    });
    $("#btnRender").disabled = true;
    const st = await waitJob(state.jobId, "#renderProgress", "#renderFill", "#renderText", ["done"]);
    state.render = st.render;
    $("#renderText").textContent = `完成：修正 ${st.render.removed_count} 處，移除 ${st.render.removed_seconds} 秒（${fmt(st.render.original_duration)} → ${fmt(st.render.output_duration)}）`;
    renderDownloads();
    setAB("corrected", true, true);
  } catch (e) {
    $("#renderText").textContent = "錯誤：" + e.message;
  } finally {
    $("#btnRender").disabled = false;
  }
});
function renderDownloads() {
  const id = state.jobId, a = state.analysis;
  const links = [`<a href="/api/jobs/${id}/files/report.pdf" target="_blank">下載報告（PDF）</a>`];
  if (state.render) {
    const out = a.has_video ? "corrected.mp4" : "corrected.m4a";
    links.unshift(`<a href="/api/jobs/${id}/files/${out}" download>下載修正後${a.has_video ? "影片" : "音檔"}</a>`);
  }
  $("#downloads").innerHTML = links.join("");
  $("#abSwitch [data-v=corrected]").disabled = !state.render;
}

// ---------- 原始／修正後切換 ----------
$("#abSwitch").addEventListener("click", (ev) => {
  const b = ev.target.closest("button");
  if (b && !b.disabled) setAB(b.dataset.v);
});
// force：重新輸出後強制重新載入修正版
function setAB(view, logIt = true, force = false) {
  if (view === state.view && !force) return;
  const m = media();
  const wasPlaying = !m.paused;
  // 先換算回原始時間，再換到目標版本的時間
  let orig = m.currentTime || 0;
  if (state.view === "corrected" && state.render && !force) orig = corrToOrig(orig);
  const t = view === "corrected" && state.render ? origToCorr(orig) : orig;
  const a = state.analysis;
  const src = view === "corrected"
    ? `/api/jobs/${state.jobId}/files/${a.has_video ? "corrected.mp4" : "corrected.m4a"}?v=${Date.now()}`
    : `/api/jobs/${state.jobId}/files/${a.has_video ? "preview.mp4" : "preview.wav"}`;
  if (logIt && view !== state.view) log("ab_switch", { to: view });
  state.view = view;
  m.src = src;
  m.addEventListener("loadedmetadata", () => { m.currentTime = Math.max(0, t); if (wasPlaying) m.play(); }, { once: true });
  document.querySelectorAll("#abSwitch button").forEach((x) => x.classList.toggle("on", x.dataset.v === view));
}

// ---------- 個人慣用語檔案 ----------
$("#btnProfile").addEventListener("click", openProfile);
async function openProfile() {
  const user = $("#user").value.trim();
  if (!user) { alert("請先輸入使用者名稱"); return; }
  const p = await api(`/api/users/${encodeURIComponent(user)}/profile`);
  $("#profUser").textContent = user;
  $("#profBody").innerHTML = p.terms.map((t) => `<tr><td>${esc(t.term)}${t.custom ? ' <span class="badge personal">自訂</span>' : ""}</td>
    <td>${t.seen}</td><td>${t.accepted}</td><td>${t.rejected}</td><td>${Math.round(t.accept_rate * 100)}%</td>
    <td>${t.custom ? `<button type="button" class="small ghost" data-del="${esc(t.term)}">移除</button>` : ""}</td></tr>`).join("")
    || `<tr><td colspan="6" class="muted">尚無資料，分析並審核影片後會開始累積。</td></tr>`;
  $("#histBody").innerHTML = p.history.map((h) => `<tr><td>${esc(h.created)}</td><td>${esc(h.filename)}</td>
    <td>${(h.p_index ?? 0).toFixed(0)}</td><td>${(h.l_index ?? 0).toFixed(1)}%</td><td>${h.filler_count}</td></tr>`).join("")
    || `<tr><td colspan="5" class="muted">尚無紀錄</td></tr>`;
  const dlg = $("#profileDlg");
  if (!dlg.open) dlg.showModal();
}
$("#addTerm").addEventListener("click", async () => {
  const user = $("#user").value.trim(), term = $("#newTerm").value.trim();
  if (!term) return;
  await api(`/api/users/${encodeURIComponent(user)}/terms`, {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ term, kind: $("#newKind").value }),
  });
  $("#newTerm").value = "";
  openProfile();
});
$("#profBody").addEventListener("click", async (ev) => {
  const term = ev.target.dataset.del;
  if (!term) return;
  await api(`/api/users/${encodeURIComponent($("#user").value.trim())}/terms/${encodeURIComponent(term)}`, { method: "DELETE" });
  openProfile();
});

// ---------- 歷史紀錄 ----------
$("#btnJobs").addEventListener("click", async () => {
  const user = $("#user").value.trim();
  const jobs = await api(`/api/jobs${user ? `?user=${encodeURIComponent(user)}` : ""}`);
  $("#jobList").innerHTML = jobs.map((j) => `<li data-id="${esc(j.id)}"><span>${esc(j.filename)}<br><small class="muted">${esc(j.user)} · ${esc(j.created)}</small></span><span class="badge">${esc(j.stage)}</span></li>`).join("")
    || `<li class="muted">沒有紀錄</li>`;
  $("#jobsDlg").showModal();
});
$("#jobList").addEventListener("click", async (ev) => {
  const li = ev.target.closest("li[data-id]");
  if (!li) return;
  $("#jobsDlg").close();
  location.hash = `job=${li.dataset.id}`;
  try { await openJob(li.dataset.id); } catch (e) { alert("無法開啟：" + e.message); }
});

// ---------- 啟動 ----------
(async function init() {
  await loadUsers();
  const m = location.hash.match(/job=([\w-]+)/);
  if (m) {
    try {
      const st = await api(`/api/jobs/${m[1]}`);
      if (st.state === "analyzing" || st.state === "queued") {
        await waitJob(m[1], "#progress", "#progressFill", "#progressText", ["ready", "done"]);
      }
      await openJob(m[1]);
    } catch (e) { console.warn(e); }
  }
})();
