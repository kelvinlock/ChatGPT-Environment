"use strict";
// FillerFix 人機協作介面：三頁式（影片輸入 → 資料分析 → 修正結果）
// 三個分頁只切換顯示；任務資料（分析結果、決定、輸出狀態）都留在 state 裡，切換不會重新分析。

const $ = (s) => document.querySelector(s);
const $$ = (s) => document.querySelectorAll(s);
const state = {
  page: "input",     // 目前分頁：input｜analysis｜result
  user: "", jobId: null, analysis: null, decisions: {}, filter: "all", activeId: null,
  zoom: 1, view: "original", render: null, rs: null, rendering: false, stopAt: null, events: [],
  nav: 0,            // 每次切換工作／回上傳頁就 +1，讓舊的背景等待不會蓋掉新畫面
  lastStage: null, formats: [], histAll: false, delPlan: null,
  users: [],
  jobUser: null,     // 目前開啟任務的素材提供者（取自任務紀錄，與輸入欄位無關）
  histUser: "*",     // 歷史紀錄篩選："*" = 全部提供者
  preview: null,     // 試聽中的片段 {from, to}
  picked: [],        // 第一頁已選擇、尚未開始分析的檔案
  showForm: false,   // 有影片在分析時，仍可回到輸入表單加入下一部
  resultView: "corrected",   // 第三頁目前看的是原始或修正後
  needReload: false, // 重新輸出後，修正版要重新載入
  autoEval: {},      // 已自動送出評估的輸出版本（只自動送一次）
};
const PAGES = ["input", "analysis", "result"];
const PREROLL = 0.5;   // 試聽時在片段前後多播的秒數
const COMMON_FORMATS = ["mp4", "wav", "mp3"];
// 使用場景：目前只作分類與紀錄，不改變分析規則與評分
const USECASE = { teach: "授課影片", interview: "求職面試", speech: "演講簡報" };
const STRICT = { 1: "寬鬆", 2: "標準", 3: "嚴格" };
const DEFAULT_USECASE = "speech";

// ---------- 小工具 ----------
const fmt = (t) => `${Math.floor(t / 60)}:${(t % 60).toFixed(1).padStart(4, "0")}`;
const fmtClock = (t) => `${String(Math.floor(t / 60)).padStart(2, "0")}:${String(Math.floor(t % 60)).padStart(2, "0")}`;
const css = (name) => getComputedStyle(document.documentElement).getPropertyValue(name).trim();
const esc = (s) => String(s ?? "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
const fmtSize = (n) => (n >= 1 << 30 ? `${(n / (1 << 30)).toFixed(1)} GB` : n >= 1 << 20 ? `${(n / (1 << 20)).toFixed(1)} MB` : `${Math.max(1, Math.round(n / 1024))} KB`);
class ApiError extends Error {
  constructor(status, detail) {
    super(typeof detail === "string" ? detail : (detail && detail.message) || `HTTP ${status}`);
    this.status = status; this.detail = detail;
  }
}
async function api(path, opts = {}) {
  let r;
  try { r = await fetch(path, opts); } catch (_) { throw new ApiError(0, "無法連線到 FillerFix，請確認系統仍在執行後再試一次。"); }
  if (!r.ok) {
    let detail = r.statusText;
    try { detail = (await r.json()).detail || detail; } catch (_) {}
    throw new ApiError(r.status, detail);
  }
  return r.json();
}
const postJSON = (path, body) => api(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
function log(type, extra = {}) {
  if (!state.jobId || state.deletingId === state.jobId) return;
  state.events.push({ t: Date.now(), type, ...extra });
}
async function flushEvents() {
  if (!state.jobId || !state.events.length || state.deletingId === state.jobId) return;
  const events = state.events.splice(0);
  try { await postJSON(`/api/jobs/${state.jobId}/events`, { events }); } catch (_) { state.events.unshift(...events); }
}
setInterval(flushEvents, 5000);
const media = () => (state.analysis && !state.analysis.has_video ? $("#audio") : $("#video"));
const pauseMedia = () => { $("#video").pause(); $("#audio").pause(); };
const timeNow = () => new Date().toLocaleTimeString("zh-TW", { hour12: false });
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
function localStorageGet(k) { try { return localStorage.getItem(k); } catch (_) { return null; } }
function localStorageSet(k, v) { try { localStorage.setItem(k, v); } catch (_) {} }
function localStorageDel(k) { try { localStorage.removeItem(k); } catch (_) {} }

// ---------- 提示訊息 ----------
let toastTimer = null;
function toast(text, action) {
  const el = $("#toast");
  el.innerHTML = `<span>${esc(text)}</span>${action ? `<button type="button" class="t-act">${esc(action.label)}</button>` : ""}<button type="button" class="t-x" aria-label="關閉">✕</button>`;
  el.classList.remove("hidden");
  el.querySelector(".t-x").onclick = () => el.classList.add("hidden");
  if (action) el.querySelector(".t-act").onclick = () => { el.classList.add("hidden"); action.run(); };
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.add("hidden"), 10000);
}

// ---------- 使用場景紀錄（依任務編號存在瀏覽器，並寫進任務的操作紀錄 events.jsonl） ----------
const META_KEY = "fillerfix.meta";
function allMeta() { try { return JSON.parse(localStorageGet(META_KEY) || "{}") || {}; } catch (_) { return {}; } }
const jobMeta = (id) => (id && allMeta()[id]) || null;
function saveMeta(id, meta) {
  const m = allMeta(); m[id] = meta; localStorageSet(META_KEY, JSON.stringify(m));
  postJSON(`/api/jobs/${id}/events`, { events: [{ t: Date.now(), type: "job_meta", ...meta }] }).catch(() => {});
}
function dropMeta(id) { const m = allMeta(); if (id in m) { delete m[id]; localStorageSet(META_KEY, JSON.stringify(m)); } }
const usecaseLabel = (id) => {
  const sc = state.jobId === id && state.analysis && state.analysis.metrics ? state.analysis.metrics.scoring : null;
  if (sc && USECASE[sc.usecase]) return USECASE[sc.usecase];   // 評分實際採用的場景（後端記錄）
  const m = jobMeta(id); return m && USECASE[m.usecase] ? USECASE[m.usecase] : "";
};
function currentUsecase() { const r = $("input[name=usecase]:checked"); return r ? r.value : DEFAULT_USECASE; }
function currentStrict() { return $("#strictCustom").checked ? +$("#strictLevel").value : null; }

// =====================================================================
// 全域導航：三個分頁
// =====================================================================
function goPage(p, opts = {}) {
  if (!PAGES.includes(p)) p = "input";
  const prev = state.page;
  state.page = p;
  document.body.dataset.page = p;
  $$(".page").forEach((s) => { s.hidden = s.dataset.page !== p; });
  $$("#steps button").forEach((b) => b.classList.toggle("on", b.dataset.page === p));
  closeMenus();
  placeMedia();
  renderJobViews();
  if (p === "analysis" && state.analysis) {
    requestAnimationFrame(() => { drawTimeline(); if ($("#reportPanel").open) drawRateChart(); });
  }
  if (p === "result") { renderResult(); maybeAutoEval(); }
  updateHash();
  if (prev !== p) { log("page", { to: p }); if (!opts.keepScroll) window.scrollTo(0, 0); }
}
$("#steps").addEventListener("click", (ev) => { const b = ev.target.closest("button[data-page]"); if (b) goPage(b.dataset.page); });
document.addEventListener("click", (ev) => {
  const g = ev.target.closest("[data-goto]");
  if (g) goPage(g.dataset.goto);
});
function updateHash() {
  if (!state.jobId) { if (location.hash) history.replaceState(null, "", location.pathname + location.search); return; }
  history.replaceState(null, "", `${location.pathname}${location.search}#job=${state.jobId}&p=${state.page}`);
}
// 播放器只有一個：依分頁移到第二頁（原始影片）或第三頁（可切換原始／修正後）
function placeMedia() {
  const wrap = $("#mediaWrap");
  const slot = state.page === "analysis" ? $("#slotAnalysis") : state.page === "result" ? $("#slotResult") : $("#mediaHome");
  if (wrap.parentNode !== slot) { pauseMedia(); slot.appendChild(wrap); }
  if (!state.analysis) return;
  if (state.page === "analysis" && state.view !== "original") setAB("original", false);
  if (state.page === "result" && state.rs && state.rs.output && !state.rendering) {
    const want = state.resultView || "corrected";
    if (state.view !== want || state.needReload) { setAB(want, false, true); state.needReload = false; }
  }
}
// 各分頁的「有資料／空狀態」
function renderJobViews() {
  const hasA = !!state.analysis, rs = state.rs || {};
  $("#workspace").classList.toggle("hidden", !hasA);
  $("#analysisEmpty").classList.toggle("hidden", hasA);
  const busy = !!state.waitingJob || state.queue.some((i) => i.status === "waiting" || i.status === "analyzing");
  if (!hasA) {
    $("#analysisEmptyTitle").textContent = busy ? "影片分析中…" : "尚未分析影片";
    $("#analysisEmptyText").textContent = busy ? "分析完成後會自動顯示在這裡，可先到「影片輸入」查看進度。" : "請先在「影片輸入」上傳影片並開始分析。";
    $("#analysisEmpty [data-goto]").textContent = busy ? "查看分析進度" : "前往影片輸入";
  }
  const hasOut = hasA && !!rs.output && !state.rendering;
  $("#resultView").classList.toggle("hidden", !hasOut);
  $("#resultEmpty").classList.toggle("hidden", hasOut);
  if (!hasOut) {
    const go = $("#resultEmptyGo");
    if (state.rendering) {
      $("#resultEmptyTitle").textContent = "正在修正影片…";
      $("#resultEmptyText").textContent = "完成後會自動顯示修正結果。";
      go.dataset.goto = "analysis"; go.textContent = "返回資料分析";
    } else if (hasA) {
      $("#resultEmptyTitle").textContent = "尚未修正影片";
      $("#resultEmptyText").textContent = "請在「資料分析」確認修正內容後，按「確認並修正影片」。";
      go.dataset.goto = "analysis"; go.textContent = "前往資料分析";
    } else {
      $("#resultEmptyTitle").textContent = "尚未修正影片";
      $("#resultEmptyText").textContent = busy ? "影片分析中，請等分析完成後到「資料分析」確認修正內容。" : "請先上傳影片並完成分析。";
      go.dataset.goto = "input"; go.textContent = busy ? "查看分析進度" : "前往影片輸入";
    }
  }
  $$(".renderProgress").forEach((el) => el.classList.toggle("hidden", !state.rendering));
  // 分頁上的完成標記
  const mark = (page, on) => {
    const b = $(`#steps button[data-page=${page}]`);
    let d = b.querySelector(".dot-done");
    if (on && !d) { d = document.createElement("span"); d.className = "dot-done"; d.setAttribute("aria-hidden", "true"); b.appendChild(d); }
    if (!on && d) d.remove();
  };
  mark("analysis", hasA);
  mark("result", hasA && !!rs.output);
}

// =====================================================================
// 第一頁：影片輸入
// =====================================================================
// 素材提供者就是後端的 user：決定任務歸屬與套用哪一份個人慣用語。
// 不另外維護人員名單：姓名每次輸入，只記錄在該筆任務（歷史紀錄）中；開啟首頁時不自動填入。
const cleanName = (raw) => String(raw || "").replace(/\s+/g, " ").trim();
function nameProblem(name) {
  if (!name) return "請輸入素材提供者姓名。";
  if (name.length > 30) return "姓名請在 30 個字以內。";
  if (/[\x00-\x1f/\\]/.test(name)) return "姓名不能包含斜線。";
  return "";
}
function setProvider(name) {
  state.user = name;
  updateProfileLabel();
}
function providerMsg(text) {
  $("#providerMsg").textContent = text;
  $("#providerMsg").classList.toggle("hidden", !text);
}
const profileUser = () => (state.jobId ? state.jobUser : null) || state.user;
function updateProfileLabel() {
  const u = profileUser();
  $("#btnProfile").textContent = u ? `個人慣用語：${u}` : "個人慣用語";
  $("#menuProvider").textContent = state.jobId ? `目前任務：${state.jobUser || "未記錄提供者"}` : (state.user ? `素材提供者：${state.user}` : "尚未輸入素材提供者");
}
$("#providerName").addEventListener("input", () => { setProvider(cleanName($("#providerName").value)); providerMsg(""); updateStartBtn(); });

// 支援格式（以後端實際接受的副檔名為準）
async function loadFormats() {
  state.formats = await api("/api/formats");
  const common = COMMON_FORMATS.filter((f) => state.formats.includes(f)).map((f) => f.toUpperCase());
  $("#fmtCommon").textContent = common.join(" · ");
  $("#fmtAll").textContent = state.formats.map((f) => f.toUpperCase()).join("、");
  $("#file").accept = state.formats.map((f) => "." + f).join(",");
}
const badFormat = (f) => {
  const ext = (f.name.split(".").pop() || "").toLowerCase();
  return state.formats.length && (!f.name.includes(".") || !state.formats.includes(ext)) ? (ext || "?") : null;
};

// 選擇檔案（尚未開始分析）
function pickFiles(list) {
  const files = [...(list || [])];
  if (!files.length) return;
  const bad = files.filter(badFormat);
  state.picked = files.filter((f) => !badFormat(f));
  if (bad.length) {
    $("#uploadMsg").textContent = `不支援：${bad.map((f) => f.name).join("、")}。請改選 ${state.formats.length ? COMMON_FORMATS.map((x) => x.toUpperCase()).join("、") : "影音"} 等格式。`;
    $("#uploadMsg").classList.remove("hidden");
  } else $("#uploadMsg").classList.add("hidden");
  renderPicked();
}
function renderPicked() {
  const ul = $("#picked");
  ul.classList.toggle("hidden", !state.picked.length);
  ul.innerHTML = state.picked.map((f, i) => `<li><span aria-hidden="true">🎬</span><span class="pk-name" title="${esc(f.name)}">${esc(f.name)}</span>
    <span class="pk-size">${fmtSize(f.size)}</span><button type="button" class="icon-btn" data-rm="${i}" aria-label="移除 ${esc(f.name)}">✕</button></li>`).join("");
  updateStartBtn();
}
$("#picked").addEventListener("click", (ev) => {
  const b = ev.target.closest("[data-rm]");
  if (!b) return;
  state.picked.splice(+b.dataset.rm, 1);
  renderPicked();
});
function updateStartBtn() {
  const ready = !nameProblem(state.user) && state.picked.length > 0;
  $("#btnStart").classList.toggle("ready", ready);
  $("#btnStart").firstChild.textContent = state.picked.length > 1 ? `開始分析 ${state.picked.length} 部影片 ` : "開始分析影片 ";
}
$("#btnStart").addEventListener("click", () => {
  const name = cleanName($("#providerName").value);
  const bad = nameProblem(name);
  if (bad) { providerMsg(bad); $("#providerName").focus(); return; }
  if (!state.picked.length) {
    $("#uploadMsg").textContent = "請先選擇要分析的影片或音訊。";
    $("#uploadMsg").classList.remove("hidden");
    return;
  }
  setProvider(name);
  const files = state.picked;
  state.picked = [];
  renderPicked();
  state.showForm = false;
  addFiles(files);
});

// ---------- 上傳（單檔顯示進度；兩部以上顯示佇列） ----------
// 每部影片各自上傳成獨立 job_id，並記下「加入當時」的素材提供者與使用場景。
// 瀏覽器一次上傳一部；後端以單一工作執行緒依加入順序分析，一部失敗不影響其他。
const Q_KEY = "fillerfix.queue";
const Q_LABEL = { waiting: "等待中", analyzing: "分析中", done: "已完成", error: "失敗" };
let qSeq = 0, qUploading = false, qPolling = false;
state.queue = [];
state.queueMode = false;   // 曾有兩部以上就維持佇列畫面，直到清空

const uploadCard = $("#page-input");
const formVisible = () => !$("#uploadIdle").classList.contains("hidden");
["dragover", "dragenter"].forEach((ev) => uploadCard.addEventListener(ev, (e) => { e.preventDefault(); $("#drop").classList.add("over"); }));
["dragleave", "drop"].forEach((ev) => uploadCard.addEventListener(ev, (e) => {
  if (ev === "dragleave" && uploadCard.contains(e.relatedTarget)) return;
  $("#drop").classList.remove("over");
}));
uploadCard.addEventListener("drop", (e) => {
  e.preventDefault();
  if (formVisible()) pickFiles(e.dataTransfer.files);
  else if (!state.user) goForm();
  else addFiles(e.dataTransfer.files);
});
let addMoreMode = false;
$("#file").addEventListener("change", (e) => {
  const files = e.target.files;
  if (addMoreMode) addFiles(files); else pickFiles(files);
  addMoreMode = false;
  $("#file").value = "";
});
$$(".btnAddMore").forEach((b) => b.addEventListener("click", () => {
  if (nameProblem(state.user)) { goForm(); return; }
  addMoreMode = true;
  $("#file").click();
}));
function goForm() { state.showForm = true; renderUploadArea(); $("#providerName").focus(); }
$("#btnQueueNew").addEventListener("click", goForm);

function saveQueue() {
  localStorageSet(Q_KEY, JSON.stringify(state.queue.filter((i) => i.id)
    .map(({ key, name, provider, id, status, error }) => ({ key, name, provider, id, status, error }))));
}
function loadQueue() {
  try {
    const q = JSON.parse(localStorageGet(Q_KEY) || "[]");
    state.queue = q.map((i) => ({ ...i, file: null, details: [] }));
    qSeq = Math.max(0, ...q.map((i) => i.key || 0));
    state.queueMode = state.queue.length > 1;
  } catch (_) { state.queue = []; }
}
function addItemDetail(it, text) { it.details.push({ t: timeNow(), text }); }

function addFiles(list) {
  const files = [...(list || [])];
  if (!files.length) return;
  if (nameProblem(state.user)) { goForm(); return; }
  $("#uploadMsg").classList.add("hidden");
  const provider = state.user;   // 加入當下的輸入；之後修改不影響這些影片
  const meta = { usecase: currentUsecase(), strict: currentStrict() };
  for (const f of files) {
    const ext = badFormat(f);
    const bad = !!ext;
    const it = { key: ++qSeq, file: bad ? null : f, name: f.name, provider, meta, id: null, status: bad ? "error" : "waiting",
      error: bad ? `不支援「.${ext}」檔案。請改選 ${COMMON_FORMATS.map((x) => x.toUpperCase()).join("、")} 等格式。` : null,
      upPct: null, st: null, details: [] };
    addItemDetail(it, bad ? `已選檔案：${f.name}（格式不支援）` : "加入佇列");
    state.queue.push(it);
  }
  if (state.queue.length > 1) state.queueMode = true;
  state.showForm = false;
  renderUploadArea();
  pumpUploads();
  pollQueue();
}

async function pumpUploads() {
  if (qUploading) return;
  qUploading = true;
  try {
    for (;;) {
      const it = state.queue.find((i) => i.status === "waiting" && !i.id && i.file);
      if (!it) break;
      it.uploading = true;
      addItemDetail(it, "開始上傳");
      const fd = new FormData();
      fd.append("file", it.file);
      fd.append("user", it.provider);
      fd.append("usecase", it.meta.usecase);   // 場景決定 V1 評分的參考值與權重
      try {
        const { id } = await xhrUpload(fd, (f) => { it.upPct = f; renderUploadArea(); }, (x) => { it.abort = () => x.abort(); });
        it.id = id;
        if (it.removed) {   // 上傳完成前使用者已把它從佇列刪除：伺服器上的任務一併刪掉
          postJSON(`/api/jobs/${id}/delete`, {}).catch(() => {});
          it.file = null; it.uploading = false; continue;
        }
        saveMeta(id, it.meta);   // 場景由後端記錄並用於評分；嚴格程度只作紀錄
        addItemDetail(it, "上傳完成");
        if (histOpen()) openHistory().catch(() => {});   // 歷史紀錄面板開著：立即列出新任務
      } catch (e) {
        if (it.removed) { it.file = null; it.uploading = false; continue; }   // 使用者取消：不算錯誤
        it.status = "error"; it.error = friendlyError(e); addItemDetail(it, "錯誤：" + e.message);
      }
      it.file = null; it.uploading = false;
      saveQueue(); renderUploadArea(); pollQueue();
    }
  } finally { qUploading = false; }
}

function applyStatus(it, st) {
  it.st = st;
  if (st.stage && st.stage !== it.lastStage) { it.lastStage = st.stage; addItemDetail(it, st.stage); }
  if (st.state === "ready" || st.state === "done") it.status = "done";
  else if (st.state === "error") { it.status = "error"; it.error = friendlyError(new Error(st.stage)); }
  else if (st.interrupted) { it.status = "error"; it.error = "處理已中斷（系統曾重新啟動），請重新上傳。"; }
  else it.status = st.state === "queued" ? "waiting" : "analyzing";
}
async function pollQueue() {
  if (qPolling) return;
  qPolling = true;
  try {
    while (state.queue.some((i) => i.status === "waiting" || i.status === "analyzing")) {
      for (const it of state.queue.filter((i) => i.id && (i.status === "waiting" || i.status === "analyzing"))) {
        const before = it.status;
        try { applyStatus(it, await api(`/api/jobs/${it.id}`)); } catch (e) {
          if (e.status === 404) { it.status = "error"; it.error = "這筆任務已不存在（可能已被刪除）。"; }
        }
        if (before !== "done" && it.status === "done") onItemDone(it);
      }
      saveQueue(); renderUploadArea();
      await sleep(1000);
    }
  } finally { qPolling = false; saveQueue(); renderUploadArea(); }
}
// 單一影片：分析完成且使用者仍在「影片輸入」就自動進入「資料分析」；否則以提示訊息通知
function onItemDone(it) {
  const single = !state.queueMode && state.queue.length === 1;
  if (single && state.page === "input" && !state.showForm && !state.waitingJob) { openQueued(it); return; }
  toast(`「${it.name}」分析完成`, { label: "查看分析結果", run: () => openQueued(it) });
}
function openQueued(it) {
  if (!state.queueMode) { state.queue = state.queue.filter((x) => x !== it); saveQueue(); }
  openOrWait(it.id, "analysis").catch((e) => alert("無法開啟：" + e.message));
}

function itemStage(it) {
  if (it.status === "waiting" && !it.id) {
    return it.uploading ? { label: "正在上傳…", measured: it.upPct != null ? { pct: it.upPct, unit: "上傳" } : null } : { label: "等待上傳…", measured: null };
  }
  if (it.status === "waiting") {
    const n = it.st && it.st.queue_ahead;
    return { label: n ? `正在排隊，前面還有 ${n} 部…` : "正在排隊，等待前一份處理完成…", measured: null };
  }
  return it.st ? stageInfo(it.st) : { label: "處理中…", measured: null };
}
function renderUploadArea() {
  if (state.waitingJob) { renderJobViews(); return; }   // 正在顯示從歷史紀錄開啟、仍在分析中的任務
  const q = state.queue;
  const single = !state.queueMode && q.length === 1 ? q[0] : null;
  const showForm = !q.length || state.showForm;
  $("#uploadIdle").classList.toggle("hidden", !showForm);
  $("#progress").classList.toggle("hidden", showForm || !single);
  $("#queue").classList.toggle("hidden", showForm || !(q.length && !single));
  $("#btnShowQueue").classList.toggle("hidden", !(showForm && q.length));
  if (single) renderSingle(single);
  else if (q.length) renderQueue();
  renderJobViews();
}
function setProcHead(kind) {
  $("#procTitle").textContent = kind === "done" ? "分析完成" : kind === "error" ? "無法完成分析" : "正在分析影片";
  $("#procSpin").classList.toggle("hidden", kind === "done" || kind === "error");
}
function renderSingle(it) {
  const uc = it.meta && USECASE[it.meta.usecase];
  $("#progressFile").textContent = `${it.name}　·　${it.provider || "未記錄"}${uc ? `　·　${uc}` : ""}`;
  setProcHead(it.status);
  $("#progressBody").classList.toggle("hidden", it.status === "error" || it.status === "done");
  $("#progressDone").classList.toggle("hidden", it.status !== "done");
  $("#progressError").classList.toggle("hidden", it.status !== "error");
  if (it.status === "error") $("#progressErrorText").textContent = it.error || "處理失敗";
  else if (it.status !== "done") { const s = itemStage(it); setStage("upload", s.label, s.measured); }
  $("#progressDetail").innerHTML = it.details.map((d) => `<li><span class="t">${d.t}</span>${esc(d.text)}</li>`).join("");
}
function renderQueue() {
  const q = state.queue;
  const n = (s) => q.filter((i) => i.status === s).length;
  $("#queueCount").textContent = `共 ${q.length} 部：等待中 ${n("waiting")}、分析中 ${n("analyzing")}、已完成 ${n("done")}、失敗 ${n("error")}`;
  $("#queueList").innerHTML = q.map((it, idx) => {
    let sub = "", bar = "";
    if (it.status === "done") sub = "分析完成";
    else if (it.status === "error") sub = it.error || "處理失敗";
    else {
      const s = itemStage(it);
      sub = s.label + (s.measured ? ` ${Math.round(s.measured.pct * 100)}%` : "");
      if (s.measured) bar = `<div class="q-bar"><div style="width:${Math.round(s.measured.pct * 100)}%"></div></div>`;
    }
    const active = it.status === "waiting" || it.status === "analyzing";
    const act = `<span class="q-act">${it.status === "done" ? `<button type="button" class="ghost small q-open" data-key="${it.key}">開啟</button>` : ""}`
      + `<button type="button" class="ghost small danger-text q-remove" data-key="${it.key}" title="${active ? "取消並刪除這部影片" : "從佇列移除（歷史紀錄保留）"}">${active ? "刪除" : "移除"}</button></span>`;
    const uc = (it.meta && USECASE[it.meta.usecase]) || usecaseLabel(it.id);
    return `<li class="q-item ${it.status}" data-key="${it.key}" data-id="${esc(it.id || "")}">
      <span class="q-no" aria-label="第 ${idx + 1} 部">${idx + 1}</span>
      <div><span class="q-name" title="${esc(it.name)}">${esc(it.name)}</span>
      <span class="q-sub">${esc(it.provider || "未記錄")}${uc ? `　·　${esc(uc)}` : ""}　·　${esc(sub)}</span>${bar}</div>
      <span class="q-status">${Q_LABEL[it.status]}</span>${act}</li>`;
  }).join("");
}
$("#queueList").addEventListener("click", (ev) => {
  const b = ev.target.closest("button[data-key]");
  if (!b) return;
  const it = state.queue.find((i) => String(i.key) === b.dataset.key);
  if (!it) return;
  if (b.classList.contains("q-open")) openQueued(it);
  else removeQueued(it);
});
// 從佇列移除一部影片。等待／分析中的會先停止並刪除伺服器上的任務；已完成或失敗的只移出佇列
async function removeQueued(it) {
  const active = it.status === "waiting" || it.status === "analyzing";
  if (active && it.id && !confirm(`要刪除「${it.name}」嗎？\n將停止分析並刪除這部影片的資料，無法復原。`)) return;
  const drop = () => {
    state.queue = state.queue.filter((x) => x !== it);
    if (!state.queue.length) state.queueMode = false;
    saveQueue(); renderUploadArea();
  };
  it.removed = true;
  if (!active) { drop(); return; }
  if (!it.id) { if (it.abort) it.abort(); drop(); return; }   // 還沒上傳完：中止上傳即可
  const id = it.id;
  drop();   // 先從畫面移除；伺服器端若無法立即停止，會在停止後自行刪除
  state.deletingIds.add(id);
  try {
    const r = await postJSON(`/api/jobs/${id}/delete`, {});
    if (r.pending) waitGone(id).then(() => state.deletingIds.delete(id));
    else state.deletingIds.delete(id);
  } catch (e) {
    state.deletingIds.delete(id);
    if (e.status !== 404) toast(`刪除「${it.name}」失敗：${e.message}`);
  }
  if (histOpen()) openHistory().catch(() => {});
}
function clearEndedQueue() {
  state.queue = state.queue.filter((i) => i.status === "waiting" || i.status === "analyzing");
  if (state.queue.length <= 1) state.queueMode = state.queue.length === 1 && state.queueMode;
  if (!state.queue.length) state.queueMode = false;
  saveQueue();
}
$("#btnQueueClear").addEventListener("click", () => { clearEndedQueue(); renderUploadArea(); });
$("#btnShowQueue").addEventListener("click", () => { state.showForm = false; renderUploadArea(); });
$("#btnOpenSingle").addEventListener("click", () => { if (state.queue[0]) openQueued(state.queue[0]); });
window.addEventListener("beforeunload", (e) => {
  if (state.queue.some((i) => i.status === "waiting" && !i.id)) { e.preventDefault(); e.returnValue = ""; }   // 還有影片沒上傳完
});

// 以 XHR 上傳，才能取得實際的上傳進度
function xhrUpload(fd, onProgress, onXhr) {
  return new Promise((resolve, reject) => {
    const x = new XMLHttpRequest();
    if (onXhr) onXhr(x);
    x.open("POST", "/api/jobs");
    x.upload.onprogress = (e) => { if (e.lengthComputable) onProgress(e.loaded / e.total); };
    x.onload = () => {
      let body = null;
      try { body = JSON.parse(x.responseText); } catch (_) {}
      if (x.status >= 200 && x.status < 300) resolve(body);
      else reject(new ApiError(x.status, (body && body.detail) || (x.status === 413 ? "檔案太大，無法上傳。" : `上傳失敗（HTTP ${x.status}）`)));
    };
    x.onerror = () => reject(new ApiError(0, "上傳中斷：無法連線到 FillerFix，請確認系統仍在執行後再試一次。"));
    x.onabort = () => reject(new ApiError(0, "已取消上傳"));
    x.send(fd);
  });
}

// 把後端錯誤轉成看得懂的原因；原始訊息放進「處理詳情」
function friendlyError(e) {
  const m = String(e.message || e);
  if (e.status === 0) return m;
  if (/^分析失敗/.test(m)) {
    if (/ffmpeg|ffprobe|Invalid data|moov atom|could not find codec|no such file|Errno|decode/i.test(m)) {
      return "分析失敗：這個檔案可能已損毀，或不是可讀取的影音檔。請換一個檔案再試。";
    }
    if (/CUDA|memory|cudnn|cublas/i.test(m)) return "分析失敗：顯示卡記憶體或驅動程式發生問題。請關閉其他程式後再試一次。";
    return "分析失敗：處理這個檔案時發生錯誤。請換一個檔案或稍後再試。";
  }
  if (/中斷/.test(m)) return m;
  return m.length > 80 ? "處理失敗，詳細原因見「處理詳情」。" : m;
}

// 第一頁切換成「檔名＋進度條＋目前階段」（從歷史紀錄開啟仍在分析中的任務）
function showProcessing(filename, provider) {
  $("#uploadIdle").classList.add("hidden");
  $("#progress").classList.remove("hidden");
  $("#progressBody").classList.remove("hidden");
  $("#progressError").classList.add("hidden");
  $("#progressDetails").open = false;
  setProcHead("analyzing");
  $("#progressFile").textContent = (filename || "") + (provider !== undefined ? `　·　${provider || "未記錄"}` : "");
  $("#progressDetail").innerHTML = "";
  state.lastStage = null;
}
function showProcessError(msg, raw) {
  setProcHead("error");
  $("#progressBody").classList.add("hidden");
  $("#progressError").classList.remove("hidden");
  $("#progressErrorText").textContent = msg;
  if (raw && raw !== msg) addDetail("錯誤：" + raw);
}
function addDetail(text) {
  $("#progressDetail").insertAdjacentHTML("beforeend", `<li><span class="t">${timeNow()}</span>${esc(text)}</li>`);
}
function resetUploadBox() {
  state.waitingJob = null;
  $("#uploadMsg").classList.add("hidden");
  $("#file").value = "";
  renderUploadArea();
}
// 單檔失敗：移除這一筆，回到輸入表單
$("#btnRetryUpload").addEventListener("click", () => {
  state.nav++;
  if (!state.queueMode) state.queue = state.queue.filter((i) => i.status !== "error");
  saveQueue(); resetUploadBox(); goForm();
});

// 關閉目前任務，回到第一頁；任務本身留在歷史紀錄（伺服器上的分析與修正成果不受影響）
async function showUploadPage() {
  state.nav++;
  await flushEvents();
  pauseMedia();
  ["#video", "#audio"].forEach((s) => { const m = $(s); m.removeAttribute("src"); m.load(); });
  state.jobId = null;
  state.jobUser = null;
  state.analysis = null;
  state.rs = null;
  state.render = null;
  state.rendering = false;
  state.stopAt = null;
  state.preview = null;
  state.view = "original";
  state.activeId = null;
  updateProfileLabel();
  resetUploadBox();
  goPage("input");
}
// 右上角 X／「上傳新影片」：回到第一頁並清空輸入欄位
function clearInputs() {
  $("#providerName").value = "";
  setProvider("");
  providerMsg("");
  state.picked = [];
  renderPicked();
  const def = $(`input[name=usecase][value=${DEFAULT_USECASE}]`);
  if (def) def.checked = true;
  $("#strictCustom").checked = false;
  $("#strictLevel").value = 2;
  $("#uploadMsg").classList.add("hidden");
  clearEndedQueue();
  state.showForm = false;
  renderUploadArea();
}
async function closeTask() {
  hideHistory();
  await showUploadPage();
  clearInputs();
}
$("#btnClose").addEventListener("click", closeTask);
$("#btnNewUpload").addEventListener("click", closeTask);

// 開啟工作；仍在分析中就先在第一頁顯示進度；分析失敗或中斷則顯示原因
async function openOrWait(id, landing) {
  const nav = ++state.nav;
  const alive = () => state.nav === nav;
  const st = await api(`/api/jobs/${id}`);
  const showBox = () => {
    state.waitingJob = id;
    $("#queue").classList.add("hidden");
    $("#progressDone").classList.add("hidden");
    showProcessing(st.filename, st.user || "");
    goPage("input");
  };
  // 仍在上傳佇列中的影片：回到第一頁看進度，不另開等待畫面
  if ((st.state === "analyzing" || st.state === "queued") && st.busy && state.queue.some((i) => i.id === id)) {
    state.showForm = false;
    resetUploadBox();
    goPage("input");
    return;
  }
  try {
    if ((st.state === "analyzing" || st.state === "queued") && st.busy) {
      showBox();
      if (!(await waitJob(id, "upload", ["ready", "done"], alive))) return;
      landing = "analysis";
    }
    if (alive()) { state.waitingJob = null; await openJob(id, landing); renderUploadArea(); }
  } catch (e) {
    if (!alive()) return;
    showBox();
    if (st.state === "error") showProcessError(friendlyError(new Error(st.stage)), st.stage);
    else if (st.interrupted) showProcessError("這筆任務的處理已中斷（系統曾重新啟動），請重新上傳。", st.stage);
    else showProcessError(friendlyError(e), e.message);
  }
}

// ---------- 進度：階段文字＋進度條 ----------
// 進度來源：pipeline.py 的 progress(stage, overall) → jobs.py 寫進 status.json 的 stage／progress。
// 大部分階段是固定的整體比例（只代表「到了這一步」），以滑動條呈現；
// band 內的階段由實際處理量換算（Whisper 已辨識秒數、已處理影格數），才顯示該階段的百分比。
const STAGES = {
  "排隊中": { label: "正在排隊，等待前一份處理完成…" },
  "前處理：分離音軌": { label: "正在準備影音…" },
  "前處理：轉成瀏覽器可播放格式": { label: "正在準備影音…" },
  "語音辨識（Whisper）": { label: "正在辨識語音…", band: [0.08, 0.80], unit: "語音辨識" },
  "唇部關鍵點偵測": { label: "正在分析嘴型…（與語音辨識同時進行）", band: [0.80, 0.85], unit: "嘴型分析" },
  "贅詞偵測與語意消歧": { label: "正在找出贅詞與停頓…" },
  "產生診斷報告": { label: "正在產生報告…" },
  "分析完成": { label: "分析完成" },
  "輸出修正影片": { label: "正在準備修正…" },
  "修復音訊": { label: "正在處理音訊…" },
  "重組影格與過渡": { label: "正在重組影片…", band: [0.2, 0.85], unit: "影格處理" },
  "封裝輸出": { label: "正在封裝檔案…" },
  "輸出完成": { label: "修正完成" },
};
function stageInfo(st) {
  const info = STAGES[st.stage] || { label: st.stage === "完成" ? "即將完成…" : (st.stage || "處理中…") };
  let measured = null;
  if (info.band) {
    const [lo, hi] = info.band;
    const f = ((st.progress || 0) - lo) / (hi - lo);
    if (f > 0.001) measured = { pct: Math.min(1, f), unit: info.unit };
  }
  return { label: info.label, measured };
}
// 第二頁底部與第三頁空狀態都有修正進度條，一起更新
const UI = {
  upload: { bar: "#progressBar", fill: "#progressFill", text: "#progressText", pct: "#progressPct" },
  render: { bar: ".renderBar", fill: ".renderFill", text: ".renderText", pct: ".renderPct" },
};
function setStage(ui, label, measured) {
  const u = UI[ui];
  const each = (s, f) => $$(s).forEach(f);
  each(u.text, (el) => { el.textContent = label; });
  if (measured) {
    each(u.bar, (el) => el.classList.remove("indeterminate"));
    each(u.fill, (el) => { el.style.width = `${Math.round(measured.pct * 100)}%`; });
    each(u.pct, (el) => { el.textContent = `${measured.unit} ${Math.round(measured.pct * 100)}%`; });
  } else {
    each(u.bar, (el) => el.classList.add("indeterminate"));
    each(u.fill, (el) => { el.style.width = ""; });
    each(u.pct, (el) => { el.textContent = ""; });
  }
}
// alive：回傳 false 時停止輪詢（使用者已換到別的工作），回傳 null
async function waitJob(id, ui, doneStates, alive = () => true) {
  for (;;) {
    if (!alive()) return null;
    const st = await api(`/api/jobs/${id}`);
    if (!alive()) return null;
    if (doneStates.includes(st.state)) return st;
    if (st.state === "error") throw new Error(st.stage);
    if (st.interrupted) throw new Error("處理已中斷（系統曾重新啟動），請重新上傳。");
    const { label, measured } = stageInfo(st);
    setStage(ui, label, measured);
    if (ui === "upload" && st.stage && st.stage !== state.lastStage) { state.lastStage = st.stage; addDetail(st.stage); }
    await sleep(800);
  }
}

// =====================================================================
// 第二頁：資料分析
// =====================================================================
// landing：開啟後要停在哪一頁；未指定時，已有修正版就到第三頁，否則到第二頁
async function openJob(id, landing) {
  const [analysis, rs, st] = await Promise.all([api(`/api/jobs/${id}/analysis`), api(`/api/jobs/${id}/render-state`), api(`/api/jobs/${id}`)]);
  if (state.jobId && state.jobId !== id) await flushEvents();
  state.jobId = id;
  state.analysis = analysis;
  // 任務歸屬以上傳當時記下的提供者為準；舊任務缺資料就顯示「未記錄」
  state.jobUser = st.user || analysis.user || null;
  const draft = loadDraft(id, analysis);
  state.decisions = (draft && draft.decisions) || analysis.decisions || Object.fromEntries(analysis.edits.map((e) => [e.id, e.tier === "auto"]));
  state.rs = rs;
  state.render = rs.output ? rs.summary : null;
  state.rendering = false;
  state.view = "original";
  state.resultView = "corrected";
  state.needReload = false;
  state.stopAt = null;
  state.preview = null;
  state.activeId = null;   // 清單預設全部收合
  state.filter = "all";
  $$("#tabs button").forEach((x) => x.classList.toggle("on", x.dataset.f === "all"));
  const uc = usecaseLabel(id);
  $("#fileMeta").textContent = [analysis.filename, uc, `素材提供者：${state.jobUser || "未記錄"}`].filter(Boolean).join(" · ");
  $("#fileMeta").title = analysis.filename;
  updateProfileLabel();
  $("#reportLink").href = `/api/jobs/${id}/files/report.pdf`;
  $("#reportLinkMenu").href = `/api/jobs/${id}/files/report.pdf`;
  // 第一次進入：波形、評估分數都收合
  ["#waveDetails", "#reportPanel", "#evalDetails"].forEach((s) => { $(s).open = false; });
  $("#transition").value = (draft && draft.transition) || (rs.record && rs.record.settings.transition) || rs.current_settings.transition || "dissolve";
  const v = $("#video"), a = $("#audio");
  if (analysis.has_video) {
    v.classList.remove("hidden"); a.classList.add("hidden");
    v.src = `/api/jobs/${id}/files/preview.mp4`;
  } else {
    a.classList.remove("hidden"); v.classList.add("hidden");
    a.src = `/api/jobs/${id}/files/preview.wav`;
  }
  renderMetrics();
  renderScoreHint();
  renderList();
  log("analysis_loaded", { edits: analysis.edits.length });
  goPage(landing || (rs.output && !st.busy ? "result" : "analysis"));
  if (st.busy === "render") runRender(false);
  else if (st.busy === "evaluate") pollEval(id);
}

// ---------- 評估分數（預設收合） ----------
// P 的組成（公式不變）：後端 metrics.P_parts；舊任務沒有，就用同一公式由停頓與贅詞數重算（與 report.py 相同）
function pParts(a) {
  const m = a.metrics;
  if (m.P_parts) return m.P_parts;
  const s = a.settings || {}, wf = s.w_filler ?? 1.2, wp = s.w_pause ?? 2.0, pmin = s.pause_min ?? 0.3;
  const excess = (a.pauses || []).reduce((t, p) => t + Math.max(0, p.duration - pmin), 0);
  const fp = wf * 100 * m.filler_count / Math.max(m.char_count || 0, 1), pp = wp * excess;
  const raw = 100 - (fp + pp);
  return { raw, filler_penalty: fp, pause_penalty: pp, pause_excess_seconds: excess, floored: raw < 0 };
}
function floorNote(pp) {
  if (!pp || !pp.floored) return "";
  return `P 已達下限 0（未截斷值 ${pp.raw.toFixed(1)}：贅詞扣 ${pp.filler_penalty.toFixed(1)} 分、停頓扣 ${pp.pause_penalty.toFixed(1)} 分，`
    + `超出 0.3 秒的停頓合計 ${pp.pause_excess_seconds.toFixed(1)} 秒）。停頓扣分依總秒數計算，影片愈長愈容易觸底，0 分之間無法再比較高低。`;
}
const f1 = (v) => (v == null || Number.isNaN(+v) ? "—" : (+v).toFixed(1));
const pct0 = (w) => `${Math.round(w * 100)}%`;
// V1 分數表：原始指標（%）與轉換後的 0–100 分子分數分開列出，並顯示目前場景的參考值與權重
function qBreakdownHTML(sc) {
  if (!sc.valid) return `<div class="err-box"><p>無法有效評分：${esc(sc.invalid_reason || "資料不足")}。系統不會在資料不足時給出分數。</p></div>`;
  const r = sc.raw, sub = sc.sub, w = sc.weights, ref = sc.references;
  return `<table class="q-table"><thead><tr><th>指標</th><th>原始值</th><th>參考值（80 分）</th><th>子分數</th><th>權重</th></tr></thead><tbody>
    <tr><td>聽感負荷 SL</td><td>L = ${f1(r.L)}%</td><td>${ref.L}%</td><td>${f1(sub.SL)}</td><td>${pct0(w.L)}</td></tr>
    <tr><td>冗贅詞密度 SD</td><td>D = ${f1(r.D)}%</td><td>${ref.D}%</td><td>${f1(sub.SD)}</td><td>${pct0(w.D)}</td></tr>
    <tr><td>專業性 SP<br><small>= 0.5 × SD + 0.5 × SS（SS = ${f1(sub.SS)}）</small></td><td>S = ${f1(r.S)}%</td><td>${ref.S}%</td><td>${f1(sub.SP)}</td><td>${pct0(w.P)}</td></tr>
    <tr class="q-total"><td colspan="3">綜合 Q（${esc(sc.usecase_label)}・${esc(sc.version)}）</td><td>${f1(sc.Q)}</td><td>100%</td></tr></tbody></table>
    <p class="muted small q-unit">L、D、S 是原始百分比；SL、SD、SP、Q 是 0～100 分，兩者不同。目前無法分辨停頓用途，所有超過 0.3 秒的停頓都計入 S。</p>`;
}
function renderMetrics() {
  const m = state.analysis.metrics, sc = m.scoring;
  const arc = $("#gaugeArc");
  const len = arc.getTotalLength();
  arc.style.strokeDasharray = `${len}`;
  const gauge = (v) => {
    arc.style.strokeDashoffset = `${len * (1 - (v == null ? 0 : v) / 100)}`;
    arc.style.stroke = v == null ? css("--line") : v >= 80 ? css("--good") : v >= 60 ? css("--review") : css("--auto");
  };
  if (sc) {
    const q = sc.valid ? sc.Q : null;
    $("#pVal").textContent = q == null ? "--" : f1(q);
    $("#gaugeLabel").textContent = "口語表達品質指數 Q";
    $("#pSummary").textContent = q == null ? "· 無法評分" : `· Q ${f1(q)} 分（${sc.usecase_label}）`;
    gauge(q);
    $("#lLabel").textContent = "聽感負荷 L（原始 %）";
    $("#lVal").textContent = `${f1(sc.raw.L)}%`;
    $("#densVal").textContent = `${f1(sc.raw.D)}%`;
    $("#sVal").textContent = `${f1(sc.raw.S)}%`;
    $("#sVal").parentElement.classList.remove("hidden");
    $("#qBreakdown").innerHTML = qBreakdownHTML(sc);
    $("#scoreMethod").classList.remove("hidden");
    $("#pFloor").classList.add("hidden");
  } else {   // 舊任務：沒有指定場景，維持舊版 V0 的 P、L
    $("#pVal").textContent = Math.round(m.P);
    $("#gaugeLabel").textContent = "專業形象指數 P（舊版 V0）";
    $("#pSummary").textContent = `· ${Math.round(m.P)} 分（舊版）`;
    gauge(m.P);
    $("#lLabel").textContent = "聽眾認知負荷 L（舊版）";
    $("#lVal").textContent = `${m.L.toFixed(1)}%`;
    $("#densVal").textContent = `${m.filler_density.toFixed(1)}%`;
    $("#sVal").parentElement.classList.add("hidden");
    $("#qBreakdown").innerHTML = `<p class="muted small">這筆任務建立時沒有指定使用場景，沿用舊版（V0）評分。重新上傳並選擇使用場景可取得新版 Q 評分。</p>`;
    const fl = floorNote(pParts(state.analysis));
    $("#pFloor").textContent = fl;
    $("#pFloor").classList.toggle("hidden", !fl);
  }
  $("#fpmVal").textContent = m.fillers_per_minute.toFixed(1);
  $("#cpmVal").textContent = Math.round(m.speech_rate_cpm);
  $("#pauseVal").textContent = `${m.long_pause_count} 次`;
  $("#meanPauseVal").textContent = `${m.mean_pause.toFixed(2)} 秒`;
  $("#advice").innerHTML = m.advice.map((t) => `<li>${esc(t)}</li>`).join("");
  const terms = Object.entries(m.term_counts);
  const max = Math.max(1, ...terms.map(([, c]) => c));
  // 統計只計「建議修正／待確認」的贅詞；低信心候選只列在清單，不計入次數、密度與 P、L
  const { cand } = editCounts();
  const candNote = cand ? `另有 ${cand} 個低信心候選詞未計入（列在清單的「人工確認」中）。` : "";
  $("#termBars").innerHTML = (terms.length
    ? terms.slice(0, 8).map(([t, c]) => `<div class="term-bar"><span>${esc(t)}</span><div class="b" style="width:${(100 * c) / max}%"></div><span>${c}</span></div>`).join("")
    : `<p class="muted">沒有計入統計的贅詞。</p>`) + (candNote ? `<p class="muted small">${candNote}</p>` : "");
  drawRateChart();
}
function drawRateChart() {
  const cv = $("#rateChart");
  const curve = state.analysis.speech_rate.curve;
  const dpr = window.devicePixelRatio || 1;
  const w = cv.clientWidth, h = 120;
  if (!w) return;   // 收合或不在目前分頁：展開時再畫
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

// ---------- 音訊波形（預設收合） ----------
// 兩種顏色：紅＝建議修正（tier=auto，含長停頓）；橙＝人工確認（其他）
const tierCls = (e) => (e.tier === "auto" ? "auto" : "review");
const timeline = $("#timeline");
function drawTimeline() {
  if (!state.analysis || !$("#waveDetails").open || state.page !== "analysis") return;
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
    const color = css(`--${tierCls(e)}`);
    const x0 = X(e.start), x1 = Math.max(X(e.end), x0 + 3);
    const on = !!state.decisions[e.id];
    g.globalAlpha = on ? 0.55 : 0.16;
    g.fillStyle = color;
    g.fillRect(x0, 14, x1 - x0, 76);
    g.globalAlpha = 1;
    const isActive = e.id === state.activeId;
    g.strokeStyle = isActive ? css("--ink") : color; g.lineWidth = isActive ? 3 : 1;
    g.strokeRect(x0, 14, x1 - x0, 76);
    if (isActive) { g.fillStyle = css("--ink"); g.fillRect(x0, 90, Math.max(x1 - x0, 3), 5); }
  }
  g.fillStyle = css("--muted"); g.font = "10px sans-serif";
  const step = dur > 600 ? 60 : dur > 120 ? 15 : dur > 30 ? 5 : 2;
  for (let t = 0; t <= dur; t += step) g.fillText(fmt(t).replace(/\.\d$/, ""), X(t) + 2, 10);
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
window.addEventListener("resize", () => { drawTimeline(); if (state.analysis && $("#reportPanel").open) drawRateChart(); });
$("#reportPanel").addEventListener("toggle", (e) => { if (e.target.open && state.analysis) drawRateChart(); });
$("#waveDetails").addEventListener("toggle", (e) => { if (e.target.open) drawTimeline(); });
["timeupdate", "seeked", "play"].forEach((ev) => {
  $("#video").addEventListener(ev, onTime); $("#audio").addEventListener(ev, onTime);
});
$("#video").addEventListener("seeking", onSeeking); $("#audio").addEventListener("seeking", onSeeking);
function onSeeking() {
  const m = media(), p = state.preview;
  if (p && (m.currentTime < p.from - 0.25 || m.currentTime > p.to)) { state.preview = null; state.stopAt = null; }
}
function onTime() {
  const m = media();
  if (state.stopAt !== null && m.currentTime >= state.stopAt) { m.pause(); state.stopAt = null; state.preview = null; }
  drawTimeline();
}
function seekOriginal(t) {
  const m = media();
  m.currentTime = state.view === "corrected" && state.render ? origToCorr(t) : t;
}

// 原始 ↔ 修正後時間換算（修正後每個剪接點插入固定長度的過渡）
function gapLen() {
  const r = state.render;
  if (!r || !r.cut_points || !r.cut_points.length) return 0;
  return (r.output_duration - (r.original_duration - r.removed_seconds)) / r.cut_points.length;
}
function origToCorr(t) {
  const r = state.render; let off = 0;
  for (const [a, b] of r.removals || []) {
    if (t >= b) off += (b - a) - gapLen();
    else if (t > a) return a - off;
  }
  return t - off;
}
function corrToOrig(t) {
  const r = state.render; let off = 0;
  for (const [a, b] of r.removals || []) {
    const ca = a - off;
    if (t < ca) break;
    off += (b - a) - gapLen();
    if (t < ca + gapLen()) return b;
  }
  return t + off;
}

// ---------- 確認修正內容（紅＝建議修正、預設修正；橙＝人工確認、預設保留；每列都可自由選擇） ----------
const isPause = (e) => e.type === "pause";
const ROW_LABEL = (e) => (isPause(e) ? `停頓 ${(e.end - e.start).toFixed(1)} 秒` : e.term);
const TIER_TEXT = (e) => (e.tier === "auto" ? "建議修正" : "人工確認");
const TIER_NAME = { auto: "高信心（建議修正）", review: "需人工確認", report: "低信心候選（未計入統計）" };
// 與後端 metrics.filler_count 相同的規則：tier 為 auto／review 的贅詞才計入統計
const isCounted = (e) => !isPause(e) && (e.tier === "auto" || e.tier === "review");
function editCounts() {
  const c = { counted: 0, cand: 0, pause: 0 };
  for (const e of state.analysis.edits) { if (isPause(e)) c.pause++; else if (isCounted(e)) c.counted++; else c.cand++; }
  return c;
}
function countNote(e) {
  if (isPause(e)) {
    const keep = (state.analysis.settings || {}).long_pause_keep;
    return `<p class="count-note">長停頓：選「修正」會縮短為${keep ? ` ${keep} 秒` : "一小段"}停頓。</p>`;
  }
  if (isCounted(e)) return `<p class="count-note">已計入贅詞統計。選「修正」會刪除這個詞。</p>`;
  return `<p class="count-note">低信心候選：未計入贅詞統計。確定是贅詞仍可選「修正」。</p>`;
}
// ---------- 80 分提示 ----------
// 分數沿用口語表達品質指數 Q（scoring.score_v1），以畫面顯示的小數點後一位分數判斷（舊任務沿用 P 的整數分數）；
// 80 分只決定是否顯示提示，不改分數、不改分級，也不動使用者對各片段的決定。無法評分時不顯示提示。
const HINT_SCORE = 80;
function scoreHint(a) {
  const sc = a.metrics.scoring;
  if (sc && !sc.valid) return null;
  const score = sc ? Number(sc.Q.toFixed(1)) : Math.round(a.metrics.P);
  if (score < HINT_SCORE) return null;
  const sug = a.edits.filter((e) => e.tier === "auto");
  const pauses = sug.filter(isPause).length, fills = sug.length - pauses;
  const review = a.edits.filter((e) => !isPause(e) && e.tier !== "auto").length;
  const parts = [];
  if (pauses) parts.push(`${pauses} 處長停頓`);
  if (fills) parts.push(`${fills} 個贅詞`);
  return {
    score, suggested: sug.length, review,
    main: parts.length ? `${f1(score)}／100，建議試聽 ${parts.join("、")}` : `${f1(score)}／100，目前無建議修正項目`,
  };
}
function renderScoreHint() {
  const h = scoreHint(state.analysis), el = $("#scoreHint");
  el.classList.toggle("hidden", !h);
  if (!h) { el.innerHTML = ""; return; }
  const links = [];
  if (h.suggested) links.push(`<button type="button" data-f="auto">只看建議修正</button>`);
  if (h.review) links.push(`<button type="button" data-f="review">只看人工確認</button>`);
  el.innerHTML = `<div class="main"><b>${esc(h.main)}</b></div>`
    + (h.review ? `<div class="sub">另有 ${h.review} 個需人工確認的項目</div>` : "")
    + (links.length ? `<div class="links">${links.join("")}</div>` : "");
}
function setFilter(f) {
  state.filter = f;
  $$("#tabs button").forEach((x) => x.classList.toggle("on", x.dataset.f === f));
  renderList();
}
$("#scoreHint").addEventListener("click", (ev) => { const b = ev.target.closest("button[data-f]"); if (b) setFilter(b.dataset.f); });
function renderList() {
  const list = $("#editList");
  const c = editCounts();
  $("#listSummary").innerHTML = `贅詞 <b>${c.counted}</b>${c.cand ? ` · 候選 <b>${c.cand}</b>` : ""} · 停頓 <b>${c.pause}</b>`;
  const items = state.analysis.edits.filter((e) => state.filter === "all" || tierCls(e) === state.filter);
  list.innerHTML = items.map((e) => {
    const on = !!state.decisions[e.id];
    const active = e.id === state.activeId;
    const row = `<div class="row1">
        <button type="button" class="time" title="跳到 ${fmt(e.start)}">${fmtClock(e.start)}</button>
        <button type="button" class="term-btn" aria-expanded="${active}" title="查看上下文">
          <span class="term">${esc(ROW_LABEL(e))}</span><span class="tier">${TIER_TEXT(e)}</span></button>
        <span class="choice" role="group" aria-label="保留或修正">
          <button type="button" class="rej ${on ? "" : "on"}" aria-pressed="${!on}">保留</button>
          <button type="button" class="acc ${on ? "on" : ""}" aria-pressed="${on}">修正</button>
        </span></div>`;
    const cls = `edit ${tierCls(e)}${on ? "" : " kept"}${active ? " active" : ""}`;
    if (!active) return `<li class="${cls}" data-id="${e.id}">${row}</li>`;
    const ctx = esc(e.context || "").replace(/【(.*?)】/, "<mark>$1</mark>");
    return `<li class="${cls}" data-id="${e.id}">${row}
      <div class="detail">
        ${ctx ? `<div class="ctx">${ctx}</div>` : ""}
        ${countNote(e)}
        <div class="actions"><button type="button" class="play">▶ 試聽</button></div>
        <details class="more why"><summary>判定原因</summary>
          <div class="muted">${TIER_NAME[e.tier] || e.tier}　${fmt(e.start)} – ${fmt(e.end)}${e.personal ? '　<span class="badge personal">個人慣用語</span>' : ""}</div>
          <div class="conf">信心度 <div class="cb"><div style="width:${Math.round(e.confidence * 100)}%"></div></div> ${e.confidence.toFixed(2)}</div>
          ${e.reasons && e.reasons.length ? `<div class="muted">${esc(e.reasons.join("、"))}</div>` : ""}
        </details>
      </div></li>`;
  }).join("") || `<li class="muted">這個分類沒有項目</li>`;
  renderOutput();
}
$("#editList").addEventListener("click", (ev) => {
  const li = ev.target.closest(".edit");
  if (!li) return;
  const id = li.dataset.id;
  const e = state.analysis.edits.find((x) => x.id === id);
  const t = ev.target;
  if (t.closest(".play")) {
    previewEdit(e);
    log("preview", { id });
  } else if (t.closest(".acc") || t.closest(".rej")) {
    const val = !!t.closest(".acc");
    if (!!state.decisions[id] !== val) log("decision", { id, value: val, tier: e.tier });
    state.decisions[id] = val;
    saveDraft();
    renderList(); drawTimeline();
  } else if (t.closest(".time")) {
    // 時間戳定位：跳到該位置（不自動播放）
    state.activeId = id;
    renderList(); drawTimeline();
    seekOriginal(Math.max(0, e.start - 0.3));
    log("seek", { id });
  } else if (t.closest(".term-btn")) {
    state.activeId = state.activeId === id ? null : id;   // 再點一次同一列：收合
    renderList(); drawTimeline();
  }
});
// 試聽：一律在原始版播放該片段（前後各多 PREROLL 秒），播完自動暫停
function previewEdit(e) {
  const from = Math.max(0, e.start - PREROLL), to = e.end + PREROLL;
  const go = () => {
    const m = media();
    state.preview = { from, to };
    state.stopAt = to;
    m.currentTime = from;
    const p = m.play();
    if (p && p.catch) p.catch(() => {});
  };
  state.stopAt = null;
  if (state.view !== "original") setAB("original", true, false, go);
  else go();
}
function selectEdit(id, scroll) {
  state.activeId = id;
  if (state.filter !== "all") {
    const e = state.analysis.edits.find((x) => x.id === id);
    if (e && tierCls(e) !== state.filter) setFilter("all");
  }
  renderList();
  drawTimeline();
  if (scroll) {
    const el = document.querySelector(`.edit[data-id="${id}"]`);
    if (el) el.scrollIntoView({ block: "nearest", behavior: "smooth" });
  }
}
$("#tabs").addEventListener("click", (ev) => { const b = ev.target.closest("button"); if (b) setFilter(b.dataset.f); });
function bulk(action, fn) {
  state.analysis.edits.forEach(fn);
  saveDraft();
  log("bulk", { action }); renderList(); drawTimeline(); closeMenus();
}
$("#acceptAuto").addEventListener("click", () => bulk("accept_auto", (e) => { if (e.tier === "auto") state.decisions[e.id] = true; }));
$("#acceptAll").addEventListener("click", () => bulk("accept_all", (e) => { state.decisions[e.id] = true; }));
$("#rejectAll").addEventListener("click", () => bulk("reject_all", (e) => { state.decisions[e.id] = false; }));

// ---------- 輸出 ----------
// 目前的選擇（每個項目的決定＋會影響輸出的設定），與上次成功輸出的紀錄比對
function currentDecisions() {
  return Object.fromEntries(state.analysis.edits.map((e) => [e.id, !!state.decisions[e.id]]));
}
function currentSettings() {
  return { ...(state.rs ? state.rs.current_settings : {}), transition: $("#transition").value };
}
function pendingChanges() {
  const rec = state.rs && state.rs.record;
  if (!rec) return false;
  const cur = currentDecisions();
  const ids = new Set([...Object.keys(cur), ...Object.keys(rec.decisions || {})]);
  for (const id of ids) if (!!cur[id] !== !!(rec.decisions || {})[id]) return true;
  const cs = currentSettings();
  for (const k of Object.keys(rec.settings || {})) if (JSON.stringify(cs[k]) !== JSON.stringify(rec.settings[k])) return true;
  return false;
}
// 草稿：尚未輸出的決定與設定存在瀏覽器，重新整理後仍能看到「有尚未套用的變更」
const draftKey = (id) => `fillerfix.draft.${id}`;
function saveDraft() {
  if (!state.jobId || !state.analysis) return;
  localStorageSet(draftKey(state.jobId), JSON.stringify({ decisions: currentDecisions(), transition: $("#transition").value }));
}
function loadDraft(id, analysis) {
  let d = null;
  try { d = JSON.parse(localStorageGet(draftKey(id)) || "null"); } catch (_) {}
  if (!d || !d.decisions || !analysis.edits.every((e) => e.id in d.decisions)) return null;
  return d;
}
function breakdown(dec) {
  const b = { fill: 0, pause: 0 };
  for (const e of state.analysis.edits) if (dec[e.id]) { if (isPause(e)) b.pause++; else b.fill++; }
  return b;
}
function breakdownText(b, past) {
  const parts = [];
  if (b.fill) parts.push(`${past ? "已刪除" : "將刪除"} <b>${b.fill}</b> 個贅詞`);
  if (b.pause) parts.push(`${past ? "已縮短" : "將縮短"} <b>${b.pause}</b> 處停頓`);
  return parts.join("、");
}
const TRANSITION_NAME = { dissolve: "交叉溶接", flow: "光流補幀", cut: "直接剪接" };
// 實際摘要：有輸出紀錄就依當時的決定分類，否則只有總處數（舊任務）
function summaryHTML(rs) {
  const s = rs && rs.summary;
  if (!s) return "";
  const rec = rs.record;
  const head = rec && rec.decisions ? (breakdownText(breakdown(rec.decisions), true) || "沒有修正任何項目")
    : `已修正 <b>${s.removed_count}</b> 處`;
  const tr = rec && rec.settings && TRANSITION_NAME[rec.settings.transition] ? `，${TRANSITION_NAME[rec.settings.transition]}` : "";
  if (s.output_duration == null) return `${head}，標記移除 ${Number(s.removed_seconds).toFixed(2)} 秒${tr}`;
  // 實際縮短＝原長 − 新長；與「標記移除」不同，因為每個剪接處會插入短暫過渡（與 PDF 報告同一份數據）
  const shortened = s.shortened_seconds ?? (s.original_duration - s.output_duration);
  const why = s.transition_seconds != null
    ? `標記移除 ${Number(s.removed_seconds).toFixed(2)} 秒；對齊影格後剪掉 ${Number(s.cut_seconds).toFixed(2)} 秒，${(s.cut_points || []).length} 個剪接處的過渡補回 ${Number(s.transition_seconds).toFixed(2)} 秒`
    : `標記移除 ${Number(s.removed_seconds).toFixed(2)} 秒，差額為剪接過渡`;
  return `${head}，影片縮短 <b>${Number(shortened).toFixed(1)}</b> 秒（${fmt(s.original_duration)} → ${fmt(s.output_duration)}）${tr}`
    + `<br><span class="muted small">${why}</span>`;
}
// 第二頁底部：只有一個主要按鈕
// 沒有修正版或有變更 →「確認並修正影片」；已依目前選擇修正過 →「查看修正結果」（不重複輸出）
const upToDate = () => { const rs = state.rs || {}; return !!rs.output && !rs.legacy && !pendingChanges(); };
function renderOutput() {
  if (!state.analysis) return;
  const b = breakdown(currentDecisions());
  $("#selCount").innerHTML = breakdownText(b, false) || "目前沒有選擇要修正的項目，輸出會與原始相同";
  const rs = state.rs || {};
  const btn = $("#btnRender"), status = $("#outStatus");
  status.className = "out-status hidden";
  $("#transition").disabled = state.rendering;
  if (state.rendering) {
    btn.textContent = "修正中…";
    btn.disabled = true; btn.title = "";
  } else if (upToDate()) {
    btn.textContent = "查看修正結果 →";
    btn.disabled = false; btn.title = "";
    status.className = "out-status ok";
    status.textContent = "已依目前的選擇完成修正。";
  } else {
    btn.textContent = rs.output ? "確認並重新修正影片" : "確認並修正影片";
    btn.disabled = evalRunning();
    btn.title = evalRunning() ? "正在計算修正後分數，完成後才能重新修正" : "";
    if (rs.output) {
      status.className = `out-status ${rs.legacy ? "legacy" : "changed"}`;
      status.innerHTML = rs.legacy
        ? `已有先前輸出的修正版。<button type="button" class="link-btn" data-goto="result">查看</button>`
        : `<b>有尚未套用的變更</b>　修正結果頁目前是上次的版本。<button type="button" class="link-btn" data-goto="result">查看上次結果</button>`;
      if (evalRunning()) status.insertAdjacentHTML("beforeend", `<br><span class="small">正在計算修正後分數，完成後才能重新修正。</span>`);
    }
  }
  renderResult();
  renderJobViews();
}
$("#transition").addEventListener("change", () => { saveDraft(); renderOutput(); });

$("#btnRender").addEventListener("click", () => {
  if (upToDate()) { goPage("result"); return; }
  runRender(true);
});
// submit=false：開啟任務時發現它正在輸出，直接接上進度
async function runRender(submit) {
  if (state.rendering && submit) return;   // 防止重複提交
  const id = state.jobId;
  state.rendering = true;
  setStage("render", submit ? "正在送出…" : "正在修正…", null);
  renderOutput();
  try {
    if (submit) {
      log("render_click", { accepted: Object.values(state.decisions).filter(Boolean).length });
      await flushEvents();
      try {
        await postJSON(`/api/jobs/${id}/render`, { decisions: currentDecisions(), transition: $("#transition").value });
      } catch (e) {
        if (e.status !== 409) throw e;
        // 409 可能是另一個分頁已送出輸出，也可能是正在評估修正版：只有前者才接上輸出進度
        const cur = await api(`/api/jobs/${id}`);
        if (cur.busy !== "render") throw new Error(cur.busy === "evaluate" ? "正在計算修正後分數，完成後才能重新修正" : e.message);
        setStage("render", "這筆任務已在修正中，正在等它完成…", null);
      }
    }
    const st = await waitJob(id, "render", ["done"], () => state.jobId === id);
    if (state.jobId !== id || !st) return;   // 使用者已換到別的工作，這份結果留在歷史紀錄
    state.rs = await api(`/api/jobs/${id}/render-state`);
    state.render = state.rs.summary;
    state.rendering = false;
    state.resultView = "corrected";
    state.needReload = true;
    renderOutput();
    // 修正完成：在第二／三頁就直接進入「修正結果」；在第一頁則以提示通知
    if (state.page === "input") toast("影片修正完成", { label: "查看修正結果", run: () => goPage("result") });
    else goPage("result");
    maybeAutoEval();
  } catch (e) {
    if (state.jobId !== id) return;
    state.rendering = false;
    try { state.rs = await api(`/api/jobs/${id}/render-state`); state.render = state.rs.output ? state.rs.summary : null; } catch (_) {}
    renderOutput();
    const status = $("#outStatus");
    status.className = "out-status error";
    status.innerHTML = `<b>修正失敗</b><br><span class="small">${esc(friendlyError(e).replace(/^分析失敗/, "修正失敗"))}</span>${state.rs && state.rs.output ? '<br><span class="muted small">上次成功的修正版仍可在「修正結果」下載。</span>' : ""}`;
    if (state.page === "result") goPage("analysis");
  }
}

// =====================================================================
// 第三頁：修正結果
// =====================================================================
function renderResult() {
  const rs = state.rs || {};
  if (!state.analysis || !rs.output) return;
  const a = state.analysis;
  $("#resultMeta").textContent = [usecaseLabel(state.jobId), a.filename].filter(Boolean).join(" · ");
  $$("#abSwitch button").forEach((x) => x.classList.toggle("on", x.dataset.v === (state.page === "result" ? state.view : state.resultView)));
  const n = $("#resultNotice");
  if (rs.legacy) {
    n.className = "out-status legacy";
    n.innerHTML = `這是先前輸出的版本，沒有當時的設定紀錄。`;
  } else if (pendingChanges()) {
    n.className = "out-status changed";
    n.innerHTML = `<b>資料分析頁有尚未套用的變更</b>，這裡顯示的是上次的修正版。<button type="button" class="link-btn" data-goto="analysis">返回修改清單</button>`;
  } else n.className = "out-status hidden";
  const dl = $("#btnDownload");
  dl.href = `/api/jobs/${state.jobId}/files/${rs.output}?v=${encodeURIComponent((rs.record && rs.record.finished) || "")}`;
  dl.lastChild.textContent = rs.output.endsWith(".m4a") ? "下載修正後音訊" : "下載修正後影片";
  $("#reportLink").href = `/api/jobs/${state.jobId}/files/report.pdf`;
  $("#renderSummary").innerHTML = summaryHTML(rs);
  renderEval();
}

// ---------- 修正前後分數 ----------
// 後端 render-state 只回傳屬於「目前輸出版本」（render_record.json 的 render_id）的評估，
// 存在 data/jobs/<id>/evaluations/<版本>.json。重新輸出產生新版本後會重新評估，
// 不會把舊版分數當成新版結果。評估在背景執行，期間仍可下載修正版。
const EVAL_ROWS = [
  { k: "P", name: "專業形象指數 P（舊版 V0）", show: (v) => v.toFixed(1), better: 1, legacy: true },
  { k: "L", name: "聽眾認知負荷 L（舊版 V0）", show: (v) => `${v.toFixed(1)}%`, better: -1, legacy: true },
  { k: "filler_count", name: "贅詞次數（重新偵測）", show: (v) => String(v), better: -1 },
  { k: "filler_density", name: "贅詞密度", show: (v) => `${v.toFixed(1)}%`, better: -1, legacy: true },
  { k: "long_pause_count", name: "長停頓", show: (v) => `${v} 次`, better: -1 },
];
// V1：綜合 Q、子分數（0–100 分）與原始指標（%）；差值取自後端未四捨五入的結果，顯示時才取到小數點後一位
const V1_ROWS = [
  { k: "Q", name: "口語表達品質指數 Q（分）", get: (c) => c.Q, better: 1, unit: "" },
  { k: "SL", name: "聽感負荷子分數 SL（分）", get: (c) => c.sub.SL, better: 1, unit: "" },
  { k: "SD", name: "冗贅詞密度子分數 SD（分）", get: (c) => c.sub.SD, better: 1, unit: "" },
  { k: "SP", name: "專業性子分數 SP（分）", get: (c) => c.sub.SP, better: 1, unit: "" },
  { k: "SS", name: "　超額停頓子分數 SS（分）", get: (c) => c.sub.SS, better: 1, unit: "" },
  { k: "L", name: "原始：聽感負荷 L（%）", get: (c) => c.raw.L, better: -1, unit: "%" },
  { k: "D", name: "原始：冗贅詞密度 D（%）", get: (c) => c.raw.D, better: -1, unit: "%" },
  { k: "S", name: "原始：超額停頓比例 S（%）", get: (c) => c.raw.S, better: -1, unit: "%" },
];
const signed1 = (v) => { const r = Math.round(v * 10) / 10; return r === 0 ? "±0.0" : r > 0 ? `+${r.toFixed(1)}` : `−${(-r).toFixed(1)}`; };
const evalRunning = () => { const e = state.rs && state.rs.eval; return !!e && (e.state === "queued" || e.state === "running"); };
function signed(v, show) {
  const s = show(Math.abs(v));
  return v > 0 ? `+${s}` : v < 0 ? `−${s}` : "±0";
}
const fmtCreated = (c) => String(c || "").replace("T", " ").slice(0, 16);
function renderEval() {
  const card = $("#scoreCard"), box = $("#evalBox"), rs = state.rs || {};
  if (!rs.output || !state.analysis) { card.innerHTML = ""; box.innerHTML = ""; return; }
  const which = !rs.legacy && pendingChanges() ? "上次的修正版" : "修正版";
  const ev = rs.evaluation && rs.evaluation.version === rs.version ? rs.evaluation : null;
  const run = rs.eval;
  const v1 = !!state.analysis.metrics.scoring;   // 舊任務（沒有場景）沿用舊版 P
  const scB = v1 ? (ev ? ev.original.scoring : state.analysis.metrics.scoring) : null;
  const scA = v1 && ev ? ev.corrected.scoring : null;
  const beforeNum = v1 ? (scB && scB.valid ? scB.Q : null) : Math.round(ev ? ev.original.P : state.analysis.metrics.P);
  const label = v1
    ? `<div class="sc-label">口語表達品質指數 Q（${esc(scB.usecase_label)}・${esc(scB.version)}）</div>`
    : `<div class="sc-label">專業形象指數 P（舊版 V0，未指定場景）</div>`;
  const showNum = (v) => (v == null ? `<span class="sc-invalid">無法評分</span>` : v1 ? f1(v) : String(v));
  const beforeCol = `<div class="sc-before"><small>修正前</small><div class="sc-num">${showNum(beforeNum)}</div></div>`;
  if (ev) {
    let afterNum, d, dTxt, subs = "", extra = "";
    if (v1) {
      afterNum = scA && scA.valid ? scA.Q : null;
      const dl = ev.delta.scoring;
      d = dl ? dl.Q : null;
      dTxt = d == null ? "—" : signed1(d);
      if (dl) subs = `<div class="sc-subs">${["SL:聽感負荷", "SD:冗贅詞密度", "SP:專業性"].map((x) => {
        const [k, nm] = x.split(":");
        return `${nm} ${k} ${f1(scB.sub[k])} → ${f1(scA.sub[k])}（${signed1(dl[k])}）`;
      }).join("<br>")}</div>`;
      const bad = [["原始", scB], ["修正版", scA]].filter(([, c]) => c && !c.valid)
        .map(([nm, c]) => `<p class="muted small">${nm}：無法有效評分（${esc(c.invalid_reason)}）。</p>`).join("");
      extra = bad;
    } else {
      afterNum = Math.round(ev.corrected.P);
      d = afterNum - beforeNum;
      dTxt = d > 0 ? `+${d}` : d < 0 ? `−${-d}` : "±0";
    }
    const cls = d == null ? "flat" : d > 0 ? "" : d < 0 ? "down" : "flat";
    const unit = afterNum == null || d == null ? "" : " 分";
    card.innerHTML = `${label}<div class="sc-row">${beforeCol}<div class="sc-arrow">→</div>
      <div class="sc-after ${d != null && d < 0 ? "down" : ""}"><small>修正後</small><div class="sc-num">${showNum(afterNum)}</div><div class="sc-delta ${cls}">${dTxt}${unit}</div></div></div>
      <div class="sc-line">${showNum(beforeNum).replace(/<[^>]+>/g, "")} → ${showNum(afterNum).replace(/<[^>]+>/g, "")}${d == null ? "" : `（${dTxt} 分）`}</div>${subs}`;
    let rows = "";
    if (v1 && scB && scA) {
      rows += V1_ROWS.map((r) => {
        if (!scB.valid || !scA.valid) {
          const one = (c) => (c.valid || ["L", "D", "S"].includes(r.k) ? `${f1(r.get(c))}${r.unit}` : "無法評分");
          return `<tr><td>${r.name}</td><td>${one(scB)}</td><td>${one(scA)}</td><td class="d">—</td></tr>`;
        }
        const dv = ev.delta.scoring ? ev.delta.scoring[r.k] : null;
        const c = dv == null ? "" : dv * r.better > 0 ? "good" : dv * r.better < 0 ? "bad" : "";
        return `<tr><td>${r.name}</td><td>${f1(r.get(scB))}${r.unit}</td><td>${f1(r.get(scA))}${r.unit}</td><td class="d ${c}">${dv == null ? "—" : signed1(dv) + r.unit}</td></tr>`;
      }).join("");
    }
    rows += EVAL_ROWS.filter((r) => !(v1 && r.legacy)).map((r) => {
      const a = ev.original[r.k], b = ev.corrected[r.k], dd = ev.delta[r.k];
      if (a == null || b == null) return "";
      const dv = dd == null ? b - a : dd;
      const c = dv * r.better > 0 ? "good" : dv * r.better < 0 ? "bad" : "";
      return `<tr><td>${r.name}</td><td>${r.show(a)}</td><td>${r.show(b)}</td><td class="d ${c}">${signed(dv, r.show)}</td></tr>`;
    }).join("");
    // 使用者刪除的數量（輸出摘要）與修正版重新偵測的數量是兩個不同的數字，分開列出
    const sm = rs.summary || {};
    const applied = sm.removed_fillers != null
      ? `<p class="muted small">你刪除了 ${sm.removed_fillers} 個贅詞（其中 ${sm.removed_fillers_counted} 個屬原始統計）、縮短 ${sm.trimmed_pauses} 處長停頓；`
        + `表中「贅詞次數」是重新辨識修正版後偵測到的數量，兩者不是同一個數字。</p>` : "";
    const floors = v1 ? "" : [["原始", ev.original.P_parts], ["修正版", ev.corrected.P_parts]]
      .map(([nm, pp]) => (floorNote(pp) ? `<p class="muted small">${nm}：${esc(floorNote(pp))}</p>` : "")).join("");
    const rule = ev.rules.scoring ? `評分模型：${esc(ev.rules.scoring)}、` : "";
    box.innerHTML = `<div class="eval-head"><b>${which}評估</b><span class="muted small">${esc(fmtCreated(ev.evaluated))}</span></div>
      <table><thead><tr><th></th><th>原始</th><th>修正版</th><th>差值</th></tr></thead><tbody>${rows}</tbody></table>${extra}${applied}${floors}
      ${v1 ? `<p class="muted small">Q 與子分數是 0～100 分；L、D、S 是原始百分比。修正前後使用同一場景、同一版公式與同一份參數。</p>` : ""}
      <details class="more"><summary>評估方式</summary><p class="muted small">以原始影音相同的評分規則，重新分析實際輸出的檔案（${esc(ev.output)}）：
      ${rule}${esc(ev.rules.settings)}、${esc(ev.rules.profile)}、語音辨識 ${esc(ev.rules.asr_model)}（${esc(ev.rules.asr_device)}）。
      修正版每個剪接處有短暫過渡，可能仍被量到短停頓。</p></details>`;
  } else if (run && (run.state === "queued" || run.state === "running")) {
    const pct = Math.round((run.progress || 0) * 100);
    const stage = run.state === "queued" ? "等待其他分析完成…" : `${(STAGES[run.stage] || {}).label || run.stage || "評估中…"}`;
    card.innerHTML = `${label}<div class="sc-row">${beforeCol}<div class="sc-arrow">→</div>
      <div class="sc-after"><small>修正後</small><div class="sc-pending">計算中… ${pct}%</div><div class="bar"><div style="width:${pct}%"></div></div></div></div>
      <div class="sc-foot"><span>${esc(stage)}</span><span>計算期間可先下載</span></div>`;
    box.innerHTML = `<p class="muted small">修正後分數計算完成後，這裡會列出各項指標的前後比較。</p>`;
  } else {
    const err = run && run.state === "error" ? run.error || "評分失敗" : "";
    card.innerHTML = `${label}<div class="sc-row">${beforeCol}<div class="sc-arrow">→</div>
      <div class="sc-after"><small>修正後</small><div class="sc-pending">尚未計算</div></div></div>
      <div class="sc-foot"><span class="${err ? "eval-err" : ""}">${esc(err || "以相同評分規則重新分析修正後的影片。")}</span>
      <button type="button" class="ghost small btnEval">${err ? "重新計算" : "計算修正後分數"}</button></div>`;
    box.innerHTML = `<p class="muted small">完成修正後分數計算後，即可查看各項指標的前後比較。</p>`;
  }
}
// 第三頁打開時自動計算修正後分數（每個輸出版本只自動送出一次；失敗時改由使用者按「重新計算」）
function maybeAutoEval() {
  const rs = state.rs, id = state.jobId;
  if (!id || !rs || !rs.output || state.rendering || state.page !== "result") return;
  if (rs.evaluation && rs.evaluation.version === rs.version) return;
  if (evalRunning()) { pollEval(id); return; }
  if ((rs.eval && rs.eval.state === "error") || state.autoEval[rs.version]) return;
  state.autoEval[rs.version] = true;
  startEval();
}
async function startEval() {
  const id = state.jobId, rs = state.rs;
  if (!id || !rs || !rs.output) return;
  try {
    const r = await postJSON(`/api/jobs/${id}/evaluate`, { version: rs.version });
    if (state.jobId !== id || !state.rs) return;   // 送出期間已換到別的任務
    log("evaluate_click", { version: r.version });
    state.rs.eval = { version: r.version, state: "queued", progress: 0 };
    renderOutput();
    pollEval(id);
  } catch (e) {
    const d = e.detail && typeof e.detail === "object" ? e.detail : null;
    if (d && d.code === "stale") { await refreshRenderState(id); return; }   // 已換成新版本
    if (d && d.code === "busy" && state.rs) { pollEval(id); return; }
    if (state.jobId === id && state.rs) { state.rs.eval = { version: state.rs.version, state: "error", error: e.message }; renderOutput(); }
  }
}
document.addEventListener("click", (ev) => {
  const b = ev.target.closest(".btnEval");
  if (!b) return;
  b.disabled = true;
  startEval();
});
// 回到這個分頁時重新取得輸出狀態：其他分頁可能已重新輸出或完成評估
document.addEventListener("visibilitychange", () => {
  if (document.visibilityState !== "visible" || !state.jobId || state.rendering) return;
  const id = state.jobId;
  refreshRenderState(id).then(() => { if (evalRunning()) pollEval(id); }).catch(() => {});
});
async function refreshRenderState(id) {
  const rs = await api(`/api/jobs/${id}/render-state`);
  if (state.jobId !== id) return;
  state.rs = rs;
  state.render = rs.output ? rs.summary : null;
  renderOutput();
}
let evalPolling = null;
async function pollEval(id) {
  if (evalPolling === id) return;
  evalPolling = id;
  try {
    while (state.jobId === id) {
      const st = await api(`/api/jobs/${id}`);
      if (state.jobId !== id || !state.rs) return;
      const run = st.eval;
      if (!run || (run.state !== "queued" && run.state !== "running")) break;
      if (run.version === state.rs.version) { state.rs.eval = run; renderOutput(); }
      await sleep(1000);
    }
    if (state.jobId === id) await refreshRenderState(id);
  } catch (_) {
    if (state.jobId === id) setTimeout(() => pollEval(id), 3000);
  } finally {
    if (evalPolling === id) evalPolling = null;
  }
}

// ---------- 原始／修正後切換（第三頁） ----------
$("#abSwitch").addEventListener("click", (ev) => {
  const b = ev.target.closest("button");
  if (!b || b.disabled) return;
  state.resultView = b.dataset.v;
  setAB(b.dataset.v);
});
// force：重新輸出後強制重新載入修正版
function setAB(view, logIt = true, force = false, then = null) {
  if (view === state.view && !force) { if (then) then(); return; }
  if (view === "corrected" && !(state.rs && state.rs.output)) return;
  const m = media();
  const wasPlaying = !m.paused;
  let orig = m.currentTime || 0;
  if (state.view === "corrected" && state.render) orig = corrToOrig(orig);
  const t = view === "corrected" && state.render ? origToCorr(orig) : orig;
  const a = state.analysis;
  const src = view === "corrected"
    ? `/api/jobs/${state.jobId}/files/${state.rs.output}?v=${Date.now()}`
    : `/api/jobs/${state.jobId}/files/${a.has_video ? "preview.mp4" : "preview.wav"}`;
  if (logIt && view !== state.view) log("ab_switch", { to: view });
  state.view = view;
  m.src = src;
  m.addEventListener("loadedmetadata", () => {
    if (then) { then(); return; }   // 例如試聽：由呼叫者決定跳到哪裡
    m.currentTime = Math.max(0, t);
    if (wasPlaying) m.play();
  }, { once: true });
  $$("#abSwitch button").forEach((x) => x.classList.toggle("on", x.dataset.v === view));
}

// ---------- 「更多」選單：點選項目或點外面就關閉 ----------
function closeMenus() { $$("details.menu[open]").forEach((d) => { d.open = false; }); }
document.addEventListener("click", (ev) => {
  $$("details.menu[open]").forEach((d) => { if (!d.contains(ev.target)) d.open = false; });
});

// ---------- 個人慣用語檔案 ----------
$("#btnProfile").addEventListener("click", () => { closeMenus(); openProfile(); });
async function openProfile() {
  const user = profileUser();
  if (!user) { alert("請先在「影片輸入」輸入素材提供者姓名，或開啟一筆任務。"); return; }
  state.profUser = user;
  const p = await api(`/api/users/${encodeURIComponent(user)}/profile`);
  $("#profUser").textContent = user;
  $("#profBody").innerHTML = p.terms.map((t) => `<tr><td>${esc(t.term)}${t.custom ? ' <span class="badge personal">自訂</span>' : ""}</td>
    <td>${t.seen}</td><td>${t.accepted}</td><td>${t.rejected}</td><td>${Math.round(t.accept_rate * 100)}%</td>
    <td>${t.custom ? `<button type="button" class="small ghost" data-del="${esc(t.term)}">移除</button>` : ""}</td></tr>`).join("")
    || `<tr><td colspan="6" class="muted">尚無資料，分析並審核影片後會開始累積。</td></tr>`;
  $("#histBody").innerHTML = p.history.map((h) => `<tr><td>${esc(h.created)}</td><td>${esc(h.filename)}</td>
    <td>${esc(USECASE[h.usecase] || "舊版")}</td><td>${h.q_score != null ? f1(h.q_score) : `P ${(h.p_index ?? 0).toFixed(0)}（V0）`}</td><td>${h.filler_count}</td></tr>`).join("")
    || `<tr><td colspan="5" class="muted">尚無紀錄</td></tr>`;
  const dlg = $("#profileDlg");
  if (!dlg.open) dlg.showModal();
}
$("#addTerm").addEventListener("click", async () => {
  const user = state.profUser, term = $("#newTerm").value.trim();
  if (!term || !user) return;
  await postJSON(`/api/users/${encodeURIComponent(user)}/terms`, { term, kind: $("#newKind").value });
  $("#newTerm").value = "";
  openProfile();
});
$("#profBody").addEventListener("click", async (ev) => {
  const term = ev.target.dataset.del;
  if (!term) return;
  await api(`/api/users/${encodeURIComponent(state.profUser)}/terms/${encodeURIComponent(term)}`, { method: "DELETE" });
  openProfile();
});

// ---------- 歷史紀錄面板（預設最近 5 筆）與逐筆刪除 ----------
const HIST_LIMIT = 5;
const STATE_NAME = { queued: "排隊中", analyzing: "分析中", ready: "已分析", rendering: "修正中", done: "已修正", error: "失敗" };
const histOpen = () => !$("#histPanel").classList.contains("hidden");
function hideHistory() { $("#histPanel").classList.add("hidden"); $("#btnJobs").classList.remove("on"); }
$("#btnJobs").addEventListener("click", () => {
  closeMenus();
  if (histOpen()) { hideHistory(); return; }
  state.histAll = false; state.histUser = "*";
  openHistory().catch((e) => alert(e.message));
});
$$(".btnOpenHistory").forEach((b) => b.addEventListener("click", () => { state.histAll = false; state.histUser = "*"; openHistory(); }));
$("#histClose").addEventListener("click", hideHistory);
$("#histUser").addEventListener("change", (e) => { state.histUser = e.target.value; state.histAll = false; openHistory(); });
$("#btnShowAll").addEventListener("click", () => { state.histAll = !state.histAll; openHistory(); });
function jobMsg(text, kind = "ok") {
  const el = $("#jobMsg");
  el.className = `small job-msg ${kind}`;
  el.textContent = text;
  if (!text) el.classList.add("hidden");
}
async function openHistory() {
  const all = await api("/api/jobs");
  // 篩選選項來自歷史紀錄中出現過的姓名（不另存人員名單）
  const users = [...new Set(all.map((j) => j.user).filter(Boolean))].sort((a, b) => a.localeCompare(b, "zh-Hant"));
  const user = state.histUser && state.histUser !== "*" && users.includes(state.histUser) ? state.histUser : "";
  $("#histUser").innerHTML = `<option value="*">全部</option>` + users.map((u) => `<option value="${esc(u)}">${esc(u)}</option>`).join("");
  $("#histUser").value = user || "*";
  const jobs = user ? all.filter((j) => j.user === user) : all;
  const shown = state.histAll ? jobs : jobs.slice(0, HIST_LIMIT);
  $("#jobList").innerHTML = shown.map((j) => {
    const deleting = j.busy === "delete" || state.deletingIds.has(j.id) || !j.deletable;
    const status = deleting ? "刪除中…" : j.delete_incomplete ? "刪除未完成" : j.interrupted ? "已中斷" : (STATE_NAME[j.state] || j.stage || "");
    const del = deleting
      ? `<span class="muted small">刪除中…</span>`
      : `<button type="button" class="small ghost danger-text btnDel" data-id="${esc(j.id)}">${j.delete_incomplete ? "重試刪除" : "刪除"}</button>`;
    const uc = USECASE[j.usecase] || usecaseLabel(j.id);
    return `<li data-id="${esc(j.id)}"><button type="button" class="job-open${j.id === state.jobId ? " current" : ""}">
        <span class="job-name">${esc(j.filename)}</span>
        <small class="muted">${esc(fmtCreated(j.created))}　·　${esc(j.user || "未記錄")}${uc ? `　·　${esc(uc)}` : ""}　·　<span class="${j.delete_incomplete ? "job-warn" : ""}">${esc(status)}</span></small>
        <small class="muted job-id" title="任務編號（job_id）">${esc(j.id)}</small></button>${del}</li>`;
  }).join("") || `<li class="muted">目前沒有歷史紀錄。</li>`;
  const more = jobs.length > HIST_LIMIT;
  $("#btnShowAll").classList.toggle("hidden", !more);
  $("#btnShowAll").textContent = state.histAll ? `只顯示最近 ${HIST_LIMIT} 筆` : `顯示全部（${jobs.length} 筆）`;
  if (!histOpen()) {
    jobMsg("");
    $("#histPanel").classList.remove("hidden");
    $("#btnJobs").classList.add("on");
    window.scrollTo({ top: 0, behavior: "smooth" });
  }
}
$("#jobList").addEventListener("click", async (ev) => {
  const delBtn = ev.target.closest(".btnDel");
  if (delBtn) { openDelete(delBtn.dataset.id); return; }
  const li = ev.target.closest("li[data-id]");
  if (!li || !ev.target.closest(".job-open")) return;
  if (li.querySelector(".job-warn")) { openDelete(li.dataset.id); return; }   // 刪除未完成：直接回到清理視窗
  hideHistory();
  await flushEvents();
  try { await openOrWait(li.dataset.id); } catch (e) { alert("無法開啟：" + e.message); }
});

// 從歷史紀錄直接刪除 data/jobs/<id> 整個資料夾；處理中的任務會先停止再刪除
state.deletingIds = new Set();   // 已送出刪除、等背景工作停止的任務
function renderDeletePlan(plan) {
  state.delPlan = plan;
  $("#delName").textContent = plan.filename || "（未記錄檔名）";
  $("#delTime").textContent = `上傳時間：${fmtCreated(plan.created) || "未記錄"}`;
  $("#delId").textContent = plan.id;
  $("#delDir").textContent = plan.dir || "";
  $("#delCount").textContent = plan.files.length;
  $("#delSize").textContent = fmtSize(plan.total_size || 0);
  $("#delBusy").classList.toggle("hidden", !(plan.busy && plan.busy !== "delete"));
  const rows = plan.files.map((f) => `<li><span>${esc(f.label)}</span><code>${esc(f.name)}</code><span class="fsize">${fmtSize(f.size || 0)}</span></li>`);
  plan.records.forEach((r) => rows.push(`<li><span>${esc(r.label)}</span><code>資料庫紀錄</code><span></span></li>`));
  $("#delFiles").innerHTML = rows.join("");
  $("#delConfirm").disabled = !plan.deletable;
}
function delMsg(html) {
  $("#delMsg").innerHTML = html;
  $("#delMsg").classList.toggle("hidden", !html);
}
async function openDelete(id) {
  jobMsg("");
  let plan;
  try { plan = await api(`/api/jobs/${id}/delete-plan`); } catch (e) {
    if (e.status === 404) { jobMsg("這筆紀錄已經刪除。", "ok"); openHistory(); return; }
    jobMsg(e.message, "err"); return;
  }
  renderDeletePlan(plan);
  delMsg(plan.incomplete ? "<b>這筆紀錄上次沒有刪除完成。</b>按「刪除」會再試一次。" : (plan.deletable ? "" : "這筆紀錄正在刪除中，請稍候。"));
  $("#delConfirm").textContent = plan.incomplete ? "重試刪除" : "刪除";
  $("#delDlg").showModal();
}
$("#delCancel").addEventListener("click", () => { $("#delDlg").close(); state.delPlan = null; });
// 釋放目前開啟、正在播放的任務：停止播放與背景輪詢，避免檔案被佔用或刪除後又寫入
function releaseJob(id) {
  if (state.jobId !== id) return;
  state.events = [];
  pauseMedia();
  ["#video", "#audio"].forEach((s) => { const m = $(s); m.removeAttribute("src"); m.load(); });
}
async function waitGone(id, ms = 600000) {
  const t0 = Date.now();
  while (Date.now() - t0 < ms) {
    try { await api(`/api/jobs/${id}`); } catch (e) { if (e.status === 404) return true; }
    await sleep(1500);
  }
  return false;
}
async function afterDeleted(plan) {
  state.deletingIds.delete(plan.id);
  localStorageDel(draftKey(plan.id));
  dropMeta(plan.id);
  state.queue = state.queue.filter((i) => i.id !== plan.id);
  saveQueue(); renderUploadArea();
  if (state.jobId === plan.id) await showUploadPage();
  if (histOpen()) { await openHistory(); jobMsg(`已刪除「${plan.filename}」`, "ok"); }
  else toast(`已刪除「${plan.filename}」`);
}
$("#delConfirm").addEventListener("click", async () => {
  const plan = state.delPlan;
  if (!plan) return;
  const btn = $("#delConfirm");
  btn.disabled = true; $("#delCancel").disabled = true;
  btn.textContent = "刪除中…";
  delMsg(plan.busy && plan.busy !== "delete" ? "正在停止處理中的工作，最多約 15 秒…" : "");
  state.deletingId = plan.id;
  state.deletingIds.add(plan.id);
  releaseJob(plan.id);
  try {
    const r = await postJSON(`/api/jobs/${plan.id}/delete`, {});
    if (r.ok) {
      $("#delDlg").close(); state.delPlan = null;
      await afterDeleted(plan);
    } else if (r.pending) {
      // 背景工作還沒停下：關閉視窗，停止後伺服器會自動完成刪除
      $("#delDlg").close(); state.delPlan = null;
      if (state.jobId === plan.id) await showUploadPage();
      jobMsg(r.message || "正在停止處理，停止後會自動刪除。", "ok");
      if (histOpen()) openHistory();
      waitGone(plan.id).then((gone) => (gone ? afterDeleted(plan) : (state.deletingIds.delete(plan.id), histOpen() && openHistory())));
    } else {
      // 有檔案刪不掉：保留紀錄，列出原因，可直接重試
      state.deletingIds.delete(plan.id);
      if (r.remaining) renderDeletePlan(r.remaining);
      if (state.jobId === plan.id) await showUploadPage();
      delMsg(`<b>有 ${r.failed.length} 個項目暫時無法刪除</b>，紀錄先保留。<ul>${r.failed.map((f) => `<li>${esc(f.label || "")} <code>${esc(f.path)}</code>：${esc(f.error)}</li>`).join("")}</ul>請關閉正在使用這些檔案的程式（例如影片播放器、檔案總管）後按「重試刪除」。`);
      btn.textContent = "重試刪除";
      btn.disabled = false;
      if (histOpen()) openHistory();
    }
  } catch (e) {
    state.deletingIds.delete(plan.id);
    if (e.status === 404) { $("#delDlg").close(); await afterDeleted(plan); return; }
    delMsg(`<b>刪除失敗：</b>${esc(e.message)}`);
    btn.textContent = "重試刪除"; btn.disabled = false;
    if (histOpen()) openHistory();
  } finally {
    state.deletingId = null;
    $("#delCancel").disabled = false;
  }
});

// ---------- 啟動 ----------
(async function init() {
  const hash = location.hash;   // 先記下網址中的任務與分頁（goPage 會依目前狀態改寫網址）
  localStorageDel("fillerfix.user");   // 舊版會記住上次的提供者；新版開啟首頁時不自動填入
  $("#providerName").value = "";
  await loadFormats().catch(() => {});
  updateProfileLabel();
  updateStartBtn();
  loadQueue();
  renderUploadArea();
  goPage("input");
  pollQueue();
  const m = hash.match(/job=([\w-]+)/);
  if (m) {
    const p = (hash.match(/[&#]p=(\w+)/) || [])[1];
    try { await openOrWait(m[1], PAGES.includes(p) ? p : undefined); } catch (e) { console.warn(e); history.replaceState(null, "", location.pathname); }
  }
})();
