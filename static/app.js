/* Codebase Intelli: front end (no build step). Libraries: marked, DOMPurify, highlight.js, Cytoscape.js (all MIT). */
(() => {
const $ = (s, r = document) => r.querySelector(s);
const el = (tag, cls, html) => { const e = document.createElement(tag); if (cls) e.className = cls; if (html != null) e.innerHTML = html; return e; };
const esc = (s) => String(s).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));

const store = { get: (k) => { try { return localStorage.getItem(k) || ""; } catch { return ""; } }, set: (k, v) => { try { v ? localStorage.setItem(k, v) : localStorage.removeItem(k); } catch {} } };
const getKey = () => store.get("ci_key");
const mySessionIds = () => { try { return JSON.parse(store.get("ci_sessions") || "[]"); } catch { return []; } };
const rememberSession = (id) => store.set("ci_sessions", JSON.stringify([id, ...mySessionIds().filter((x) => x !== id)].slice(0, 12)));
const state = { serverKey: false, demo: null, sid: null, sessions: [], running: false, graphDepth: 1, graphName: null, cy: null, threads: {} };

/* ---------- SSE over fetch (POST) ---------- */
async function sse(url, body, onEvent) {
  const headers = { "Content-Type": "application/json" }; if (getKey()) headers["X-Anthropic-Key"] = getKey();
  const res = await fetch(url, { method: "POST", headers, body: JSON.stringify(body) });
  if (!res.ok) {
    let msg = `Request failed (${res.status})`;
    try { msg = (await res.json()).detail || msg; } catch {}
    const err = new Error(msg); err.status = res.status; throw err;
  }
  const reader = res.body.getReader(), dec = new TextDecoder();
  let buf = "";
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    buf += dec.decode(value, { stream: true });
    let i;
    while ((i = buf.indexOf("\n\n")) >= 0) {
      const chunk = buf.slice(0, i); buf = buf.slice(i + 2);
      if (chunk.startsWith("data: ")) { try { onEvent(JSON.parse(chunk.slice(6))); } catch {} }
    }
  }
}
const getJSON = async (u) => { const r = await fetch(u); if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || r.statusText); return r.json(); };

/* ---------- markdown + citations ---------- */
marked.setOptions({ gfm: true, breaks: false });
const CITE = /([A-Za-z0-9_./-]+\.py):(\d+)(?:\s*[-–]\s*(\d+))?/g;
function linkifyCitations(root) {
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, {
    acceptNode: (n) => n.parentElement.closest("a,pre") ? NodeFilter.FILTER_REJECT : (CITE.test(n.nodeValue) ? (CITE.lastIndex = 0, NodeFilter.FILTER_ACCEPT) : NodeFilter.FILTER_REJECT),
  });
  const nodes = []; while (walker.nextNode()) nodes.push(walker.currentNode);
  for (const n of nodes) {
    const frag = document.createDocumentFragment(); const text = n.nodeValue; let last = 0, m; CITE.lastIndex = 0;
    while ((m = CITE.exec(text))) {
      frag.append(text.slice(last, m.index));
      const a = el("a", "cite"); a.textContent = m[0]; a.dataset.file = m[1]; a.dataset.start = m[2]; a.dataset.end = m[3] || m[2]; a.title = "Open in code viewer";
      frag.append(a); last = m.index + m[0].length;
    }
    frag.append(text.slice(last)); n.replaceWith(frag);
  }
}
function renderMarkdown(target, md, final) {
  target.innerHTML = DOMPurify.sanitize(marked.parse(md || ""));
  if (final) { target.querySelectorAll("pre code").forEach((b) => { try { window.hljs.highlightElement(b); } catch {} }); }
  linkifyCitations(target);
}

/* ---------- code viewer ---------- */
function highlightLines(code) {
  let html; try { html = window.hljs.highlight(code, { language: "python", ignoreIllegals: true }).value; } catch { html = esc(code); }
  const out = []; let open = [];                    // carry open <span> tags across newlines
  for (const line of html.split("\n")) {
    let s = open.join("") + line;
    for (const m of line.matchAll(/<span[^>]*>|<\/span>/g)) { if (m[0] === "</span>") open.pop(); else open.push(m[0]); }
    out.push(s + "</span>".repeat(open.length));
  }
  return out;
}
async function openCode(file, start, end) {
  if (!state.sid) return;
  showTab("code"); document.body.classList.add("panel-open");
  try {
    const d = await getJSON(`/api/sessions/${state.sid}/source?file=${encodeURIComponent(file)}&start=${start}&end=${end || start}`);
    const lines = highlightLines(d.code);
    $("#codeBody").innerHTML = lines.map((h, i) => {
      const n = d.first_line + i, hl = n >= d.start && n <= d.end;
      return `<div class="ln${hl ? " hl" : ""}" data-n="${n}"><span class="n">${n}</span><span class="t hljs">${h || " "}</span></div>`;
    }).join("");
    $("#codeFile").textContent = d.file; $("#codeFile").title = d.file;
    $("#codeRange").textContent = d.start === d.end ? `line ${d.start}` : `lines ${d.start}–${d.end}`;
    $("#codeEmpty").hidden = true; $("#codeWrap").hidden = false;
    const target = $(`.ln[data-n="${d.start}"]`); const sc = $("#codeScroll");
    if (target) sc.scrollTop = Math.max(0, target.offsetTop - 70);
  } catch (e) { $("#codeEmpty").hidden = false; $("#codeWrap").hidden = true; $("#codeEmpty").textContent = e.message; }
}

/* ---------- call graph ---------- */
async function openGraph(name, depth) {
  if (!state.sid) return;
  state.graphName = name; depth = depth || state.graphDepth;
  showTab("graph"); document.body.classList.add("panel-open");
  $("#graphTitle").textContent = name; $("#depthSeg").hidden = false;
  let g; try { g = await getJSON(`/api/sessions/${state.sid}/graph?name=${encodeURIComponent(name)}&depth=${depth}`); }
  catch (e) { $("#graphTitle").textContent = e.message; return; }
  $("#graphTitle").textContent = g.center;
  const short = (id) => id.length > 22 ? "…" + id.slice(-21) : id;
  const els = [
    ...g.nodes.map((n) => ({ data: { id: n.id, label: short(n.id), dist: n.dist, file: n.file, start: n.start, end: n.end } })),
    ...g.edges.map((e, i) => ({ data: { id: "e" + i, source: e.source, target: e.target } })),
  ];
  if (state.cy) state.cy.destroy();
  state.cy = cytoscape({
    container: $("#cy"), elements: els, minZoom: .3, maxZoom: 2.5,
    style: [
      { selector: "node", style: { label: "data(label)", color: "#c9d4df", "font-size": 10, "font-family": "ui-monospace,Menlo,monospace", "text-valign": "bottom", "text-margin-y": 5, "background-color": "#33414f", "border-width": 1.5, "border-color": "#5b6b7c", width: 16, height: 16, "text-outline-width": 3, "text-outline-color": "#0f141b" } },
      { selector: "node[dist = 0]", style: { "background-color": "#10b981", "border-color": "#6ee7b7", width: 26, height: 26, color: "#fff", "font-size": 11, "font-weight": 600 } },
      { selector: "edge", style: { width: 1.4, "line-color": "#3a4859", "target-arrow-color": "#5b6b7c", "target-arrow-shape": "triangle", "curve-style": "bezier", "arrow-scale": .9 } },
      { selector: "node:selected", style: { "border-color": "#fbbf24", "border-width": 3 } },
    ],
    layout: { name: g.nodes.length > 1 ? "concentric" : "grid", concentric: (n) => 10 - n.data("dist"), levelWidth: () => 1, minNodeSpacing: 46, padding: 30, animate: false },
  });
  state.cy.fit(undefined, 50); if (state.cy.zoom() > 1.1) { state.cy.zoom(1.1); state.cy.center(); }
  state.cy.on("tap", "node", (ev) => { const d = ev.target.data(); if (d.file) openCodeKeepGraph(d.file, d.start, d.end); });
  state.cy.on("dbltap", "node", (ev) => openGraph(ev.target.id()));
}
async function openCodeKeepGraph(file, s, e) {   // click a node: show its code without leaving the graph tab
  try {
    const d = await getJSON(`/api/sessions/${state.sid}/source?file=${encodeURIComponent(file)}&start=${s}&end=${e || s}`);
    $("#graphTitle").textContent = `${state.graphName}  ·  ${file}:${s}`;
    state.lastNode = { file, s, e };
  } catch {}
}

/* ---------- tabs ---------- */
function showTab(t) {
  document.querySelectorAll(".tab").forEach((b) => b.classList.toggle("active", b.dataset.tab === t));
  $("#paneCode").hidden = t !== "code"; $("#paneGraph").hidden = t !== "graph";
  if (t === "graph" && state.cy) setTimeout(() => { state.cy.resize(); state.cy.fit(undefined, 50); if (state.cy.zoom() > 1.1) { state.cy.zoom(1.1); state.cy.center(); } }, 30);
}
document.querySelectorAll(".tab").forEach((b) => b.addEventListener("click", () => showTab(b.dataset.tab)));
$("#panelToggle").onclick = () => document.body.classList.toggle("panel-open");
$("#panelClose").onclick = () => document.body.classList.remove("panel-open");
$("#depthSeg").addEventListener("click", (e) => { const d = e.target.dataset.d; if (!d) return; state.graphDepth = +d; document.querySelectorAll("#depthSeg button").forEach((b) => b.classList.toggle("on", b.dataset.d === d)); openGraph(state.graphName, +d); });
document.addEventListener("click", (e) => {
  const c = e.target.closest("a.cite"); if (c) { e.preventDefault(); openCode(c.dataset.file, +c.dataset.start, +c.dataset.end); }
});

/* ---------- sidebar ---------- */
function renderRepos() {
  $("#reposCard").hidden = !state.sessions.length;
  const box = $("#repoList"); box.innerHTML = "";
  for (const s of state.sessions) {
    const b = el("button", "repo-item" + (s.id === state.sid ? " active" : ""));
    b.innerHTML = `<b>${esc(s.repo)}</b><span>${s.num_chunks.toLocaleString()} chunks</span>`;
    b.onclick = () => selectSession(s.id); box.append(b);
  }
}
async function loadOverview() {
  const o = await getJSON(`/api/sessions/${state.sid}/overview`);
  $("#statsCard").hidden = false;
  $("#stats").innerHTML = [[o.num_chunks.toLocaleString(), "code chunks"], [o.files.toLocaleString(), "files"], [Object.keys(o.kinds).length ? (o.kinds.class || 0).toLocaleString() : "0", "classes"]]
    .map(([n, l]) => `<div class="stat"><b>${n}</b><span>${l}</span></div>`).join("");
  const mc = $("#mostCalled"); mc.innerHTML = "";
  o.most_called.forEach((m) => { const b = el("button", "chip"); b.innerHTML = `${esc(m.name)}<small>${m.callers}</small>`; b.title = `${m.callers} callers. Show call graph`; b.onclick = () => openGraph(m.name); mc.append(b); });
  const tf = $("#topFiles"); tf.innerHTML = "";
  o.top_files.forEach((f) => { const b = el("button", "file-row"); b.innerHTML = `<span>${esc(f.file)}</span><span>${f.chunks}</span>`; b.onclick = () => openCode(f.file, 1, 40); tf.append(b); });
}
const SUGGESTIONS = [
  "How does a request travel from the WSGI entry point to my view function and back as a response?",
  "How does routing work: what happens when I register a URL with a decorator?",
  "What happens when a view raises an exception?",
  "Which functions would be risky to change because so much depends on them?",
];
const GENERIC = [
  "Give me a high-level tour: the main modules and how they fit together.",
  "What are the main entry points, and how does a typical call flow through the code?",
  "How are errors handled and surfaced to the caller?",
  "Which functions would be risky to change because so much depends on them?",
];
function renderSuggestions() {
  const box = $("#suggest"); box.innerHTML = "";
  const cur = state.sessions.find((x) => x.id === state.sid);
  (cur && cur.repo !== "pallets/flask" ? GENERIC : SUGGESTIONS).forEach((q) => { const b = el("button", "sug", `<i>→</i><span>${esc(q)}</span>`); b.type = "button"; b.onclick = () => ask(q); box.append(b); });
}

/* ---------- sessions ---------- */
function threadFor(id) {
  if (!state.threads[id]) { state.threads[id] = el("div"); state.threads[id].style.display = "contents"; }
  return state.threads[id];
}
async function selectSession(id) {
  state.sid = id; const s = state.sessions.find((x) => x.id === id);
  $("#repoPill").hidden = !s; if (s) $("#repoPillText").textContent = s.repo;
  const th = $("#thread"); [...th.children].forEach((c) => { if (c.id !== "empty") c.remove(); });
  const t = threadFor(id); th.append(t);
  $("#empty").hidden = t.children.length > 0;
  state.cy && (state.cy.destroy(), state.cy = null); $("#depthSeg").hidden = true; $("#graphTitle").textContent = "Pick a function to see who calls it and what it calls";
  $("#codeEmpty").hidden = false; $("#codeWrap").hidden = true;
  renderRepos(); try { await loadOverview(); } catch {}
}
async function refreshSessions() { const ids = mySessionIds(); state.sessions = ids.length ? await getJSON("/api/sessions?ids=" + ids.join(",")) : []; renderRepos(); }
async function openRepo(url) {   // index (or reuse) a repo and switch to a private session on it
  let ready = null, error = null;
  await sse("/api/index/stream", { github_url: url }, (ev) => { if (ev.type === "stage") $("#progressText").textContent = ev.message + "…"; if (ev.type === "error") error = ev.message; if (ev.type === "ready") ready = ev.session; });
  if (error) throw new Error(error);
  rememberSession(ready.id); await refreshSessions(); await selectSession(ready.id); return ready;
}

$("#indexForm").addEventListener("submit", async (e) => {
  e.preventDefault(); const v = $("#repoInput").value.trim(); if (!v) return;
  const btn = $("#indexBtn"); btn.disabled = true; $("#indexError").hidden = true; $("#progress").hidden = false; $("#progressText").textContent = "Starting…";
  try { await openRepo(v); $("#repoInput").value = ""; renderSuggestions(); }
  catch (err) { $("#indexError").textContent = err.message; $("#indexError").hidden = false; }
  btn.disabled = false; $("#progress").hidden = true;
});

/* ---------- chat ---------- */
const ICON = { semantic_search: ["search", "⌕", "Searched the code for"], get_chunk_by_name: ["read", "▤", "Read"], find_callers: ["callers", "↖", "Found callers of"], find_callees: ["callees", "↘", "Found callees of"], grep_repo: ["grep", "⁂", "Grepped for"] };
function inputLabel(tool, input) { return input.query || input.name || input.pattern || ""; }
function parseItem(tool, text) {                  // turn a result line into an action
  let m;
  if ((m = text.match(/^(\S.*?)\s{2}(\S+\.py):(\d+)(?:-(\d+))?/))) return { kind: "code", file: m[2], s: +m[3], e: +(m[4] || m[3]), label: m[1], rest: `${m[2]}:${m[3]}${m[4] ? "–" + m[4] : ""}` };
  if ((m = text.match(/^(\S+):(\d+)\s{2}(.*)$/))) return { kind: "code", file: m[1], s: +m[2], e: +m[2], label: m[3] || m[1], rest: `${m[1]}:${m[2]}` };
  if (!/^error:/.test(text)) return { kind: "graph", name: text, label: text };
  return { kind: "text", label: text };
}
function addAssistant(thread) {
  const wrap = el("div", "msg assistant"); wrap.append(el("div", "avatar", `<svg viewBox="0 0 32 32" width="17" height="17"><path d="M9 11l-4 5 4 5M23 11l4 5-4 5M18 9l-4 14" stroke="#052e22" stroke-width="2.8" fill="none" stroke-linecap="round" stroke-linejoin="round"/></svg>`));
  const body = el("div", "a-body"); wrap.append(body);
  const trace = el("div", "trace"); const head = el("button", "trace-head", `<span class="spinner"></span><span class="tt">Agent working</span><span class="meta">reading the codebase</span><span class="caret">▾</span>`); head.type = "button";
  const tb = el("div", "trace-body"); trace.append(head, tb); head.onclick = () => trace.classList.toggle("collapsed");
  const ans = el("div", "answer"); body.append(trace, ans); thread.append(wrap);
  return { wrap, body, trace, head, tb, ans };
}
function scrollDown() { const t = $("#thread"); t.scrollTop = t.scrollHeight; }

async function ask(question) {
  if (state.running || !state.sid) return; question = question.trim(); if (!question) return;
  if (!getKey() && !state.serverKey) { state.pending = question; openKey("Add your Anthropic API key to ask questions."); return; }
  state.running = true; $("#sendBtn").disabled = true; $("#empty").hidden = true;
  const thread = threadFor(state.sid);
  thread.append(el("div", "msg user", `<div class="bubble">${esc(question)}</div>`));
  const m = addAssistant(thread); scrollDown();
  const steps = {}; let buf = "", nTools = 0, raf = 0, firstGraph = null, finished = false;
  const paint = () => { raf = 0; renderMarkdown(m.ans, buf, false); m.ans.classList.add("cursor"); scrollDown(); };

  try {
    await sse("/api/ask/stream", { session_id: state.sid, question }, (ev) => {
      if (ev.type === "text") { buf += ev.delta; if (!raf) raf = requestAnimationFrame(paint); }
      else if (ev.type === "turn_end") {
        if (raf) { cancelAnimationFrame(raf); raf = 0; }
        if (ev.tools) { const t = buf.trim(); if (t) m.tb.append(el("div", "note", esc(t.length > 190 ? t.slice(0, 187) + "…" : t))); buf = ""; m.ans.innerHTML = ""; m.ans.classList.remove("cursor"); }
      }
      else if (ev.type === "tool_call") {
        nTools++; const [cls, glyph, verb] = ICON[ev.tool] || ["search", "•", ev.tool];
        const row = el("div", "step"); row.append(el("div", "ico " + cls, glyph));
        const info = el("div"); info.innerHTML = `<div class="step-title"><b>${verb}</b> <code>${esc(inputLabel(ev.tool, ev.input))}</code><span class="step-meta">running…</span></div><div class="items"></div>`;
        row.append(info); m.tb.append(row); steps[ev.id] = info;
        if (!firstGraph && (ev.tool === "get_chunk_by_name" || ev.tool === "find_callers" || ev.tool === "find_callees")) firstGraph = ev.input.name;
        m.head.querySelector(".meta").textContent = `${nTools} tool call${nTools > 1 ? "s" : ""}`; scrollDown();
      }
      else if (ev.type === "tool_result") {
        const info = steps[ev.id]; if (!info) return;
        info.querySelector(".step-meta").textContent = `${ev.count} result${ev.count === 1 ? "" : "s"}`;
        const box = info.querySelector(".items");
        ev.items.forEach((t) => {
          const it = parseItem(ev.tool, t); const b = el("button", "item"); b.type = "button";
          if (it.kind === "text") { b.textContent = it.label; b.style.cursor = "default"; }
          else { b.innerHTML = it.kind === "code" ? `${esc(it.label)}  <span class="fl">${esc(it.rest)}</span>` : esc(it.label); b.title = it.kind === "code" ? "Open code" : "Show call graph";
            b.onclick = () => it.kind === "code" ? openCode(it.file, it.s, it.e) : openGraph(it.name); }
          box.append(b);
        });
      }
      else if (ev.type === "done") {
        finished = true; if (raf) { cancelAnimationFrame(raf); raf = 0; }
        m.ans.classList.remove("cursor"); renderMarkdown(m.ans, ev.answer, true);
        m.trace.classList.add("finished", "collapsed");
        m.head.querySelector(".tt").textContent = `Used ${nTools} tool call${nTools === 1 ? "" : "s"}`;
        m.head.querySelector(".meta").textContent = `${ev.seconds}s · ${ev.turns} turn${ev.turns === 1 ? "" : "s"}`;
        const foot = el("div", "a-foot"); const cp = el("button", null, "Copy answer"); cp.type = "button";
        cp.onclick = () => { navigator.clipboard.writeText(ev.answer); cp.textContent = "Copied"; setTimeout(() => (cp.textContent = "Copy answer"), 1400); };
        const gb = firstGraph && el("button", null, `Show call graph for ${firstGraph}`); if (gb) { gb.type = "button"; gb.onclick = () => openGraph(firstGraph); }
        foot.append(cp); gb && foot.append(gb); m.body.append(foot); scrollDown();
        const firstCite = m.ans.querySelector("a.cite"); if (firstCite) openCode(firstCite.dataset.file, +firstCite.dataset.start, +firstCite.dataset.end);
        if (firstGraph) { state.graphName = firstGraph; openGraph(firstGraph).then(() => firstCite && showTab("code")); }
      }
      else if (ev.type === "error") { finished = true; m.trace.classList.add("finished"); m.ans.classList.remove("cursor"); m.ans.innerHTML = `<div class="err-msg">${esc(ev.message)}</div>`; }
    });
    if (!finished) { m.trace.classList.add("finished"); m.ans.classList.remove("cursor"); if (!m.ans.textContent.trim()) m.ans.innerHTML = `<div class="err-msg">The connection ended before an answer arrived.</div>`; }
  } catch (err) {
    m.trace.classList.add("finished"); m.ans.innerHTML = `<div class="err-msg">${esc(err.message)}</div>`;
    if (err.status === 401) { state.pending = question; m.wrap.remove(); openKey(err.message); }
  }
  state.running = false; $("#sendBtn").disabled = false; $("#question").focus(); refreshSessions().catch(() => {});
}

const q = $("#question");
const autosize = () => { q.style.height = "auto"; q.style.height = Math.min(q.scrollHeight, 160) + "px"; };
q.addEventListener("input", autosize);
q.addEventListener("keydown", (e) => { if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); $("#composeForm").requestSubmit(); } });
$("#composeForm").addEventListener("submit", (e) => { e.preventDefault(); const v = q.value; q.value = ""; autosize(); ask(v); });

/* ---------- API key dialog ---------- */
function paintKey() { const k = getKey(); $("#keyBtn").classList.toggle("set", !!k); $("#keyBtnText").textContent = k ? "Key set" : (state.serverKey ? "Using demo key" : "Add API key"); }
function openKey(msg) { $("#keyModal").hidden = false; $("#keyInput").value = ""; $("#keyError").hidden = !msg; if (msg) $("#keyError").textContent = msg; setTimeout(() => $("#keyInput").focus(), 30); }
$("#keyBtn").onclick = () => openKey();
$("#keyCancel").onclick = () => ($("#keyModal").hidden = true);
$("#keyClear").onclick = () => { store.set("ci_key", ""); paintKey(); $("#keyModal").hidden = true; };
$("#keyModal").addEventListener("click", (e) => { if (e.target.id === "keyModal") $("#keyModal").hidden = true; });
document.addEventListener("keydown", (e) => { if (e.key === "Escape") $("#keyModal").hidden = true; });
$("#keyForm").addEventListener("submit", (e) => {
  e.preventDefault(); const v = $("#keyInput").value.trim();
  if (!/^sk-ant-[\w-]{20,}$/.test(v)) { $("#keyError").textContent = "That doesn't look like an Anthropic key (it starts with sk-ant-)."; $("#keyError").hidden = false; return; }
  store.set("ci_key", v); paintKey(); $("#keyModal").hidden = true; if (state.pending) { const q = state.pending; state.pending = null; ask(q); }
});

/* ---------- boot ---------- */
(async function boot() {
  const cfg = await getJSON("/api/config").catch(() => ({}));
  state.serverKey = !!cfg.server_key; state.demo = cfg.demo || null; paintKey();
  $("#modelPill").textContent = cfg.model || "";
  await refreshSessions().catch(() => {});
  if (state.sessions.length) { await selectSession(state.sessions[0].id); renderSuggestions(); return; }
  renderSuggestions();
  if (state.demo) {
    $("#loadingNote").hidden = false; $("#loadingNote").textContent = `Indexing the demo repository (${state.demo.repo})…`;
    let d = state.demo;
    for (let i = 0; i < 150 && !d.ready && !d.error; i++) { await new Promise((r) => setTimeout(r, 1500)); d = (await getJSON("/api/config").catch(() => ({}))).demo || d; }
    $("#loadingNote").hidden = true;
    if (d.ready) { try { await openRepo(d.url); renderSuggestions(); } catch (e) { $("#indexError").textContent = e.message; $("#indexError").hidden = false; } }
    else if (d.error) { $("#indexError").textContent = "Demo repo failed to load: " + d.error; $("#indexError").hidden = false; }
  }
})();
})();
