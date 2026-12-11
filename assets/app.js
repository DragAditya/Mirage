// Mirage dashboard. Plain DOM, no framework. Data is always inserted as text, never as HTML.
"use strict";

const CSRF = document.querySelector('meta[name="csrf"]').content;
let S = null;                    // last /api/state
let current = "overview";        // page
let timer = null;
const W = {};                    // wizard state for the campaign page
let logQuery = "";
let logRows = null;

// ---------- helpers ----------
function h(tag, props, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(props || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "class") el.className = v;
    else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k === "text") el.textContent = v;
    else if (k === "value") el.value = v;
    else if (k === "checked") el.checked = !!v;
    else el.setAttribute(k, v === true ? "" : v);
  }
  for (const kid of kids.flat()) {
    if (kid === null || kid === undefined || kid === false) continue;
    el.append(kid instanceof Node ? kid : document.createTextNode(String(kid)));
  }
  return el;
}
const $ = (sel, root = document) => root.querySelector(sel);

async function api(path, opts = {}) {
  const init = { method: opts.method || (opts.body || opts.form ? "POST" : "GET"),
                 headers: { "X-CSRF-Token": CSRF }, credentials: "same-origin" };
  if (opts.form) init.body = opts.form;
  else if (opts.body) { init.headers["Content-Type"] = "application/json"; init.body = JSON.stringify(opts.body); }
  let res;
  try { res = await fetch(path, init); } catch { throw new Error("Can't reach Mirage. Check your connection."); }
  if (res.status === 401) { location.reload(); throw new Error("Signed out."); }
  let data = {};
  try { data = await res.json(); } catch { /* not JSON */ }
  if (!res.ok || data.ok === false) throw new Error(data.error || `Something went wrong (${res.status}).`);
  return data;
}

function toast(msg, err = false) {
  let box = $(".toasts");
  if (!box) { box = h("div", { class: "toasts", role: "status", "aria-live": "polite" }); document.body.append(box); }
  const t = h("div", { class: "toast" + (err ? " err" : ""), text: msg });
  box.append(t);
  setTimeout(() => t.remove(), err ? 7000 : 3500);
}

// Run an action, show its result, refresh state
async function act(fn, { refresh = true, button } = {}) {
  if (button) button.disabled = true;
  try {
    const r = await fn();
    if (r && r.message) toast(r.message);
    if (refresh) await load();
    return r;
  } catch (e) { toast(e.message, true); return null; }
  finally { if (button) button.disabled = false; }
}

function confirmBox(title, message, okText = "Continue", danger = false) {
  return new Promise((resolve) => {
    const d = h("dialog", {},
      h("h3", { text: title }), h("p", { class: "muted", text: message }),
      h("div", { class: "row" },
        h("button", { class: "btn", onclick: () => { d.close(); resolve(false); } }, "Cancel"),
        h("button", { class: "btn " + (danger ? "danger" : "primary"), onclick: () => { d.close(); resolve(true); } }, okText)));
    d.addEventListener("close", () => d.remove());
    document.body.append(d);
    d.showModal();
  });
}

const plural = (n, word) => `${n} ${word}${n === 1 ? "" : "s"}`;
const fmtTime = (iso) => iso ? iso.replace("T", " ").slice(0, 16) : "";
const pill = (text, kind = "") => h("span", { class: "pill " + kind, text });
const tag = (text, kind = "") => h("span", { class: "tag " + kind, text });
function card(title, sub, ...body) {
  return h("section", { class: "card" },
    (title || sub) ? h("div", { class: "card-head" }, h("div", {}, title ? h("h2", { text: title }) : null,
      sub ? h("p", { class: "muted", text: sub }) : null)) : null, ...body);
}
function field(label, input, hint) {
  const id = input.id || ("f" + Math.random().toString(36).slice(2, 8));
  input.id = id;
  return h("div", {}, h("label", { for: id, text: label }), input, hint ? h("p", { class: "hint", text: hint }) : null);
}
function sw(label, checked, sub, onchange) {
  const i = h("input", { type: "checkbox", checked, onchange: (e) => onchange(e.target.checked) });
  return h("label", { class: "switch" }, i, h("span", {}, label, sub ? h("small", { text: sub }) : null));
}
function seg(options, value, onpick) {
  return h("div", { class: "seg", role: "group" }, options.map(([v, label]) =>
    h("button", { type: "button", class: v === value ? "on" : "", onclick: () => onpick(v) }, label)));
}

// ---------- layout ----------
const PAGES = [
  ["overview", "Overview"], ["campaign", "Campaign"], ["template", "Template"], ["accounts", "Email accounts"],
  ["settings", "Settings"], ["telegram", "Telegram"], ["log", "Sent log"], ["environment", "Environment"],
  ["security", "Security & backup"],
];

function layout() {
  const nav = h("nav", { class: "nav", "aria-label": "Sections" }, PAGES.map(([id, label]) =>
    h("a", { href: "#" + id, class: id === current ? "on" : "", "aria-current": id === current ? "page" : null },
      label, id === "campaign" && S && S.campaign.running ? h("span", { class: "dot", title: "Sending" }) : null)));
  const side = h("aside", { class: "side" },
    h("div", { class: "logo" }, h("img", { src: "/logo.svg", alt: "", width: 34, height: 34 }),
      h("div", {}, h("b", { text: "Mirage" }), h("span", { text: S ? "v" + S.version : "" }))),
    nav,
    h("div", { class: "foot" },
      S ? h("div", {}, S.host.name + " · up " + S.host.uptime) : null,
      h("form", { method: "post", action: "/logout" }, h("button", { class: "btn small", type: "submit" }, "Sign out"))));
  const main = h("main", { class: "main" }, h("div", { class: "page", id: "page" }));
  const app = $("#app");
  app.className = "shell";
  app.replaceChildren(side, main);
}

function header(title, sub, ...right) {
  return h("div", { class: "head" }, h("div", {}, h("h1", { text: title }), sub ? h("p", { text: sub }) : null),
    right.length ? h("div", { class: "row" }, ...right) : null);
}

async function load() {
  const r = await api("/api/state");
  S = r.state;
  render();
}

function render() {
  if (!S) return;
  const keepScroll = window.scrollY;
  layout();
  const page = $("#page");
  const fn = { overview: pOverview, campaign: pCampaign, template: pTemplate, accounts: pAccounts, settings: pSettings,
               telegram: pTelegram, log: pLog, environment: pEnvironment, security: pSecurity }[current] || pOverview;
  page.replaceChildren(...[].concat(fn()));
  window.scrollTo(0, keepScroll);
}

// Live refresh only where nothing is being typed
function schedule() {
  clearInterval(timer);
  timer = setInterval(async () => {
    const live = current === "overview" || (current === "campaign" && S && S.campaign.running);
    if (!live || document.hidden) return;
    try { const r = await api("/api/state"); S = r.state; render(); } catch { /* next tick */ }
  }, 3000);
}

function go() {
  current = (location.hash || "#overview").slice(1);
  if (!PAGES.some(([id]) => id === current)) current = "overview";
  if (current === "log") logRows = null;
  render();
  window.scrollTo(0, 0);
}
window.addEventListener("hashchange", go);

// ---------- pages ----------
function campaignCard(compact) {
  const c = S.campaign;
  const pct = c.total ? Math.round(100 * c.done / c.total) : 0;
  const bar = h("div", { class: "bar", role: "progressbar", "aria-valuenow": pct, "aria-valuemin": 0, "aria-valuemax": 100 },
    h("i", {}));
  bar.firstChild.style.width = pct + "%";
  const controls = c.running ? h("div", { class: "row" },
    c.state === "paused"
      ? h("button", { class: "btn primary", onclick: (e) => act(() => api("/api/campaign/control", { body: { action: "resume" } }), { button: e.target }) }, "Resume")
      : h("button", { class: "btn", onclick: (e) => act(() => api("/api/campaign/control", { body: { action: "pause" } }), { button: e.target }) }, "Pause"),
    h("button", { class: "btn danger", onclick: async (e) => {
      if (await confirmBox("Stop sending?", "Emails already sent stay sent. Everyone else can be emailed in a new campaign.", "Stop", true))
        act(() => api("/api/campaign/control", { body: { action: "stop" } }), { button: e.target });
    } }, "Stop"))
    : h("a", { class: "btn primary", href: "#campaign" }, "New campaign");
  const kind = c.state === "running" ? "ok" : c.state === "paused" ? "warn" : c.state === "error" ? "bad" : "";
  return card(null, null,
    h("div", { class: "card-head" },
      h("div", {}, h("h2", { text: "Campaign" }),
        h("p", { class: "muted", text: c.total ? `${c.done} of ${c.total} · ${c.account || ""}` : "Nothing has been sent in this session." })),
      h("div", { class: "row" }, c.total ? pill(c.label, kind) : null, controls)),
    c.total ? bar : null,
    c.total ? h("div", { class: "row muted" }, `${c.ok} sent`, "·", `${c.fail} failed`, c.source ? "· started from " + c.source : "") : null,
    c.note ? h("p", { class: "hint", text: c.note }) : null,
    !compact && c.recent.length ? h("div", { class: "list mt" }, c.recent.slice().reverse().map((r) =>
      h("div", { class: "item" }, pill(r.ok ? "Sent" : "Failed", r.ok ? "ok" : "bad"),
        h("div", { class: "grow" }, h("div", { class: "t", text: r.email }), r.detail ? h("div", { class: "s", text: r.detail }) : null)))) : null);
}

function pOverview() {
  const st = S.stats, acc = S.active_account, b = S.bot;
  const online = b.mode === "webhook" || b.mode === "polling";
  const alerts = [];
  if (!acc) alerts.push(h("div", { class: "alert warn" }, h("b", { text: "No email account yet. " }),
    "Add one to start sending. ", h("a", { href: "#accounts", text: "Add an account" })));
  if (b.error) alerts.push(h("div", { class: "alert err", text: b.error }));
  if (S.pair_code) alerts.push(h("div", { class: "alert info" }, h("b", { text: "Pair your Telegram. " }),
    `Send the bot: /start ${S.pair_code}  `, b.link ? h("a", { href: b.link, target: "_blank", rel: "noopener", text: "Open the bot" }) : null));
  if (S.render.on_render && !S.backup.enabled && !S.render.key_set)
    alerts.push(h("div", { class: "alert warn" }, "This host forgets files on restart, and neither the Telegram backup nor Render sync is on. ",
      h("a", { href: "#environment", text: "Fix it on the Environment page" })));
  return [
    header("Overview", acc ? "Sending from " + acc.label : "Mirage is running",
      b.username ? pill(online ? "@" + b.username + " online" : "Bot " + b.mode, online ? "ok" : "warn") : pill("No bot connected", "warn")),
    ...alerts,
    h("div", { class: "grid g4" },
      h("div", { class: "stat" }, h("div", { class: "n", text: st.today }),
        h("div", { class: "l", text: st.daily ? `sent today · ${st.daily_left} left of ${st.daily}` : "sent today" })),
      h("div", { class: "stat" }, h("div", { class: "n", text: st.week }), h("div", { class: "l", text: "last 7 days" })),
      h("div", { class: "stat" }, h("div", { class: "n", text: st.sent }), h("div", { class: "l", text: "sent in total" })),
      h("div", { class: "stat" }, h("div", { class: "n", text: st.failed }), h("div", { class: "l", text: "failed in total" }))),
    h("div", { class: "mt" }, campaignCard(false)),
    h("div", { class: "grid g2 mt" },
      card("This copy of Mirage", null, h("dl", { class: "kv" },
        h("dt", { text: "Runs on" }), h("dd", { text: `${S.host.name} (${b.mode})` }),
        h("dt", { text: "Address" }), h("dd", { text: S.host.public_url || "none (local only)" }),
        h("dt", { text: "Up for" }), h("dd", { text: S.host.uptime }),
        h("dt", { text: "Version" }), h("dd", {}, "v" + S.version + " · ", h("a", { href: S.repo, target: "_blank", rel: "noopener", text: "GitHub" })))),
      card("Safety nets", null, h("dl", { class: "kv" },
        h("dt", { text: "Backup" }), h("dd", { text: S.backup.enabled ? "Telegram, last saved " + (S.backup.last || "not yet") : "off" }),
        h("dt", { text: "Render sync" }), h("dd", { text: S.render.key_set ? (S.render.auto ? "automatic" : "manual") + (S.render.last ? ", last " + S.render.last : "") : "off" }),
        h("dt", { text: "Daily limit" }), h("dd", { text: st.daily ? st.daily + " a day" : "none" }),
        h("dt", { text: "Gap" }), h("dd", { text: S.settings.delay + " seconds between emails" })))),
  ];
}

// ---------- campaign wizard ----------
function pCampaign() {
  if (S.campaign.running) return [header("Campaign", "Sending now. You can leave this page; it keeps going."), campaignCard(false)];
  const step = W.step || 1;
  const steps = h("div", { class: "steps" }, ["Contacts", "Review", "Email", "Preview & send"].map((t, i) =>
    h("span", { class: i + 1 === step ? "on" : i + 1 < step ? "done" : "" }, `${i + 1}. ${t}`)));
  const head = header("New campaign", S.active_account ? "From " + S.active_account.label : "Add an email account first.");
  if (!S.active_account) return [head, h("div", { class: "alert warn" }, "No email account. ", h("a", { href: "#accounts", text: "Add one" }))];
  return [head, steps, [null, cStep1, cStep2, cStep3, cStep4][step]()];
}

function cStep1() {
  const file = h("input", { type: "file", class: "sr", accept: ".xlsx,.xlsm,.csv,.tsv,.docx,.pdf,.txt,.md,.html,.htm" });
  const drop = h("div", { class: "drop", tabindex: 0, role: "button" },
    h("b", { text: "Drop a file here, or click to choose" }),
    h("span", { class: "muted", text: "Excel, CSV, Word, PDF, text or HTML · up to 20 MB" }));
  const upload = async (f) => {
    const fd = new FormData(); fd.append("file", f);
    const r = await act(() => api("/api/campaign/contacts", { form: fd }), { refresh: false });
    if (r) { W.contacts = r.contacts; W.step = 2; render(); }
  };
  drop.onclick = () => file.click();
  drop.onkeydown = (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); file.click(); } };
  drop.ondragover = (e) => { e.preventDefault(); drop.classList.add("over"); };
  drop.ondragleave = () => drop.classList.remove("over");
  drop.ondrop = (e) => { e.preventDefault(); drop.classList.remove("over"); if (e.dataTransfer.files[0]) upload(e.dataTransfer.files[0]); };
  file.onchange = () => file.files[0] && upload(file.files[0]);
  const ta = h("textarea", { placeholder: "Ambak, info@ambak.com, https://ambak.com\nRipik.ai, hello@ripik.ai" });
  return h("div", { class: "grid g2" },
    card("Upload a file", "Mirage finds every email address in it.", drop, file),
    card("Or paste contacts", "One per line: name, email, website. Or any text with emails in it.",
      ta, h("div", { class: "row mt" }, h("button", { class: "btn primary", onclick: async (e) => {
        const r = await act(() => api("/api/campaign/contacts", { body: { text: ta.value } }), { refresh: false, button: e.target });
        if (r) { W.contacts = r.contacts; W.step = 2; render(); }
      } }, "Find emails"))));
}

function cStep2() {
  const c = W.contacts;
  const rows = c.rows.map((r) => {
    const box = h("input", { type: "checkbox", checked: !r.already && !r.excluded, disabled: r.already,
      "aria-label": "Include " + r.email, onchange: (e) => { r.excluded = !e.target.checked; } });
    return h("tr", { class: r.already ? "dim" : "" }, h("td", {}, box), h("td", { text: r.email }), h("td", { text: r.company }),
      h("td", {}, r.already ? tag("Already emailed") : null), h("td", { class: "muted", text: r.source }));
  });
  return card(`${c.found} found · ${c.ready} ready`, c.already ? `${c.already} already emailed, so they're skipped.` : "Untick anyone you want to leave out.",
    h("div", { class: "table-wrap" }, h("table", {},
      h("thead", {}, h("tr", {}, h("th", {}, ""), h("th", { text: "Email" }), h("th", { text: "Company" }), h("th", {}, ""), h("th", { text: "Found in" }))),
      h("tbody", {}, rows))),
    h("div", { class: "row mt" },
      h("button", { class: "btn", onclick: () => { W.step = 1; render(); } }, "Back"),
      h("span", { class: "spacer" }),
      h("button", { class: "btn primary", onclick: async (e) => {
        const excluded = c.rows.filter((r) => r.excluded && !r.already).map((r) => r.email);
        const r = await act(() => api("/api/campaign/exclude", { body: { excluded } }), { refresh: false, button: e.target });
        if (r) { W.contacts = r.contacts; if (!r.contacts.ready) return toast("Nobody left to email.", true); W.step = 3; render(); }
      } }, "Continue")));
}

function cStep3() {
  W.use = W.use || (S.template.subject ? "saved" : "custom");
  const subj = h("input", { type: "text", value: W.subject ?? S.template.subject });
  const body = h("textarea", { class: "tall", value: W.body ?? S.template.body });
  const save = h("input", { type: "checkbox", checked: true });
  const saved = card("Saved template", null,
    S.template.subject ? h("div", { class: "mail" }, h("div", { class: "mh" }, h("div", {}, h("b", { text: "Subject: " }), S.template.subject)),
      h("pre", { text: S.template.body })) : h("p", { class: "muted", text: "No saved template yet." }));
  const custom = card("Write it here", "{Company}, {Website}, {email} and any column from your file are filled in.",
    field("Subject", subj), field("Body", body),
    h("label", { class: "switch" }, save, h("span", {}, "Save as my template")));
  return h("div", {},
    h("div", { class: "row" }, seg([["saved", "Use saved template"], ["custom", "Write a new one"]], W.use,
      (v) => { W.subject = subj.value; W.body = body.value; W.use = v; render(); })),
    h("div", { class: "mt" }, W.use === "saved" ? saved : custom),
    h("div", { class: "row mt" },
      h("button", { class: "btn", onclick: () => { W.step = 2; render(); } }, "Back"),
      h("span", { class: "spacer" }),
      h("button", { class: "btn primary", onclick: async (e) => {
        W.subject = subj.value; W.body = body.value;
        const payload = W.use === "saved" ? { use: "saved" } : { use: "custom", subject: subj.value, body: body.value, save: save.checked };
        const r = await act(() => api("/api/campaign/prepare", { body: payload }), { refresh: W.use === "custom" && save.checked, button: e.target });
        if (r) { W.prepared = r; W.i = 0; W.step = 4; render(); }
      } }, "Prepare emails")));
}

function cStep4() {
  const p = W.prepared, i = W.i || 0, m = p.previews[i];
  const to = h("input", { type: "email", placeholder: S.settings.test_to || (S.active_account && S.active_account.from_email) || "you@example.com" });
  const mins = Math.max(1, Math.round(p.size * p.delay / 60));
  return h("div", { class: "grid g2" },
    card(`Preview ${i + 1} of ${p.previews.length}`, p.count > p.previews.length ? `Showing the first ${p.previews.length} of ${p.count}.` : null,
      h("div", { class: "mail" }, h("div", { class: "mh" }, h("div", {}, h("b", { text: "To: " }), m.to), h("div", {}, h("b", { text: "Subject: " }), m.subject)),
        h("pre", { text: m.body })),
      h("div", { class: "row mt" },
        h("button", { class: "btn small", disabled: i === 0, onclick: () => { W.i = i - 1; render(); } }, "Previous"),
        h("button", { class: "btn small", disabled: i >= p.previews.length - 1, onclick: () => { W.i = i + 1; render(); } }, "Next"))),
    h("div", { class: "stack" },
      card("Ready", null, h("dl", { class: "kv" },
        h("dt", { text: "Emails" }), h("dd", { text: `${p.size} will be sent now` + (p.count > p.size ? ` (${p.count - p.size} wait for later)` : "") }),
        h("dt", { text: "From" }), h("dd", { text: S.active_account.label }),
        h("dt", { text: "Pace" }), h("dd", { text: `about ${p.delay}s apart, ~${mins} min` }),
        p.daily_left !== null ? h("dt", { text: "Daily limit" }) : null, p.daily_left !== null ? h("dd", { text: `${p.daily_left} left today` }) : null),
        p.skipped.length ? h("div", { class: "alert warn mt" }, `${p.skipped.length} skipped because a {placeholder} had no value: `,
          p.skipped.slice(0, 5).map((s) => s.email).join(", ")) : null),
      card("Test first", "Sends the first email above to you, marked [TEST].",
        field("Send the test to", to),
        h("div", { class: "row mt" }, h("button", { class: "btn", onclick: (e) =>
          act(() => api("/api/campaign/test", { body: { to: to.value } }), { refresh: false, button: e.target }) }, "Send test"))),
      card(null, null, h("div", { class: "row" },
        h("button", { class: "btn", onclick: () => { W.step = 3; render(); } }, "Back"),
        h("span", { class: "spacer" }),
        h("button", { class: "btn primary", disabled: p.size === 0, onclick: async (e) => {
          if (!await confirmBox(`Send ${plural(p.size, "email")}?`, "They go out one at a time. You can pause or stop at any point.", `Send ${p.size}`)) return;
          const r = await act(() => api("/api/campaign/start", { body: {} }), { button: e.target });
          if (r) { for (const k of Object.keys(W)) delete W[k]; location.hash = "#overview"; }
        } }, `Send ${plural(p.size, "email")}`)))));
}

// ---------- template ----------
function pTemplate() {
  const subj = h("input", { type: "text", value: S.template.subject, placeholder: "Quick question for {Company}" });
  const body = h("textarea", { class: "tall", value: S.template.body, placeholder: "Hi {Company} team,\n\n..." });
  const out = h("div", { class: "mail" }, h("div", { class: "mh" }), h("pre"));
  const miss = h("p", { class: "hint" });
  let t;
  const refresh = () => { clearTimeout(t); t = setTimeout(async () => {
    try {
      const r = await api("/api/template/preview", { body: { subject: subj.value, body: body.value } });
      out.firstChild.replaceChildren(h("div", {}, h("b", { text: "To: " }), "info@ambak.com"),
        h("div", {}, h("b", { text: "Subject: " }), r.preview.subject));
      out.lastChild.textContent = r.preview.body;
      miss.textContent = r.preview.missing.length ? "No sample value for: " + r.preview.missing.map((m) => `{${m}}`).join(", ") +
        ". Real contacts need these columns." : "";
    } catch { /* ignore while typing */ }
  }, 300); };
  subj.oninput = refresh; body.oninput = refresh;
  const insert = (ph) => {
    const el = document.activeElement === subj ? subj : body;
    const s = el.selectionStart ?? el.value.length, e2 = el.selectionEnd ?? el.value.length;
    el.value = el.value.slice(0, s) + ph + el.value.slice(e2);
    el.focus(); el.selectionStart = el.selectionEnd = s + ph.length; refresh();
  };
  refresh();
  return [
    header("Template", "The email every contact gets, with their details filled in."),
    h("div", { class: "grid g2" },
      card("Write", null, field("Subject", subj), field("Body", body),
        h("label", { text: "Insert a placeholder" }),
        h("div", { class: "chips" }, ["{Company}", "{Website}", "{email}", "{domain}"].map((ph) =>
          h("button", { class: "chip", type: "button", onclick: () => insert(ph) }, ph))),
        h("p", { class: "hint", text: "Any column name from your contact file works too, like {Outreach status}." }),
        h("div", { class: "row mt2" }, h("button", { class: "btn primary", onclick: (e) =>
          act(() => api("/api/template", { body: { subject: subj.value, body: body.value } }), { button: e.target }) }, "Save template"))),
      card("Preview", "With a sample contact, plus your signature and opt-out line from Settings.", out, miss)),
  ];
}

// ---------- accounts ----------
function pAccounts() {
  W.addMode = W.addMode || "google";
  const list = S.accounts.length ? h("div", { class: "list" }, S.accounts.map((a) => h("div", { class: "item" },
    h("div", { class: "grow" }, h("div", { class: "t", text: a.from_email || a.label }),
      h("div", { class: "s", text: `${a.provider} · ${a.kind === "gmail" ? "Google sign-in" : a.kind === "api" ? "API key" : "SMTP"}` +
        (a.from_name ? " · shown as " + a.from_name : "") })),
    a.active ? tag("Sending from this", "accent") : null, a.env ? tag("From environment") : null, !a.signed_in ? tag("Needs sign-in") : null,
    !a.active && a.signed_in ? h("button", { class: "btn small", onclick: (e) => act(() => api("/api/accounts/use", { body: { id: a.id } }), { button: e.target }) }, "Use") : null,
    h("button", { class: "btn small", onclick: (e) => act(() => api("/api/accounts/test", { body: { id: a.id } }), { refresh: false, button: e.target }) }, "Test"),
    !a.env ? h("button", { class: "btn small danger", onclick: async (e) => {
      if (await confirmBox("Remove this account?", `${a.label} will be signed out and its saved login deleted.`, "Remove", true))
        act(() => api("/api/accounts/remove", { body: { id: a.id } }), { button: e.target });
    } }, "Remove") : null))) : h("p", { class: "empty", text: "No accounts yet." });

  let form;
  if (W.addMode === "google") form = googleForm();
  else if (W.addMode === "smtp") form = smtpForm();
  else form = apiForm();
  return [
    header("Email accounts", "Who the emails come from. Sign in once; Telegram and the terminal app use it too."),
    card("Saved accounts", null, list),
    card("Add an account", null,
      seg([["google", "Sign in with Google"], ["smtp", "App password"], ["api", "Brevo / SendGrid"]], W.addMode, (v) => { W.addMode = v; render(); }),
      h("div", { class: "mt" }, form)),
  ];
}

function googleForm() {
  if (!S.google_client) {
    const ta = h("textarea", { placeholder: '{"installed":{"client_id":"...apps.googleusercontent.com","client_secret":"..."}}' });
    const file = h("input", { type: "file", accept: ".json", onchange: async () => { ta.value = await file.files[0].text(); } });
    return h("div", {},
      h("p", { text: "Works everywhere, free, no password. Google needs a one-time app from you (about 10 minutes):" }),
      h("ol", {},
        h("li", {}, "Create a project at ", h("a", { href: "https://console.cloud.google.com/projectcreate", target: "_blank", rel: "noopener", text: "console.cloud.google.com" }), "."),
        h("li", {}, "Enable the ", h("a", { href: "https://console.cloud.google.com/apis/library/gmail.googleapis.com", target: "_blank", rel: "noopener", text: "Gmail API" }), "."),
        h("li", {}, h("a", { href: "https://console.cloud.google.com/auth/overview", target: "_blank", rel: "noopener", text: "Google Auth Platform" }), " → Get started: name Mirage, audience External."),
        h("li", { text: "Audience → Test users → add your Gmail." }),
        h("li", { text: "Clients → Create client → Desktop app → Download JSON." })),
      field("The downloaded JSON file", file), field("Or paste its contents", ta),
      h("div", { class: "row mt" }, h("button", { class: "btn primary", onclick: (e) =>
        act(() => api("/api/google/client", { body: { text: ta.value } }), { button: e.target }) }, "Save Google app")));
  }
  const pasted = h("input", { type: "url", placeholder: "http://localhost:1/?state=...&code=..." });
  return h("div", {},
    h("ol", {},
      h("li", { text: "Click Sign in with Google. A new tab opens. Choose your Gmail and click Allow (and Continue if Google says the app isn't verified: it's yours)." }),
      h("li", { text: "That tab then shows “This site can't be reached”. That's expected. Copy the whole address from its address bar." }),
      h("li", { text: "Paste it below and click Finish." })),
    h("div", { class: "row" }, h("button", { class: "btn primary", onclick: async (e) => {
      const r = await act(() => api("/api/google/link", { body: {} }), { refresh: false, button: e.target });
      if (r) window.open(r.url, "_blank", "noopener");
    } }, "Sign in with Google")),
    field("Address from the browser", pasted),
    h("div", { class: "row mt" }, h("button", { class: "btn", onclick: async (e) => {
      const r = await act(() => api("/api/google/finish", { body: { pasted: pasted.value } }), { button: e.target });
      if (r) pasted.value = "";
    } }, "Finish")));
}

function smtpForm() {
  const preset = h("select", {}, [["gmail", "Gmail"], ["outlook", "Outlook / Hotmail"], ["yahoo", "Yahoo"], ["zoho", "Zoho (India)"], ["custom", "Other SMTP server"]]
    .map(([v, l]) => h("option", { value: v, text: l })));
  preset.value = W.preset || "gmail";
  const host = h("input", { type: "text", placeholder: "smtp.example.com" });
  const port = h("input", { type: "number", value: 587, min: 1, max: 65535 });
  const email = h("input", { type: "email", placeholder: "you@gmail.com" });
  const secret = h("input", { type: "password", autocomplete: "new-password", placeholder: "16-character app password" });
  const name = h("input", { type: "text", placeholder: "Aditya Wagh" });
  preset.onchange = () => { W.preset = preset.value; render(); };
  return h("div", {},
    S.render.on_render ? h("div", { class: "alert warn" }, "Render's free plan blocks email ports, so app passwords won't connect there. Use Sign in with Google.") : null,
    field("Service", preset),
    preset.value === "custom" ? h("div", { class: "grid g2" }, field("SMTP server", host), field("Port", port, "587 (STARTTLS) or 465 (SSL)")) : null,
    h("div", { class: "grid g2" }, field("Email address", email), field("App password", secret,
      preset.value === "gmail" ? "Make one at myaccount.google.com/apppasswords (2-Step Verification must be on)." : null)),
    field("Name shown to people", name),
    h("div", { class: "row mt" }, h("button", { class: "btn primary", onclick: async (e) => {
      const r = await act(() => api("/api/accounts/add", { body: { mode: "smtp", preset: preset.value, host: host.value, port: port.value,
        email: email.value, secret: secret.value, from_name: name.value } }), { button: e.target });
      if (r) secret.value = "";
    } }, "Check and save")));
}

function apiForm() {
  const svc = h("select", {}, h("option", { value: "brevo", text: "Brevo" }), h("option", { value: "sendgrid", text: "SendGrid" }));
  const email = h("input", { type: "email", placeholder: "an address you verified with them" });
  const key = h("input", { type: "password", autocomplete: "new-password" });
  const name = h("input", { type: "text", placeholder: "Aditya Wagh" });
  return h("div", {},
    h("p", { class: "muted", text: "Sends over HTTPS, so it works where email ports are blocked." }),
    h("div", { class: "grid g2" }, field("Service", svc), field("Send from", email)),
    h("div", { class: "grid g2" }, field("API key", key), field("Name shown to people", name)),
    h("div", { class: "row mt" }, h("button", { class: "btn primary", onclick: async (e) => {
      const r = await act(() => api("/api/accounts/add", { body: { mode: "api", api: svc.value, email: email.value, secret: key.value, from_name: name.value } }), { button: e.target });
      if (r) key.value = "";
    } }, "Check and save")));
}

// ---------- settings ----------
function pSettings() {
  const s = S.settings, acc = S.active_account;
  const v = { ...s, from_name: acc ? acc.from_name : "", reply_to: acc ? acc.reply_to : "" };
  const num = (k, min, max) => { const i = h("input", { type: "number", value: v[k], min, max }); i.oninput = () => { v[k] = i.value; }; return i; };
  const txt = (k, type = "text", ph = "") => { const i = h("input", { type, value: v[k] || "", placeholder: ph }); i.oninput = () => { v[k] = i.value; }; return i; };
  const sig = h("textarea", { value: v.signature || "", placeholder: "Aditya Wagh\nMCA, IMRD Shirpur" }); sig.oninput = () => { v.signature = sig.value; };
  const delay = num("delay", 5, 600), max = num("max", 1, 1000), daily = num("daily", 0, 2000);
  const quick = (input, key, opts) => h("div", { class: "row mt" }, opts.map((o) =>
    h("button", { type: "button", class: "btn small", onclick: () => { input.value = o; v[key] = o; } }, key === "daily" && o === 0 ? "No limit" : String(o))));
  const editable = acc && !acc.env;
  return [
    header("Settings", "How Mirage sends. Saved for Telegram, the dashboard and the terminal app."),
    h("div", { class: "grid g2" },
      card("Pace and limits", "Slow and steady keeps you out of spam folders.",
        field("Seconds between emails", delay, "Randomised by ±30% so it looks natural."), quick(delay, "delay", [15, 30, 45, 60, 90]),
        field("Most emails per campaign", max), quick(max, "max", [10, 25, 50, 100]),
        field("Daily limit (0 = none)", daily, "Sending stops when it's reached and carries on tomorrow."), quick(daily, "daily", [0, 20, 50, 100])),
      card("How emails look", acc ? "For " + acc.label : null,
        field("Name shown", txt("from_name", "text", "Aditya Wagh"), editable ? null : "Set by environment variables or no account yet."),
        field("Reply-to", txt("reply_to", "email", "same as the sending address")),
        field("Signature", sig, "Added to the end of every email."),
        sw("Opt-out line", v.opt_out, "Adds: reply “no” and I won't write again.", (c) => { v.opt_out = c; }))),
    card("Testing and Telegram", null, h("div", { class: "grid g2" },
      field("Test emails go to", txt("test_to", "email", acc ? acc.from_email : "you@example.com")),
      h("div", {}, sw("Send me the log in Telegram after each campaign", v.log_after, null, (c) => { v.log_after = c; })))),
    h("div", { class: "row mt" }, h("button", { class: "btn primary", onclick: (e) => {
      const body = { delay: v.delay, max: v.max, daily: v.daily, test_to: v.test_to || "", signature: v.signature || "",
                     opt_out: v.opt_out, log_after: v.log_after };
      if (editable) { body.from_name = v.from_name || ""; body.reply_to = v.reply_to || ""; }
      act(() => api("/api/settings", { body }), { button: e.target });
    } }, "Save settings")),
  ];
}

// ---------- telegram ----------
function pTelegram() {
  const b = S.bot;
  const online = b.mode === "webhook" || b.mode === "polling";
  const token = h("input", { type: "password", autocomplete: "off", placeholder: "123456789:AA...", disabled: b.token_from_env });
  const uid = h("input", { type: "number", placeholder: "Telegram user ID", min: 1 });
  return [
    header("Telegram", "The bot you control Mirage with.",
      b.link ? h("a", { class: "btn", href: b.link, target: "_blank", rel: "noopener" }, "Open @" + b.username) : null),
    h("div", { class: "grid g2" },
      card("Bot", null,
        h("dl", { class: "kv" },
          h("dt", { text: "Status" }), h("dd", {}, pill(online ? "Online (" + b.mode + ")" : b.mode, online ? "ok" : "warn")),
          h("dt", { text: "Username" }), h("dd", { text: b.username ? "@" + b.username : "-" }),
          h("dt", { text: "Token" }), h("dd", { class: "mono", text: b.token || "not set" })),
        b.error ? h("div", { class: "alert err mt", text: b.error }) : null,
        h("div", { class: "row mt" }, h("button", { class: "btn", onclick: (e) => act(() => api("/api/bot/restart", { body: {} }), { button: e.target }) }, "Restart bot"))),
      card("Change bot token", b.token_from_env ? "Set by TELEGRAM_BOT_TOKEN in your host. Change it there." : "From @BotFather. The bot restarts with the new token.",
        field("New token", token),
        h("div", { class: "row mt" }, h("button", { class: "btn primary", disabled: b.token_from_env, onclick: async (e) => {
          const r = await act(() => api("/api/bot/token", { body: { token: token.value } }), { button: e.target }); if (r) token.value = "";
        } }, "Save token")))),
    card("People who can use the bot", "Everyone else gets “this bot is private”. Anyone can send the bot /id to see their user ID.",
      S.owners.length ? h("div", { class: "list" }, S.owners.map((o) => h("div", { class: "item" },
        h("div", { class: "grow" }, h("div", { class: "t mono", text: String(o.id) }), h("div", { class: "s", text: o.source === "environment" ? "from ALLOWED_USER_IDS in your host" : "paired or added here" })),
        o.source !== "environment" ? h("button", { class: "btn small danger", onclick: async (e) => {
          if (await confirmBox("Remove this person?", `${o.id} won't be able to use the bot any more.`, "Remove", true))
            act(() => api("/api/owners/remove", { body: { id: o.id } }), { button: e.target });
        } }, "Remove") : tag("Environment")))) : h("p", { class: "muted", text: "Nobody yet." }),
      S.pair_code ? h("div", { class: "alert info mt" }, h("div", {}, "To pair, send the bot:"), h("div", { class: "code", text: "/start " + S.pair_code }),
        h("div", { class: "hint", text: "The first account to send this becomes an owner." })) : null,
      h("div", { class: "row mt2" }, h("div", { class: "grow" }, field("Add someone by user ID", uid)),
        h("button", { class: "btn primary", onclick: async (e) => {
          const r = await act(() => api("/api/owners/add", { body: { id: uid.value } }), { button: e.target }); if (r) uid.value = "";
        } }, "Add")),
      S.render.key_set && S.render.auto ? h("p", { class: "hint", text: "Changes here are saved to Render's ALLOWED_USER_IDS automatically." }) : null,
      h("div", { class: "row mt" }, h("button", { class: "btn small", onclick: (e) => act(() => api("/api/owners/newcode", { body: {} }), { button: e.target }) }, "Make a new pairing code"))),
  ];
}

// ---------- sent log ----------
function pLog() {
  const q = h("input", { type: "search", placeholder: "Search email, company or subject", value: logQuery });
  const tbody = h("tbody");
  const count = h("span", { class: "muted" });
  const fill = (rows, total) => {
    count.textContent = `${rows.length} shown · ${total} in the log`;
    tbody.replaceChildren(...(rows.length ? rows.map((r) => h("tr", {},
      h("td", { class: "mono", text: fmtTime(r.time) }), h("td", { text: r.email }), h("td", { text: r.company }),
      h("td", {}, pill(r.status === "sent" ? "Sent" : "Failed", r.status === "sent" ? "ok" : "bad")),
      h("td", { class: "muted", text: r.detail || r.subject }),
      h("td", {}, h("button", { class: "btn small", title: "Allow emailing this address again", onclick: async (e) => {
        if (await confirmBox("Forget this address?", `${r.email} will be removed from the log, so a future campaign can email them again.`, "Forget"))
          { await act(() => api("/api/log/forget", { body: { email: r.email } }), { refresh: false, button: e.target }); search(); }
      } }, "Forget")))) : [h("tr", {}, h("td", { colspan: 6, class: "empty", text: "Nothing here yet." }))]));
  };
  let t;
  const search = async () => {
    try { const r = await api("/api/log?q=" + encodeURIComponent(q.value)); logRows = r; fill(r.rows, r.total); } catch (e) { toast(e.message, true); }
  };
  q.oninput = () => { logQuery = q.value; clearTimeout(t); t = setTimeout(search, 250); };
  if (logRows) fill(logRows.rows, logRows.total); else search();
  const file = h("input", { type: "file", accept: ".csv", class: "sr", onchange: async () => {
    const fd = new FormData(); fd.append("file", file.files[0]);
    await act(() => api("/api/log/import", { form: fd })); logRows = null; search();
  } });
  return [
    header("Sent log", "Everyone Mirage has emailed. Nobody in here is emailed again.",
      h("a", { class: "btn", href: "/log.csv" }, "Download CSV"),
      h("button", { class: "btn", onclick: () => file.click() }, "Import CSV"), file),
    h("div", { class: "row" }, h("div", { class: "grow" }, q), count),
    h("div", { class: "table-wrap mt" }, h("table", {},
      h("thead", {}, h("tr", {}, ["Time", "Email", "Company", "Status", "Detail", ""].map((x) => h("th", { text: x })))), tbody)),
  ];
}

// ---------- environment ----------
function pEnvironment() {
  const rows = S.env.map((r) => {
    let control = null;
    if (r.editable && r.key === "TELEGRAM_BACKUP") {
      const cur = (r.value || "auto").split(" ")[0];
      control = seg([["auto", "Auto"], ["on", "On"], ["off", "Off"]], cur, (v) => act(() => api("/api/env", { body: { key: r.key, value: v } })));
    } else if (r.editable) {
      const i = h("input", { type: "text", value: r.source === "not set" ? "" : r.value, placeholder: r.key === "PUBLIC_URL" ? "https://your-app.example.com" : "srv-..." });
      control = h("div", { class: "row" }, h("div", { class: "grow" }, i),
        h("button", { class: "btn small", onclick: (e) => act(() => api("/api/env", { body: { key: r.key, value: i.value } }), { button: e.target }) }, "Save"));
    }
    const srcKind = r.source.startsWith("environment") ? "accent" : r.source === "not set" ? "" : "";
    return h("tr", {},
      h("td", {}, h("div", { class: "mono", text: r.key }), h("div", { class: "hint", text: r.label })),
      h("td", {}, control || h("span", { class: r.value ? "mono" : "muted", text: r.value || "—" }), r.note ? h("div", { class: "hint", text: r.note }) : null),
      h("td", {}, tag(r.source, srcKind)));
  });
  return [
    header("Environment", "Every setting Mirage reads, and where each value comes from. Values set by your host win."),
    renderCard(),
    h("div", { class: "table-wrap mt" }, h("table", {},
      h("thead", {}, h("tr", {}, h("th", { text: "Setting" }), h("th", { text: "Value" }), h("th", { text: "Source" }))),
      h("tbody", {}, rows))),
  ];
}

function renderCard() {
  const R = S.render;
  if (!R.service_id && !R.on_render) return card("Render sync", "Only for apps hosted on Render. Render sets RENDER_SERVICE_ID by itself; elsewhere you can add it in the table below.");
  const key = h("input", { type: "password", autocomplete: "off", placeholder: "rnd_..." });
  return card("Render sync", "Saves your setup into this Render service's environment variables, so it survives restarts.",
    h("dl", { class: "kv" },
      h("dt", { text: "Service" }), h("dd", { class: "mono", text: R.service_id || "unknown" }),
      h("dt", { text: "API key" }), h("dd", { text: R.key_set ? "saved (encrypted)" : "not added" }),
      R.last ? h("dt", { text: "Last sync" }) : null, R.last ? h("dd", { text: R.last + " · " + Object.entries(R.results).map(([k, v]) => `${k}: ${v}`).join(", ") }) : null,
      R.keys.length ? h("dt", { text: "Will save" }) : null, R.keys.length ? h("dd", { class: "mono", text: R.keys.join(", ") }) : null),
    R.key_set ? h("div", {},
      sw("Sync automatically", R.auto, "When someone pairs, an owner is removed, or you sign in to an email account.",
        (c) => act(() => api("/api/render/auto", { body: { on: c } }))),
      h("div", { class: "row mt" },
        h("button", { class: "btn primary", onclick: (e) => act(() => api("/api/render/sync", { body: {} }), { button: e.target }) }, "Sync now"),
        h("button", { class: "btn danger", onclick: async (e) => {
          if (await confirmBox("Remove the Render API key?", "Mirage stops writing to Render. Values already saved there stay.", "Remove", true))
            act(() => api("/api/render/forget", { body: {} }), { button: e.target });
        } }, "Remove key")),
      h("p", { class: "hint", text: "Render uses new values from the next deploy or restart. Mirage uses them straight away." }))
      : h("div", {},
        h("p", { class: "hint" }, "Create a key in ", h("a", { href: "https://dashboard.render.com/u/settings#api-keys", target: "_blank", rel: "noopener", text: "Render → Account settings → API keys" }),
          ". It can manage your Render account, so Mirage stores it encrypted and only uses it for this service."),
        h("div", { class: "row mt" }, h("div", { class: "grow" }, key),
          h("button", { class: "btn primary", onclick: async (e) => {
            const r = await act(() => api("/api/render/key", { body: { key: key.value } }), { button: e.target }); if (r) key.value = "";
          } }, "Check and save"))));
}

// ---------- security & backup ----------
function pSecurity() {
  const cur = h("input", { type: "password", autocomplete: "current-password" });
  const nw = h("input", { type: "password", autocomplete: "new-password", minlength: 10 });
  const file = h("input", { type: "file", accept: ".bin", class: "sr", onchange: async () => {
    if (!await confirmBox("Restore this backup?", "Settings, accounts, template and the sent log are replaced with the backup's copy.", "Restore", true)) return;
    const fd = new FormData(); fd.append("file", file.files[0]); act(() => api("/api/backup/restore", { form: fd }));
  } });
  const B = S.backup;
  return [
    header("Security & backup"),
    h("div", { class: "grid g2" },
      card("Dashboard password", "At least 10 characters. Other devices are signed out.",
        field("Current password", cur), field("New password", nw),
        h("div", { class: "row mt" }, h("button", { class: "btn primary", onclick: async (e) => {
          const r = await act(() => api("/api/password", { body: { current: cur.value, new: nw.value } }), { refresh: false, button: e.target });
          if (r) { cur.value = ""; nw.value = ""; }
        } }, "Change password"))),
      card("Sessions", "Signed in on a device you don't use any more?",
        h("div", { class: "row" }, h("button", { class: "btn", onclick: (e) => act(() => api("/api/sessions/end", { body: {} }), { refresh: false, button: e.target }) }, "Sign out everywhere else")),
        h("p", { class: "hint mt", text: "Sessions last 12 hours. Five wrong passwords lock sign-in for 15 minutes." }))),
    card("Backup", B.enabled ? "Encrypted copy pinned in your Telegram chat." : B.why_off,
      h("dl", { class: "kv" },
        h("dt", { text: "Telegram backup" }), h("dd", { text: B.enabled ? "on" : "off" }),
        h("dt", { text: "Last saved" }), h("dd", { text: B.last || "not yet" }),
        B.note ? h("dt", { text: "Note" }) : null, B.note ? h("dd", { text: B.note }) : null),
      h("div", { class: "row mt" },
        B.enabled ? h("button", { class: "btn primary", onclick: (e) => act(() => api("/api/backup/now", { body: {} }), { button: e.target }) }, "Back up to Telegram now") : null,
        h("a", { class: "btn", href: "/api/backup/download" }, "Download encrypted backup"),
        h("button", { class: "btn", onclick: () => file.click() }, "Restore from file"), file),
      h("p", { class: "hint mt", text: "Backups are encrypted with SECRET_KEY. They only open on a Mirage with the same key." })),
  ];
}

// ---------- start ----------
(async function start() {
  current = (location.hash || "#overview").slice(1);
  try { await load(); } catch (e) { $("#app").replaceChildren(h("p", { class: "card", text: e.message })); return; }
  go();
  schedule();
})();
