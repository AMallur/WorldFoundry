import {supabaseUrl, publishableKey} from "./config.js";

const get = id => document.getElementById(id);
const display = (id, show) => { get(id).hidden = !show; };
const usd = new Intl.NumberFormat("en-US", {style: "currency", currency: "USD"});
const title = value => String(value).replaceAll("_", " ");
const clone = value => JSON.stringify(value, null, 2);
const ident = /^[A-Za-z_][A-Za-z_0-9]{0,62}$/;
const caseId = /^[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}$/;
let catalog = {};
let currentTemplate = "incident";
let demoHistory = [];
let privateHistory = [];
let privateRun = null;
let pendingDecision = null;
let lastView = null;
let view = "demo";
let session = null;
let refresh = null;
let projects = [];
let datasets = [];
let experiences = [];
let intake = {kind: "manual"};
let importedText = "";
let busy = false;

function element(tag, content, className) {
  const node = document.createElement(tag);
  if (content !== undefined) node.textContent = content;
  if (className) node.className = className;
  return node;
}

function notice(message = "", error = false) {
  const box = get("notice");
  box.textContent = message;
  box.classList.toggle("error", error);
  box.hidden = !message;
}

async function raw(path, {body, token, method} = {}) {
  const headers = {apikey: publishableKey, Accept: "application/json"};
  if (token) headers.Authorization = "Bearer " + token;
  if (body !== undefined) headers["Content-Type"] = "application/json";
  const response = await fetch(supabaseUrl + path, {
    method: method || (body === undefined ? "GET" : "POST"),
    headers, body: body === undefined ? undefined : JSON.stringify(body),
    signal: AbortSignal.timeout(20000),
  });
  const data = await response.text();
  let result = null;
  try { result = data ? JSON.parse(data) : null; }
  catch { throw new Error("Supabase returned an unreadable response."); }
  if (!response.ok) {
    throw new Error(result?.message || result?.msg || result?.error_description || "Supabase returned HTTP " + response.status);
  }
  return result;
}

function setSession(data) {
  session = {...data, expiresAt: Date.now() + (data.expires_in || 3600) * 1000};
}

async function userToken() {
  if (!session) throw new Error("Sign in to use the workspace.");
  if (Date.now() < session.expiresAt - 30000) return session.access_token;
  if (!refresh) {
    refresh = raw("/auth/v1/token?grant_type=refresh_token", {body: {refresh_token: session.refresh_token}})
      .then(setSession).finally(() => { refresh = null; });
  }
  await refresh;
  return session.access_token;
}

async function api(path, body, privateAccess = false) {
  return raw("/rest/v1/" + path, {body, token: privateAccess ? await userToken() : undefined});
}

const rpc = (name, body = {}, privateAccess = false) => api("rpc/wf_training_" + name, body, privateAccess);

async function perform(work) {
  if (busy) return;
  busy = true;
  notice();
  document.querySelector("main").setAttribute("aria-busy", "true");
  const controls = [...document.querySelectorAll("button,select")].filter(control => !control.disabled);
  controls.forEach(control => { control.disabled = true; });
  try { await work(); }
  catch (error) { notice(error.message || "The operation failed.", true); }
  finally {
    controls.forEach(control => { control.disabled = false; });
    updateDisabled();
    busy = false;
    document.querySelector("main").removeAttribute("aria-busy");
  }
}

function options(id, items, value = "") {
  const select = get(id);
  select.replaceChildren(...items.map(([key, label]) => {
    const option = element("option", label);
    option.value = key;
    return option;
  }));
  if (items.some(([key]) => key === value)) select.value = value;
}

function updateDisabled() {
  get("read-table").disabled = !get("project").value;
  get("start-private").disabled = !get("experience").value || !get("private-case").value;
  get("open-trace").disabled = !get("recent-runs").value;
  get("dataset").disabled = !get("dataset").options.length;
  get("publish-form").querySelector("button[type=submit]").disabled = !get("dataset").value;
}

function switchView(next) {
  view = next;
  notice();
  display("demo-controls", next === "demo");
  display("workspace", next === "workspace");
  display("runner", false);
  display("auth", !session);
  display("studio", !!session);
  for (const id of ["demo-nav", "studio-nav"]) get(id).removeAttribute("aria-current");
  get(next === "demo" ? "demo-nav" : "studio-nav").setAttribute("aria-current", "page");
}

function renderTemplates() {
  const order = ["incident", "order", "payables"];
  get("templates").replaceChildren(...order.filter(key => catalog[key]).map(key => {
    const template = catalog[key];
    const button = element("button", undefined, "template");
    button.type = "button";
    button.setAttribute("aria-pressed", key === currentTemplate ? "true" : "false");
    button.append(element("strong", template.name), element("span", template.description));
    button.addEventListener("click", () => perform(async () => {
      currentTemplate = key;
      renderTemplates();
      await resetDemo();
    }));
    return button;
  }));
}

async function resetDemo(selected = "") {
  demoHistory = [];
  const template = catalog[currentTemplate];
  options("demo-case", Object.keys(template.records).map(key => [key, key]), selected);
  await playDemo();
}

async function playDemo(action) {
  const history = action ? [...demoHistory, action] : demoHistory;
  const result = await rpc("demo", {p_template: currentTemplate, p_case: get("demo-case").value, p_actions: history});
  demoHistory = history;
  renderRun(result, result.transitions, catalog[currentTemplate].definition.actions, false);
}

function renderRun(state, trace, specs, privateAccess) {
  lastView = state;
  display("runner", true);
  display("restart", !!state.observation && (!privateAccess || !!privateRun));
  get("run-kind").textContent = privateAccess ? "PRIVATE EPISODE" : "SAMPLE EPISODE";
  get("episode-title").textContent = state.case_id || "Episode trace";
  get("status").textContent = {running: "In progress", terminated: "Finished", truncated: "Step limit reached"}[state.status];
  get("instruction").textContent = state.instruction || "";
  get("reward").textContent = String(state.total_reward ?? 0);
  get("cost").textContent = usd.format((state.total_cost_cents ?? 0) / 100);
  get("steps").textContent = String(state.step || trace.length);
  get("observation").replaceChildren(...Object.entries(state.observation || {}).map(([key, value]) => {
    const row = element("div");
    row.append(element("dt", title(key)), element("dd", typeof value === "object" ? JSON.stringify(value) : String(value)));
    return row;
  }));
  get("actions").replaceChildren(...(state.actions || []).map(choice => {
    const button = element("button", choice.label);
    button.type = "button";
    button.addEventListener("click", () => perform(() => privateAccess ? playPrivate(choice.id) : playDemo(choice.id)));
    return button;
  }));
  if (!state.actions?.length) get("actions").append(element("span", state.status === "running" ? "Saved trace" : "Episode complete"));
  const traceList = get("trace");
  traceList.replaceChildren(...trace.map(transition => {
    const entry = element("li");
    entry.append(element("strong", transition.step + ". " + (specs[transition.action]?.label || title(transition.action))));
    for (const item of transition.consequences) {
      const change = [item.reward ? (item.reward > 0 ? "+" : "") + item.reward + " reward" : "",
        item.cost_cents ? usd.format(item.cost_cents / 100) : "", item.policy ? title(item.policy) : ""].filter(Boolean);
      const message = [item.message, change.join(" · ")].filter(Boolean).join(" · ");
      if (message) entry.append(element("p", message, item.policy ? "warn" : ""));
    }
    return entry;
  }));
  if (!trace.length) traceList.append(element("li", "The trace begins with your first decision."));
  traceList.scrollTop = traceList.scrollHeight;
}

async function loadProjects(selected = "") {
  projects = await api("wf_projects?select=id,name&order=created_at.desc", undefined, true);
  options("project", projects.map(project => [project.id, project.name]), selected);
  await loadResources();
}

async function loadResources({dataset = get("dataset").value, experience = get("experience").value} = {}) {
  privateRun = null;
  pendingDecision = null;
  display("runner", false);
  const project = get("project").value;
  display("authoring", !!project);
  display("run-controls", !!project);
  if (!project) return;
  const filter = "project_id=eq." + encodeURIComponent(project) + "&order=created_at.desc";
  [datasets, experiences] = await Promise.all([
    api("wf_training_datasets?select=id,name&" + filter, undefined, true),
    api("wf_training_experiences?select=id,name,dataset_id,definition,created_at&" + filter, undefined, true),
  ]);
  options("dataset", datasets.map(item => [item.id, item.name]), dataset);
  options("experience", experiences.map(item => [item.id, item.name + " · " + item.created_at.slice(0, 10)]), experience);
  await loadExperience();
}

async function loadExperience() {
  privateRun = null;
  pendingDecision = null;
  display("runner", false);
  const experience = experiences.find(item => item.id === get("experience").value);
  if (!experience) {
    options("private-case", []);
    options("recent-runs", []);
    return;
  }
  const [snapshots] = await Promise.all([
    api("wf_training_datasets?select=records&id=eq." + encodeURIComponent(experience.dataset_id), undefined, true),
    loadRuns(),
  ]);
  options("private-case", Object.keys(snapshots[0]?.records || {}).map(key => [key, key]));
}

async function loadRuns(selected = "") {
  const id = get("experience").value;
  if (!id) return;
  const runs = await rpc("list_runs", {p_experience: id}, true);
  options("recent-runs", runs.map(row => [row.id, row.case_id + " · " + title(row.status)]), selected);
}

function showStudio() {
  switchView("workspace");
  if (session) get("account").textContent = session.user?.email || "";
}

async function startPrivate(caseKey = get("private-case").value) {
  const experience = experiences.find(item => item.id === get("experience").value);
  privateRun = await rpc("reset", {p_experience: experience.id, p_case: caseKey}, true);
  privateHistory = [];
  pendingDecision = null;
  renderRun(privateRun, privateHistory, experience.definition.actions, true);
  await loadRuns(privateRun.run_id);
}

async function playPrivate(action) {
  if (pendingDecision && pendingDecision.action !== action) {
    throw new Error("Retry the pending decision first.");
  }
  pendingDecision ||= {action, id: crypto.randomUUID()};
  try {
    privateRun = await rpc("step", {
      p_run: privateRun.run_id, p_step: privateRun.step, p_action: action, p_request: pendingDecision.id,
    }, true);
  } catch (error) {
    throw new Error(error.message + " Retry this decision or restart the episode.", {cause: error});
  }
  pendingDecision = null;
  privateHistory = [...privateHistory, privateRun];
  const experience = experiences.find(item => item.id === get("experience").value);
  renderRun(privateRun, privateHistory, experience.definition.actions, true);
  if (privateRun.status !== "running") await loadRuns(privateRun.run_id);
}

async function readSourceTable() {
  const table = get("source-table").value.trim();
  const key = get("source-id").value.trim();
  const columns = [...new Set([key, ...get("source-columns").value.split(",").map(part => part.trim()).filter(Boolean)])];
  if (!ident.test(table) || !columns.every(column => ident.test(column)) || columns.length < 2) {
    throw new Error("Enter the table, case ID column and at least one other column.");
  }
  const query = new URLSearchParams({select: columns.join(","), order: key + ".asc", limit: "1000"});
  const rows = await api(table + "?" + query, undefined, true);
  const records = Object.create(null);
  for (const row of rows) {
    const label = row[key] === null || row[key] === undefined ? "" : String(row[key]);
    if (!caseId.test(label) || Object.hasOwn(records, label)) throw new Error("Source rows must have unique, valid case IDs.");
    records[label] = row;
  }
  if (!rows.length) throw new Error("This table returned no rows for the current account.");
  importedText = clone(records);
  intake = {kind: "supabase_table", table, columns, case_key: key, row_count: rows.length};
  get("records").value = importedText;
  if (!get("dataset-name").value) get("dataset-name").value = table;
  notice("Loaded " + rows.length + " rows. Save the snapshot to use them in an experience.");
}

get("demo-nav").addEventListener("click", () => perform(async () => {
  switchView("demo");
  await playDemo();
}));
get("studio-nav").addEventListener("click", () => perform(async () => {
  showStudio();
  if (session) await loadProjects(get("project").value);
}));
get("demo-case").addEventListener("change", () => perform(() => resetDemo(get("demo-case").value)));
get("copy-sample").addEventListener("click", () => perform(async () => {
  const sample = catalog[currentTemplate];
  get("records").value = clone(sample.records);
  get("definition").value = clone(sample.definition);
  get("dataset-name").value = sample.name + " sample records";
  get("experience-name").value = sample.name;
  intake = {kind: "sample", template: currentTemplate};
  importedText = get("records").value;
  showStudio();
  if (session) await loadProjects(get("project").value);
  notice("Template loaded. " + (session ? "Choose a project to save it." : "Sign in to save it."));
}));
get("auth-form").addEventListener("submit", event => {
  event.preventDefault();
  perform(async () => {
    const signup = event.submitter?.id === "signup";
    const data = await raw(signup ? "/auth/v1/signup" : "/auth/v1/token?grant_type=password",
      {body: {email: get("email").value.trim(), password: get("password").value}});
    get("password").value = "";
    if (!data.access_token) {
      notice("Check your email to confirm your account, then sign in here.");
      return;
    }
    setSession(data);
    showStudio();
    await loadProjects();
  });
});
get("signout").addEventListener("click", () => perform(async () => {
  try { await raw("/auth/v1/logout?scope=local", {token: await userToken(), method: "POST"}); }
  finally {
    session = null;
    projects = []; datasets = []; experiences = []; privateRun = null; privateHistory = []; pendingDecision = null;
    intake = {kind: "manual"}; importedText = ""; lastView = null;
    get("records").value = ""; get("definition").value = "";
    get("dataset-name").value = ""; get("experience-name").value = "";
    get("observation").replaceChildren(); get("trace").replaceChildren(); get("instruction").textContent = "";
    showStudio();
  }
}));
get("new-project").addEventListener("submit", event => {
  event.preventDefault();
  perform(async () => {
    const id = crypto.randomUUID();
    await api("wf_projects", {id, owner_id: session.user.id, name: get("project-name").value.trim()}, true);
    get("project-name").value = "";
    await loadProjects(id);
    notice("Project created.");
  });
});
get("project").addEventListener("change", () => perform(() => loadResources()));
get("experience").addEventListener("change", () => perform(loadExperience));
get("read-table").addEventListener("click", () => perform(readSourceTable));
get("start-private").addEventListener("click", () => perform(() => startPrivate()));
get("restart").addEventListener("click", () => perform(async () => {
  if (view === "demo") await resetDemo(get("demo-case").value);
  else await startPrivate(lastView.case_id);
}));
get("open-trace").addEventListener("click", () => perform(async () => {
  const trace = await rpc("trace", {p_run: get("recent-runs").value}, true);
  const experience = experiences.find(item => item.id === get("experience").value);
  privateRun = null;
  renderRun(trace, trace.transitions, experience.definition.actions, true);
}));
get("dataset-form").addEventListener("submit", event => {
  event.preventDefault();
  perform(async () => {
    const sourceText = get("records").value;
    const records = JSON.parse(sourceText);
    const source = sourceText === importedText ? intake : {kind: "manual", ...(importedText ? {derived_from: intake} : {})};
    const id = await rpc("create_dataset", {
      p_project: get("project").value, p_name: get("dataset-name").value.trim(), p_records: records, p_source: source,
    }, true);
    await loadResources({dataset: id});
    notice("Snapshot saved. You can now publish an experience that uses it.");
  });
});
get("publish-form").addEventListener("submit", event => {
  event.preventDefault();
  perform(async () => {
    const id = await rpc("publish", {
      p_project: get("project").value, p_dataset: get("dataset").value,
      p_name: get("experience-name").value.trim(), p_definition: JSON.parse(get("definition").value),
    }, true);
    await loadResources({experience: id});
    notice("Experience published. Choose a case and start an episode.");
  });
});

await perform(async () => {
  catalog = await rpc("catalog");
  renderTemplates();
  await resetDemo();
});
