'use strict';

// The page of the access-control editor (server.py). It edits the policy as plain
// JSON in memory; every check and the save go through the server, which uses the
// backend's own code.

const TOKEN = document.querySelector('meta[name="editor-token"]').content;
const ROOT_ORDER = ['version', 'global', 'groups'];
const GLOBAL_ORDER = ['subagents', 'blocked_tools'];
const GROUP_ORDER = ['alias', 'display_name', 'priority', 'search_index', 'starter_prompts', 'orchestrator', 'subagents'];
const MAX_ALIAS = 40;
const GRANT_KEYS = ['search_index', 'starter_prompts', 'orchestrator', 'subagents'];
const GUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

const S = {
  envs: [],
  env: null,
  file: '',
  etag: null,
  canonical: true,
  parseError: null,
  rawText: '',
  catalog: null,
  data: null,
  baseline: '',
  page: {kind: 'overview'},
  check: null,
  checkSeq: 0,
  undo: [],
  matrixFilter: '',
  collapsed: new Set(),
};

// -- small helpers -------------------------------------------------------------

function h(tag, attrs, ...children) {
  const el = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs || {})) {
    if (value == null || value === false) continue;
    if (key.startsWith('on') && typeof value === 'function') el.addEventListener(key.slice(2), value);
    else if (key === 'class') el.className = value;
    else if (key === 'value' || key === 'checked') el[key] = value;
    else el.setAttribute(key, value === true ? '' : String(value));
  }
  return fill(el, ...children);
}

// The DOM's replaceChildren and append print null and lists as text; this skips
// null and false and flattens lists, as h() does with its children.
function fill(el, ...children) {
  el.replaceChildren(...children.flat(Infinity).filter(child => child != null && child !== false));
  return el;
}

async function api(path, body) {
  const options = body === undefined ? {} : {
    method: 'POST',
    headers: {'Content-Type': 'application/json', 'X-Editor-Token': TOKEN},
    body: JSON.stringify(body),
  };
  const response = await fetch(path, options);
  let data = null;
  try {
    data = await response.json();
  } catch {
    // not JSON: the status says what happened
  }
  if (!response.ok) {
    const error = new Error((data && data.error) || `${response.status} ${response.statusText}`);
    error.status = response.status;
    error.body = data || {};
    throw error;
  }
  return data;
}

const plural = (n, word) => `${n} ${word}${n === 1 ? '' : 's'}`;
const has = (obj, key) => !!obj && Object.prototype.hasOwnProperty.call(obj, key);
const isObject = value => !!value && typeof value === 'object' && !Array.isArray(value);

function listText(names, last = 'and') {
  if (names.length < 2) return names.join('');
  return `${names.slice(0, -1).join(', ')} ${last} ${names[names.length - 1]}`;
}

// Sets obj[key]; a new key goes where `order` puts it, so the file keeps one layout.
function put(obj, key, value, order) {
  if (has(obj, key)) {
    obj[key] = value;
    return value;
  }
  const rank = k => (order.includes(k) ? order.indexOf(k) : order.length);
  const entries = Object.entries(obj);
  const at = entries.findIndex(([k]) => rank(k) > rank(key));
  entries.splice(at < 0 ? entries.length : at, 0, [key, value]);
  for (const k of Object.keys(obj)) delete obj[k];
  for (const [k, v] of entries) obj[k] = v;
  return value;
}

// Adds a name to a list at its place in `order`, without moving the others.
function insertOrdered(list, name, order) {
  if (list.includes(name)) return;
  const rank = n => (order.includes(n) ? order.indexOf(n) : Infinity);
  const at = list.findIndex(n => rank(n) > rank(name));
  list.splice(at < 0 ? list.length : at, 0, name);
}

function removeFrom(list, name) {
  const at = list.indexOf(name);
  if (at >= 0) list.splice(at, 1);
}

// -- the catalog: what the backend can grant -------------------------------------

const ORCH = () => S.catalog.orchestrator;
const agentInfo = name => S.catalog.agents.find(agent => agent.name === name);
const subagentNames = () => S.catalog.agents.map(agent => agent.name).filter(name => name !== ORCH());
const toolNames = agent => (agentInfo(agent)?.tools || []).map(tool => tool.name);

// Each tool once, in catalog order, with every agent that has it.
function everyTool() {
  const tools = new Map();
  for (const agent of S.catalog.agents) {
    for (const tool of agent.tools) {
      if (!tools.has(tool.name)) tools.set(tool.name, {...tool, agents: []});
      tools.get(tool.name).agents.push(agent.name);
    }
  }
  return tools;
}

// -- the policy ----------------------------------------------------------------

const shapeOk = () => isObject(S.data) && S.data.version === 2
  && ['global', 'groups'].every(key => !has(S.data, key) || isObject(S.data[key]));
const policyGlobal = () => (isObject(S.data?.global) ? S.data.global : {});
const isOn = name => isObject(policyGlobal().subagents) && policyGlobal().subagents[name] === true;
const blockedTools = () => (Array.isArray(policyGlobal().blocked_tools) ? policyGlobal().blocked_tools : []);
const isBlocked = tool => blockedTools().includes(tool);
const groups = () => (isObject(S.data?.groups) ? S.data.groups : {});
const group = id => groups()[id];
// A group goes by its alias, or else its display name.
const groupLabel = id => group(id)?.alias || group(id)?.display_name || id;
const priorityOf = id => (typeof group(id)?.priority === 'number' ? group(id).priority : -Infinity);
const byPriority = () => Object.keys(groups())
  .sort((a, b) => priorityOf(b) - priorityOf(a) || groupLabel(a).localeCompare(groupLabel(b)));
// A grant is a group's: {kind: 'group', id}. A user in no group gets nothing.
const refKey = ref => `group:${ref.id}`;
const refLabel = ref => groupLabel(ref.id);
const grantOrder = () => GROUP_ORDER;
const readGrant = ref => group(ref.id) || {};
const writeGrant = ref => group(ref.id);

function toolsOf(grant, agent) {
  const entry = agent === ORCH() ? grant.orchestrator : grant.subagents?.[agent];
  return Array.isArray(entry?.tools) ? entry.tools : [];
}

const hasSubagent = (grant, name) => isObject(grant.subagents) && has(grant.subagents, name);

// Granted, and neither switched off nor blocked for everyone.
function given(grant, agent, tool) {
  if (!toolsOf(grant, agent).includes(tool) || isBlocked(tool)) return false;
  return agent === ORCH() || (hasSubagent(grant, agent) && isOn(agent));
}

function setSubagent(ref, name, on) {
  const grant = writeGrant(ref);
  if (on) {
    if (!isObject(grant.subagents)) put(grant, 'subagents', {}, grantOrder(ref));
    if (!has(grant.subagents, name)) put(grant.subagents, name, {tools: []}, subagentNames());
  } else if (isObject(grant.subagents)) {
    delete grant.subagents[name];
  }
}

function setTool(ref, agent, tool, on) {
  const grant = writeGrant(ref);
  let entry;
  if (agent === ORCH()) {
    if (!isObject(grant.orchestrator)) put(grant, 'orchestrator', {tools: []}, grantOrder(ref));
    entry = grant.orchestrator;
  } else {
    if (on) setSubagent(ref, agent, true);
    entry = grant.subagents?.[agent];
    if (!entry) return;
  }
  if (!Array.isArray(entry.tools)) entry.tools = [];
  if (on) insertOrdered(entry.tools, tool, toolNames(agent));
  else removeFrom(entry.tools, tool);
}

function setOn(name, on) {
  if (!isObject(S.data.global)) put(S.data, 'global', {}, ROOT_ORDER);
  if (!isObject(S.data.global.subagents)) put(S.data.global, 'subagents', {}, GLOBAL_ORDER);
  put(S.data.global.subagents, name, on, subagentNames());
}

function setBlocked(tool, on) {
  if (!isObject(S.data.global)) put(S.data, 'global', {}, ROOT_ORDER);
  const global = S.data.global;
  if (!Array.isArray(global.blocked_tools)) put(global, 'blocked_tools', [], GLOBAL_ORDER);
  if (on) insertOrdered(global.blocked_tools, tool, [...everyTool().keys()]);
  else removeFrom(global.blocked_tools, tool);
}

function setIndex(ref, value) {
  const grant = writeGrant(ref);
  if (value.trim() === '') delete grant.search_index;
  else put(grant, 'search_index', value, grantOrder(ref));
}

// -- changes, undo, checks ------------------------------------------------------

const isDirty = () => S.data !== null && JSON.stringify(S.data) !== S.baseline;

function snapshot() {
  const current = JSON.stringify(S.data);
  if (S.undo[S.undo.length - 1] !== current) S.undo.push(current);
  if (S.undo.length > 200) S.undo.shift();
}

function mutate(change, {render = true} = {}) {
  snapshot();
  change();
  changed(render);
}

function changed(render = true) {
  if (render) renderMain();
  renderChrome();
  scheduleCheck();
}

function undo() {
  const current = JSON.stringify(S.data);
  while (S.undo.length) {
    const previous = S.undo.pop();
    if (previous !== current) {
      S.data = JSON.parse(previous);
      if (S.page.kind === 'group' && !group(S.page.id)) S.page = {kind: 'overview'};
      changed();
      toast('Undone');
      return;
    }
  }
  renderTop();
  toast('Nothing to undo');
}

let checkTimer = null;
function scheduleCheck(delay = 250) {
  clearTimeout(checkTimer);
  checkTimer = setTimeout(runCheck, delay);
}

async function runCheck() {
  clearTimeout(checkTimer);
  if (S.data === null) return;
  const seq = ++S.checkSeq;
  let result;
  try {
    result = await api('/api/check', {env: S.env, data: S.data});
  } catch (error) {
    result = {errors: [{where: '', msg: `The file could not be checked: ${error.message}`}], warnings: [], diff: ''};
  }
  if (seq !== S.checkSeq) return;
  S.check = result;
  renderChrome();
}

// -- issues --------------------------------------------------------------------

function issues() {
  if (!S.check) return [];
  return [
    ...S.check.errors.map(issue => ({...issue, level: 'error'})),
    ...S.check.warnings.map(issue => ({...issue, level: 'warning'})),
  ];
}

// The pages an issue belongs to: its place, and every group its message names.
function pagesOf(issue) {
  const pages = new Set();
  const where = issue.where || '';
  const match = /^groups\.([0-9a-f-]{36})/i.exec(where);
  if (match) pages.add(`group:${match[1].toLowerCase()}`);
  else if (where.startsWith('global')) pages.add('global');
  const text = issue.msg.toLowerCase();
  for (const id of Object.keys(groups())) if (text.includes(id)) pages.add(`group:${id}`);
  return pages;
}

// The overview lists every issue; each other page, its own.
const issuesFor = key => (key === 'overview' ? issues() : issues().filter(issue => pagesOf(issue).has(key)));

// Where an issue is fixed: a page key and, for a grant's subagents and tools, the
// overview table's cell (a data-key) in `agent`'s rows.
function fixAt(issue) {
  const where = issue.where || '';
  if (where.startsWith('global')) return {key: 'global'};
  const match = /^groups\.([0-9a-f-]{36})(?:\.(orchestrator|subagents)(?:\.([^.]+))?)?/i.exec(where);
  if (!match) return {key: null};
  const owner = `group:${match[1].toLowerCase()}`;
  if (!match[2]) return {key: owner};
  const named = /^'([^']+)'/.exec(issue.msg)?.[1];
  const agent = match[2] === 'subagents' ? match[3] || named : ORCH();
  if (!agent) return {key: 'overview'};
  let tool = null;
  if (issue.msg.includes(' is not a tool of ')) tool = named;
  else if (issue.msg.includes(' lacks read_file')) tool = 'read_file';
  return {key: 'overview', agent, cell: `cell:${owner}:${agent}${tool ? `:${tool}` : ''}`};
}

function worstFor(key) {
  const list = issuesFor(key);
  if (list.some(issue => issue.level === 'error')) return 'error';
  return list.length ? 'warning' : null;
}

// Group ids read as their names: the alias with the display name, as an issue can be
// that two groups go by one name.
function readable(text) {
  let out = text;
  for (const [id, entry] of Object.entries(groups())) {
    if (!isObject(entry) || !(entry.alias || entry.display_name)) continue;
    const both = entry.alias && entry.display_name && entry.alias !== entry.display_name;
    out = out.split(id).join(both ? `${entry.alias} (${entry.display_name})` : groupLabel(id));
  }
  return out;
}

function place(where) {
  if (!where) return 'The file';
  const parts = where.split('.');
  const out = [];
  for (let i = 0; i < parts.length; i++) {
    const part = parts[i];
    if (part === 'groups' && parts[i + 1]) out.push(groupLabel(parts[++i]));
    else if (part === 'global') out.push('Global');
    else if (/^\d+$/.test(part)) out.push(`#${Number(part) + 1}`);
    else out.push(part.replaceAll('_', ' '));
  }
  return out.join(' › ');
}

// `withLinks`: each issue links to where it is fixed, unless that is this page.
function issueList(list, withLinks) {
  return h('ul', {class: 'issues'}, list.map(issue => {
    const fix = fixAt(issue);
    const target = fix.key || [...pagesOf(issue)][0];
    let link = null;
    if (withLinks && fix.cell) {
      link = h('button', {class: 'link', onclick: () => showCell(fix)}, pageKey() === 'overview' ? 'Show' : 'Show in the table');
    } else if (withLinks && target && target !== pageKey()) {
      link = h('button', {class: 'link', onclick: () => go(pageFromKey(target))}, 'Open');
    }
    return h('li', {class: issue.level},
      h('span', {class: 'issue-level'}, issue.level === 'error' ? 'Error' : 'Warning'),
      h('span', {class: 'issue-text'},
        h('span', {class: 'issue-where'}, place(issue.where)),
        ' ',
        readable(issue.msg)),
      link);
  }));
}

function issuesContent() {
  const list = issuesFor(pageKey());
  return list.length ? issueList(list, true) : null;
}

const issuesBox = () => h('div', {id: 'page-issues'}, issuesContent());

// Refills the page's issue list after a check without moving what the user is
// working on. The overview's list sits under the table, which gives it room: a cell
// the list would cover scrolls up just enough to stay in view. Elsewhere the list
// sits on top, and the page scrolls by as much as the list grows or shrinks.
function renderPageIssues() {
  const box = document.getElementById('page-issues');
  if (!box) return;
  const main = document.getElementById('main');
  const table = document.getElementById('matrix');
  const active = document.activeElement;
  const anchor = main.contains(active) && !box.contains(active) ? active : null;
  const before = anchor?.getBoundingClientRect().top;
  fill(box, issuesContent());
  if (!anchor) return;
  if (table?.contains(anchor)) {
    const bottom = table.getBoundingClientRect().top + table.clientTop + table.clientHeight;
    const covered = anchor.getBoundingClientRect().bottom - bottom;
    if (covered > 0) table.scrollTop += covered;
  } else {
    main.scrollTop += anchor.getBoundingClientRect().top - before;
  }
}

// -- navigation ----------------------------------------------------------------

const PAGES = ['overview', 'global', 'json'];
const pageKey = (page = S.page) => (page.kind === 'group' ? `group:${page.id}` : page.kind);

function pageFromKey(key) {
  if (key.startsWith('group:')) return {kind: 'group', id: key.slice(6)};
  return {kind: PAGES.includes(key) ? key : 'overview'};
}

function go(page) {
  S.page = page;
  updateHash();
  renderSide();
  renderMain();
  document.getElementById('main').scrollTop = 0;
}

function updateHash() {
  history.replaceState(null, '', `#${encodeURIComponent(S.env || '')}/${encodeURIComponent(pageKey())}`);
}

function parseHash() {
  const raw = location.hash.slice(1);
  const at = raw.indexOf('/');
  if (at < 0) return [decodeURIComponent(raw), null];
  return [decodeURIComponent(raw.slice(0, at)), decodeURIComponent(raw.slice(at + 1))];
}

// -- rendering -----------------------------------------------------------------

function renderAll() {
  renderTop();
  renderSide();
  renderMain();
}

function renderChrome() {
  renderTop();
  renderSide();
  renderPageIssues();
}

const pill = (kind, text, onclick) => h(onclick ? 'button' : 'span', {class: `pill ${kind}`, onclick}, text);

function renderTop() {
  const dirty = isDirty();
  const errors = S.check ? S.check.errors.length : 0;
  const warnings = S.check ? S.check.warnings.length : 0;
  const toOverview = () => go({kind: 'overview'});
  let status = null;
  if (S.parseError) status = pill('bad', 'Not valid JSON');
  else if (S.data !== null) status = dirty ? pill('warn', 'Unsaved changes') : pill('ok', 'Saved');
  fill(document.getElementById('top'),
    h('div', {class: 'brand'}, 'Access control'),
    h('label', {class: 'env'}, 'Environment ',
      h('select', {onchange: event => switchEnv(event.target.value)},
        S.envs.map(env => h('option', {value: env.env, selected: env.env === S.env}, env.env)))),
    h('code', {class: 'file'}, S.file),
    status,
    errors ? pill('bad', plural(errors, 'error'), toOverview) : null,
    warnings ? pill('warn', plural(warnings, 'warning'), toOverview) : null,
    h('div', {class: 'spacer'}),
    h('button', {class: 'btn', onclick: undo, disabled: !S.undo.length, title: 'Undo (Ctrl+Z)'}, 'Undo'),
    h('button', {class: 'btn', onclick: discard, disabled: !dirty}, 'Discard changes'),
    h('button', {class: 'btn primary', onclick: openReview, disabled: !dirty, title: 'Ctrl+S'}, 'Review & save'),
  );
}

function renderSide() {
  const side = document.getElementById('side');
  const item = (key, label, extra) => {
    const level = worstFor(key);
    return h('button', {class: `nav${pageKey() === key ? ' active' : ''}`, onclick: () => go(pageFromKey(key))},
      h('span', {class: 'nav-label'}, label),
      extra,
      level ? h('span', {class: `dot ${level}`, title: level === 'error' ? 'Has errors' : 'Has warnings'}) : null);
  };
  if (!shapeOk()) {
    side.replaceChildren(item('json', 'JSON'));
    return;
  }
  const ids = byPriority();
  fill(side,
    item('overview', 'Overview'),
    item('global', 'Global switches'),
    h('div', {class: 'nav-head'}, h('span', null, 'Groups, highest first'),
      h('button', {class: 'link', onclick: () => openAddGroup()}, '+ Add')),
    ids.map(id => item(`group:${id}`, groupLabel(id), h('span', {class: 'prio'}, String(group(id)?.priority ?? '?')))),
    ids.length ? null : h('p', {class: 'muted small pad'}, 'No groups yet.'),
    h('div', {class: 'nav-sep'}),
    item('json', 'JSON'),
  );
}

// Re-renders the page, keeping the focused field and where the page and its table
// are scrolled to.
function renderMain() {
  const main = document.getElementById('main');
  const table = document.getElementById('matrix');
  const scroll = {page: main.scrollTop, top: table?.scrollTop, left: table?.scrollLeft};
  const active = document.activeElement;
  const key = active && main.contains(active) ? active.dataset.key : null;
  let selection = null;
  try {
    if (key && typeof active.selectionStart === 'number') selection = [active.selectionStart, active.selectionEnd];
  } catch {
    // inputs without a text selection
  }
  const page = currentPage();
  main.classList.toggle('fit', page.classList.contains('fit'));
  main.replaceChildren(page);
  main.scrollTop = scroll.page;
  const nextTable = document.getElementById('matrix');
  if (table && nextTable) {
    nextTable.scrollTop = scroll.top;
    nextTable.scrollLeft = scroll.left;
  }
  if (!key) return;
  const next = main.querySelector(`[data-key="${CSS.escape(key)}"]`);
  if (!next) return;
  next.focus({preventScroll: true});
  try {
    if (selection) next.setSelectionRange(...selection);
  } catch {
    // inputs without a text selection
  }
}

function currentPage() {
  if (S.parseError) return pageBroken();
  if (S.data === null) return h('p', {class: 'loading'}, 'Loading…');
  if (!shapeOk()) return pageWrongShape();
  switch (S.page.kind) {
    case 'global': return pageGlobal();
    case 'group': return group(S.page.id) ? pageGroup(S.page.id) : pageOverview();
    case 'json': return pageJson();
    default: return pageOverview();
  }
}

// -- building blocks -----------------------------------------------------------

function card(title, note, ...body) {
  return h('section', {class: 'card'},
    title ? h('h2', null, title) : null,
    note ? h('p', {class: 'muted small'}, note) : null,
    body);
}

function field(label, hint, ...control) {
  return h('label', {class: 'field'},
    h('span', {class: 'field-label'}, label),
    control,
    hint ? h('span', {class: 'field-hint muted small'}, hint) : null);
}

function toggle(on, onchange, label, {disabled = false, key = null, title = label} = {}) {
  return h('label', {class: 'switch', title},
    h('input', {
      type: 'checkbox', role: 'switch', checked: on, disabled, 'aria-label': label, 'data-key': key,
      onchange: event => onchange(event.target.checked),
    }),
    h('span', {class: 'slider'}));
}

// A text field edits the data as you type without re-rendering the page, so it
// keeps focus. Undo takes back the whole edit: the snapshot is taken on focus.
// `rerender`: redraw the page once the edit is done (the field loses focus).
function textInput({value, placeholder, key, onvalue, trim = false, rerender = false, type = 'text', cls = '', disabled = false, multiline = false}) {
  const attrs = {
    class: `input ${cls}`, value: value ?? '', placeholder, disabled, 'data-key': key,
    onfocus: () => snapshot(),
    oninput: event => {
      onvalue(event.target.value);
      changed(false);
    },
    onchange: event => {
      const trimmed = event.target.value.trim();
      if (trim && trimmed !== event.target.value) {
        event.target.value = trimmed;
        onvalue(trimmed);
        changed(false);
      }
      if (rerender) renderMain();
    },
  };
  return multiline ? h('textarea', {...attrs, rows: 2}) : h('input', {...attrs, type});
}

function chipFor(id) {
  return h('button', {class: 'chip link-chip', onclick: () => go({kind: 'group', id})}, groupLabel(id));
}

// -- Overview ------------------------------------------------------------------

// Fills the window: only the table scrolls. The issue list sits under it, so a check
// never moves the table.
function pageOverview() {
  const sample = (mark, cls, text) => h('span', null, h('span', {class: `mark ${cls}`}, mark), ` ${text}`);
  return h('div', {class: 'page fit'},
    h('div', {class: 'matrix-bar'},
      h('h1', null, 'Who gets what'),
      h('input', {
        type: 'search', class: 'input filter', placeholder: 'Filter tools and agents…', value: S.matrixFilter,
        oninput: event => {
          S.matrixFilter = event.target.value;
          refreshMatrix();
        },
      }),
      h('button', {class: 'btn small', onclick: () => { S.collapsed.clear(); refreshMatrix(); }}, 'Expand all'),
      h('button', {class: 'btn small', onclick: () => { S.collapsed = new Set(S.catalog.agents.map(a => a.name)); refreshMatrix(); }}, 'Collapse all'),
      h('span', {class: 'legend muted small'}, sample('✓', 'yes', 'given'), sample('✗', 'off', 'switched off'))),
    h('div', {id: 'matrix', class: 'matrix-wrap'}, matrixTable()),
    issuesBox());
}

function refreshMatrix() {
  const box = document.getElementById('matrix');
  if (!box) return;
  const key = box.contains(document.activeElement) ? document.activeElement.dataset.key : null;
  box.replaceChildren(matrixTable());
  if (key) box.querySelector(`[data-key="${CSS.escape(key)}"]`)?.focus({preventScroll: true});
}

// Opens the table at a cell, unfolding its agent and clearing a filter that hides it.
function showCell(fix) {
  S.collapsed.delete(fix.agent);
  if (S.page.kind === 'overview') refreshMatrix();
  else go({kind: 'overview'});
  const find = () => document.querySelector(`#matrix [data-key="${CSS.escape(fix.cell)}"]`);
  if (!find() && S.matrixFilter) {
    S.matrixFilter = '';
    renderMain();
  }
  reveal(find()?.closest('td'), 'center');
}

// Opens the table at a grant's column.
function showColumn(ref) {
  go({kind: 'overview'});
  reveal(document.querySelector(`#matrix [data-key="${CSS.escape(`col:${refKey(ref)}`)}"]`)?.closest('th'), 'nearest');
}

function reveal(el, block) {
  if (!el) return;
  el.scrollIntoView({block, inline: 'center'});
  el.classList.add('flash');
}

const matrixColumns = () => byPriority().map(id => ({kind: 'group', id}));

// The names some column's grant lists that are not in `known`.
function staleNames(namesOf, known) {
  const names = new Set();
  for (const ref of matrixColumns()) {
    for (const name of namesOf(readGrant(ref))) if (!known.has(name)) names.add(name);
  }
  return [...names];
}

function matrixTable() {
  const columns = matrixColumns();
  const filter = S.matrixFilter.trim().toLowerCase();
  const hit = name => !filter || name.toLowerCase().includes(filter);
  const rows = [];
  const infoRow = (label, value) => h('tr', {class: 'info'},
    h('th', {class: 'rowhead'}, label),
    columns.map(ref => h('td', null, value(readGrant(ref), ref))));
  if (!filter) {
    rows.push(infoRow('Priority', (grant, ref) => (ref.kind === 'group' ? String(group(ref.id).priority ?? '?') : '—')));
    rows.push(infoRow('Search index', grant => grant.search_index || h('span', {class: 'muted'}, 'none')));
    rows.push(infoRow('Starter prompts', grant => String(Array.isArray(grant.starter_prompts) ? grant.starter_prompts.length : 0)));
  }
  for (const agent of S.catalog.agents) {
    const isOrch = agent.name === ORCH();
    const nameHit = hit(agent.name);
    const shown = agent.tools.filter(tool => nameHit || hit(tool.name));
    const stale = staleNames(grant => toolsOf(grant, agent.name), new Set(toolNames(agent.name)))
      .filter(name => nameHit || hit(name));
    if (!shown.length && !stale.length && !nameHit) continue;
    const open = filter || !S.collapsed.has(agent.name);
    rows.push(h('tr', {class: 'agent-row'},
      h('th', {class: 'rowhead'},
        h('button', {
          class: 'fold', title: open ? 'Collapse' : 'Expand', 'data-key': `fold:${agent.name}`,
          onclick: () => {
            if (S.collapsed.has(agent.name)) S.collapsed.delete(agent.name);
            else S.collapsed.add(agent.name);
            refreshMatrix();
          },
        }, open ? '▾' : '▸'),
        h('span', {class: 'agent-name', title: agent.description}, agent.name),
        isOrch ? null : h('span', {class: `chip ${isOn(agent.name) ? 'ok' : 'warn'}`}, isOn(agent.name) ? 'on' : 'off for everyone')),
      columns.map(ref => (isOrch ? orchestratorCell(ref) : subagentCell(ref, agent.name)))));
    if (!open) continue;
    for (const tool of shown) {
      rows.push(h('tr', null,
        h('th', {class: 'rowhead tool-cell', title: tool.description},
          h('span', {class: 'tool-name'}, tool.name),
          isBlocked(tool.name) ? h('span', {class: 'chip bad'}, 'blocked') : null),
        columns.map(ref => toolCell(ref, agent.name, tool.name))));
    }
    for (const name of stale) {
      rows.push(staleRow(name, `not a tool of ${agent.name}`, `${agent.name}:${name}`, false,
        ref => toolsOf(readGrant(ref), agent.name).includes(name), ref => setTool(ref, agent.name, name, false)));
    }
  }
  const subagentsOf = grant => Object.keys(isObject(grant.subagents) ? grant.subagents : {});
  for (const name of staleNames(subagentsOf, new Set(subagentNames())).filter(hit)) {
    rows.push(staleRow(name, 'not a subagent of this backend', name, true,
      ref => hasSubagent(readGrant(ref), name), ref => setSubagent(ref, name, false)));
  }
  return h('table', {class: 'matrix'},
    h('thead', null, h('tr', null,
      h('th', {class: 'corner'}, ''),
      columns.map(ref => h('th', {class: 'col'}, columnHead(ref))))),
    h('tbody', null, rows));
}

// A name the backend does not have, which it refuses the file for: each grant that
// lists it can remove it.
function staleRow(name, why, key, agentRow, lists, remove) {
  return h('tr', {class: agentRow ? 'agent-row' : null},
    h('th', {class: agentRow ? 'rowhead' : 'rowhead tool-cell'},
      h('span', {class: agentRow ? 'agent-name' : 'tool-name'}, name),
      h('span', {class: 'chip bad'}, why)),
    matrixColumns().map(ref => h('td', {class: 'cell'},
      lists(ref) ? h('button', {
        class: 'link danger', title: `Remove ${name} from ${refLabel(ref)}`, 'data-key': `cell:${refKey(ref)}:${key}`,
        onclick: () => mutate(() => remove(ref)),
      }, 'Remove') : null)));
}

function columnHead(ref) {
  const entry = group(ref.id);
  return h('button', {
    class: 'col-head', 'data-key': `col:${refKey(ref)}`, onclick: () => go({kind: 'group', id: ref.id}),
    title: `${entry.display_name || '(no name)'}\n${ref.id}`,
  },
  h('span', {class: 'col-name'}, groupLabel(ref.id)),
  h('span', {class: 'muted small'}, `priority ${entry.priority ?? '?'}`));
}

function orchestratorCell(ref) {
  return h('td', {
    class: 'cell always', 'data-key': `cell:${refKey(ref)}:${ORCH()}`,
    title: 'Every user has the orchestrator: it is the assistant they talk to. Its tools are granted below.',
  }, 'always on');
}

// The whole subagent for one group: on grants it, off takes it away with its tools.
function subagentCell(ref, name) {
  const granted = hasSubagent(readGrant(ref), name);
  let why = granted ? 'Granted' : 'Not granted';
  if (granted && !isOn(name)) why = 'Granted, but switched off for everyone (Global switches)';
  return h('td', {class: 'cell'},
    toggle(granted, on => grantSubagent(ref, name, on), `${name} for ${refLabel(ref)}`, {
      key: `cell:${refKey(ref)}:${name}`, title: why,
    }));
}

// ✓ given, ✗ switched off. A click grants the tool (and its subagent, if need be) or
// takes it away. A cross that a global switch decides is changed on the Global
// switches page.
function toolCell(ref, agent, tool) {
  const grant = readGrant(ref);
  const yes = given(grant, agent, tool);
  let why = yes ? 'Given: click to take it away' : 'Switched off: click to grant it';
  let locked = false;
  if (!yes && isBlocked(tool)) {
    why = 'Blocked for everyone: see Global switches';
    locked = true;
  } else if (!yes && agent !== ORCH() && !isOn(agent)) {
    why = `${agent} is switched off for everyone: see Global switches`;
    locked = true;
  } else if (!yes && agent !== ORCH() && !hasSubagent(grant, agent)) {
    why = `Switched off: click to grant it, and ${agent} with it`;
  }
  return h('td', {class: `cell ${yes ? 'yes' : 'off'}`},
    h('button', {
      class: 'tick', title: why, disabled: locked, 'aria-pressed': String(yes),
      'aria-label': `${tool} in ${agent} for ${refLabel(ref)}`, 'data-key': `cell:${refKey(ref)}:${agent}:${tool}`,
      onclick: () => mutate(() => setTool(ref, agent, tool, !yes)),
    }, yes ? '✓' : '✗'));
}

function grantSubagent(ref, name, on) {
  const count = toolsOf(readGrant(ref), name).length;
  if (!on && count && !confirm(`Take ${name}, and the ${plural(count, 'tool')} granted in it, away from ${refLabel(ref)}?`)) {
    renderMain();
    return;
  }
  mutate(() => setSubagent(ref, name, on));
}

// -- Global switches -------------------------------------------------------------

function pageGlobal() {
  const tools = everyTool();
  const known = new Set(subagentNames());
  const unknownOn = Object.keys(isObject(policyGlobal().subagents) ? policyGlobal().subagents : {}).filter(name => !known.has(name));
  const unknownBlocked = blockedTools().filter(name => !tools.has(name));
  const sections = [];
  const seen = new Set(S.catalog.file_tools);
  sections.push({title: 'File tools, which every agent has', names: S.catalog.file_tools});
  for (const agent of S.catalog.agents) {
    const own = agent.tools.map(tool => tool.name).filter(name => !seen.has(name));
    own.forEach(name => seen.add(name));
    if (own.length) sections.push({title: agent.name === ORCH() ? 'The orchestrator' : agent.name, names: own});
  }
  return h('div', {class: 'page'},
    h('h1', null, 'Global switches'),
    h('p', {class: 'lead'}, 'These hold for every user, whatever their group grants.'),
    issuesBox(),
    card('Subagents', 'A subagent that is off is gone for everyone. One that is on reaches the users whose group grants it, and runs only where the environment configures its resource (ADF_FACTORY_MAPPING and the like).',
      subagentNames().map(name => {
        const who = byPriority().filter(id => hasSubagent(group(id), name));
        return h('div', {class: 'row'},
          toggle(isOn(name), on => mutate(() => setOn(name, on)), `${name}: ${isOn(name) ? 'on' : 'off'}`, {key: `on:${name}`}),
          h('div', {class: 'grow'},
            h('div', {class: 'name'}, name, ' ', h('span', {class: `chip ${isOn(name) ? 'ok' : 'warn'}`}, isOn(name) ? 'on' : 'off')),
            h('div', {class: 'muted small'}, agentInfo(name).description),
            h('div', {class: 'small granted-to'}, 'Granted to: ',
              who.length ? who.map(chipFor) : h('span', {class: 'muted'}, 'no group'))));
      }),
      unknownOn.map(name => h('div', {class: 'row unknown'},
        h('span', {class: 'tool-name'}, name),
        h('span', {class: 'chip bad'}, 'not a subagent of this backend'),
        h('button', {class: 'btn small danger', onclick: () => mutate(() => { delete S.data.global.subagents[name]; })}, 'Remove')))),
    card('Blocked for everyone', 'A blocked tool is taken from every agent that has it, for every user. The groups keep listing it, so unblocking it gives it back to them.',
      sections.map(section => h('div', {class: 'tool-section'},
        h('h3', null, section.title),
        h('div', {class: 'tools'}, section.names.filter(name => tools.has(name)).map(name => blockRow(tools.get(name)))))),
      unknownBlocked.map(name => h('div', {class: 'row unknown'},
        h('span', {class: 'tool-name'}, name),
        h('span', {class: 'chip bad'}, 'not a tool of this backend'),
        h('button', {class: 'btn small danger', onclick: () => mutate(() => setBlocked(name, false))}, 'Remove')))));
}

function blockRow(tool) {
  const blocked = isBlocked(tool.name);
  return h('label', {class: `tool${blocked ? ' blocked' : ''}`},
    h('input', {
      type: 'checkbox', checked: blocked, 'data-key': `block:${tool.name}`,
      onchange: event => mutate(() => setBlocked(tool.name, event.target.checked)),
    }),
    h('span', {class: 'tool-main'},
      h('span', {class: 'tool-name'}, tool.name),
      blocked ? h('span', {class: 'chip bad'}, 'blocked for everyone') : null,
      h('span', {class: 'tool-desc'}, tool.description, h('span', {class: 'muted'}, ` In: ${tool.agents.join(', ')}.`))));
}

// -- a group -------------------------------------------------------------------

function pageGroup(id) {
  const entry = group(id);
  return h('div', {class: 'page'},
    h('div', {class: 'page-head'},
      h('h1', {id: 'page-title'}, groupLabel(id)),
      h('div', {class: 'spacer'}),
      h('button', {class: 'btn', onclick: () => openAddGroup(id)}, 'Duplicate'),
      h('button', {class: 'btn danger', onclick: () => deleteGroup(id)}, 'Delete group')),
    h('p', {class: 'lead'}, rankText(id)),
    issuesBox(),
    card('Group', null, groupFields(id)),
    grantEditor({kind: 'group', id}));
}

function rankText(id) {
  const ids = byPriority();
  const at = ids.indexOf(id);
  const higher = ids.slice(0, at).map(groupLabel);
  const lower = ids.slice(at + 1).map(groupLabel);
  const parts = [`Rank ${at + 1} of ${ids.length}.`];
  if (lower.length) parts.push(`A member who is also in ${listText(lower, 'or')} gets this group's grant only.`);
  if (higher.length) parts.push(`A member who is also in ${listText(higher, 'or')} gets that group's grant instead.`);
  return parts.join(' ');
}

function groupFields(id) {
  const entry = group(id);
  const idError = h('span', {class: 'field-error'});
  const retitle = () => {
    const title = document.getElementById('page-title');
    if (title) title.textContent = groupLabel(id);
  };
  return h('div', {class: 'fields'},
    field('Alias', `Optional. A short name to know the group by, such as INT: the editor and the backend's log show it instead of the display name. At most ${MAX_ALIAS} characters.`,
      textInput({
        value: entry.alias, placeholder: 'e.g. INT', key: `group:${id}:alias`, trim: true, cls: 'narrow',
        onvalue: value => {
          if (value.trim() === '') delete entry.alias;
          else put(entry, 'alias', value, GROUP_ORDER);
          retitle();
        },
      })),
    field('Display name', 'Shown to the agent as the user\'s group. The group\'s name in Entra ID is a good choice.',
      textInput({
        value: entry.display_name, key: `group:${id}:name`, trim: true,
        onvalue: value => {
          entry.display_name = value;
          retitle();
        },
      })),
    field('Entra group object id', 'Azure portal › Microsoft Entra ID › Groups › the group › Object ID.',
      h('input', {
        class: 'input mono', value: id, 'data-key': `group:${id}:id`, spellcheck: 'false',
        onchange: event => {
          idError.textContent = rekeyGroup(id, event.target.value) || '';
        },
      }),
      idError),
    field('Priority', 'Higher wins when a user is in several groups. Each group needs its own.',
      textInput({
        type: 'number', value: entry.priority, key: `group:${id}:priority`, cls: 'narrow', rerender: true,
        onvalue: value => {
          entry.priority = /^-?\d+$/.test(value.trim()) ? parseInt(value, 10) : null;
        },
      })));
}

function rekeyGroup(oldId, value) {
  const id = value.trim().toLowerCase();
  if (id === oldId) return null;
  if (!GUID.test(id)) return 'Not an object id: it looks like 00000000-0000-0000-0000-000000000000.';
  if (group(id)) return `${groupLabel(id)} already has this object id.`;
  mutate(() => {
    const entries = Object.entries(S.data.groups).map(([key, entry]) => [key === oldId ? id : key, entry]);
    for (const key of Object.keys(S.data.groups)) delete S.data.groups[key];
    for (const [key, entry] of entries) S.data.groups[key] = entry;
  }, {render: false});
  S.page = {kind: 'group', id};
  updateHash();
  setTimeout(renderAll);
  return null;
}

function deleteGroup(id) {
  if (!confirm(`Delete ${groupLabel(id)}? Its members get their next group's grant, or nothing.`)) return;
  mutate(() => {
    delete S.data.groups[id];
  }, {render: false});
  go({kind: 'overview'});
}

// -- a group's grant ---------------------------------------------------------------

// Its search index and starter prompts. Its subagents and tools are granted in the
// overview table.
function grantEditor(ref) {
  const column = groupLabel(ref.id);
  return [
    indexCard(ref),
    promptsCard(ref),
    card('Subagents and tools', `Granted in the overview table, in the ${column} column.`,
      h('button', {class: 'btn small', onclick: () => showColumn(ref)}, 'Open the table')),
  ];
}

function indexCard(ref) {
  const grant = readGrant(ref);
  const tool = S.catalog.search_tool;
  return card('Search index', `The knowledge-base index ${tool} searches for these users. Empty: none, and then ${tool} cannot be granted.`,
    textInput({
      value: grant.search_index, placeholder: 'index name', key: `${refKey(ref)}:index`, trim: true,
      onvalue: value => setIndex(ref, value),
    }));
}

function promptsCard(ref) {
  const grant = readGrant(ref);
  const prompts = Array.isArray(grant.starter_prompts) ? grant.starter_prompts : [];
  const move = (from, to) => mutate(() => prompts.splice(to, 0, ...prompts.splice(from, 1)));
  return card('Starter prompts', 'The suggestion buttons on an empty chat. Each one sends its message.',
    prompts.length ? h('div', {class: 'prompts'}, prompts.map((prompt, i) => h('div', {class: 'prompt'},
      h('span', {class: 'num'}, String(i + 1)),
      h('div', {class: 'grow'},
        textInput({
          value: prompt.label, placeholder: 'Button label', key: `${refKey(ref)}:prompt:${i}:label`, trim: true,
          onvalue: value => { prompt.label = value; },
        }),
        textInput({
          value: prompt.message, placeholder: 'The message it sends', key: `${refKey(ref)}:prompt:${i}:message`,
          trim: true, multiline: true, onvalue: value => { prompt.message = value; },
        })),
      h('div', {class: 'prompt-actions'},
        h('button', {class: 'icon', title: 'Move up', disabled: i === 0, onclick: () => move(i, i - 1)}, '↑'),
        h('button', {class: 'icon', title: 'Move down', disabled: i === prompts.length - 1, onclick: () => move(i, i + 1)}, '↓'),
        h('button', {class: 'icon danger', title: 'Remove', onclick: () => mutate(() => prompts.splice(i, 1))}, '✕')))))
      : h('p', {class: 'muted small'}, 'None.'),
    h('button', {
      class: 'btn small', onclick: () => mutate(() => {
        const target = writeGrant(ref);
        if (!Array.isArray(target.starter_prompts)) put(target, 'starter_prompts', [], grantOrder(ref));
        target.starter_prompts.push({label: '', message: ''});
      }),
    }, '+ Add a prompt'));
}

// -- JSON, and files the editor cannot show ---------------------------------------

function pageJson() {
  const text = S.data !== null ? `${JSON.stringify(S.data, null, 2)}\n` : S.rawText;
  const copy = () => navigator.clipboard.writeText(text)
    .then(() => toast('Copied'), () => toast('The browser did not allow copying'));
  return h('div', {class: 'page'},
    h('div', {class: 'page-head'},
      h('h1', null, 'JSON'),
      h('div', {class: 'spacer'}),
      h('button', {class: 'btn', onclick: copy}, 'Copy')),
    h('p', {class: 'lead'}, `What Save writes to ${S.file}, unsaved changes included.`),
    issuesBox(),
    h('pre', {class: 'json'}, text));
}

function pageBroken() {
  return h('div', {class: 'page'},
    h('h1', null, 'This file is not valid JSON'),
    h('p', {class: 'note bad'}, S.parseError),
    h('p', null, `Fix ${S.file} in a text editor, or restore it with git, then reload this page.`),
    h('pre', {class: 'json'}, S.rawText));
}

function pageWrongShape() {
  return h('div', {class: 'page'},
    h('h1', null, 'The editor cannot show this file'),
    h('p', {class: 'note bad'}, 'It edits version 2 files: an object with "version": 2 and, optionally, "global" and "groups" objects. config/access-control.example.json shows one.'),
    issuesBox(),
    h('pre', {class: 'json'}, `${JSON.stringify(S.data, null, 2)}\n`));
}

// -- adding a group --------------------------------------------------------------

function openAddGroup(copyFrom = '') {
  const ids = byPriority();
  const priorities = ids.map(priorityOf).filter(Number.isFinite);
  const form = {
    alias: '',
    name: copyFrom ? `${group(copyFrom)?.display_name || groupLabel(copyFrom)} copy` : '',
    id: '',
    priority: String(priorities.length ? Math.min(...priorities) - 10 : 100),
    from: copyFrom,
  };
  const bind = (key, attrs = {}) => h('input', {
    class: `input ${attrs.cls || ''}`, value: form[key], type: attrs.type || 'text', placeholder: attrs.placeholder,
    spellcheck: 'false', oninput: event => { form[key] = event.target.value; },
  });
  const error = h('p', {class: 'note bad hidden'});
  const submit = () => {
    const problem = addGroup(form);
    if (!problem) return;
    error.textContent = problem;
    error.classList.remove('hidden');
  };
  showModal(copyFrom ? `Duplicate ${groupLabel(copyFrom)}` : 'Add a group', [
    field('Display name', 'Shown to the agent as the user\'s group. The group\'s name in Entra ID is a good choice.', bind('name')),
    field('Alias', 'Optional. A short name to know the group by, such as INT.', bind('alias', {cls: 'narrow', placeholder: 'e.g. INT'})),
    field('Entra group object id', 'Azure portal › Microsoft Entra ID › Groups › the group › Object ID.',
      bind('id', {cls: 'mono', placeholder: '00000000-0000-0000-0000-000000000000'})),
    field('Priority', 'Higher wins when a user is in several groups. Each group needs its own.', bind('priority', {type: 'number', cls: 'narrow'})),
    field('Start from', 'With nothing granted, the group gets nothing until you grant it; a copy starts from another group\'s grant.',
      h('select', {class: 'input', onchange: event => { form.from = event.target.value; }},
        h('option', {value: '', selected: !copyFrom}, 'Nothing granted'),
        ids.map(id => h('option', {value: id, selected: id === copyFrom}, `A copy of ${groupLabel(id)}'s grant`)))),
    error,
  ], [
    {label: 'Cancel', action: closeModal},
    {label: 'Add group', primary: true, action: submit},
  ]);
}

// A display name or alias another group already goes by.
const nameTaken = name => Object.values(groups()).some(entry => [entry?.display_name, entry?.alias]
  .some(other => typeof other === 'string' && other.trim().toLowerCase() === name.toLowerCase()));

function addGroup(form) {
  const name = form.name.trim();
  const alias = form.alias.trim();
  const id = form.id.trim().toLowerCase();
  const priority = form.priority.trim();
  if (!name) return 'Give the group a display name.';
  if (GUID.test(name)) return 'The display name must not look like an object id.';
  if (nameTaken(name)) return 'Another group goes by this display name.';
  if (alias && GUID.test(alias)) return 'The alias must not look like an object id.';
  if (alias.length > MAX_ALIAS) return `The alias must be at most ${MAX_ALIAS} characters.`;
  if (alias && nameTaken(alias)) return 'Another group goes by this alias.';
  if (!GUID.test(id)) return 'The object id must look like 00000000-0000-0000-0000-000000000000.';
  if (group(id)) return `${groupLabel(id)} already has this object id.`;
  if (!/^-?\d+$/.test(priority)) return 'The priority must be a whole number.';
  const value = parseInt(priority, 10);
  const clash = Object.keys(groups()).find(key => group(key)?.priority === value);
  if (clash) return `${groupLabel(clash)} already has priority ${value}.`;
  mutate(() => {
    if (!isObject(S.data.groups)) put(S.data, 'groups', {}, ROOT_ORDER);
    const created = alias ? {alias, display_name: name, priority: value} : {display_name: name, priority: value};
    const source = form.from ? group(form.from) : null;
    for (const key of GRANT_KEYS) if (source && has(source, key)) created[key] = structuredClone(source[key]);
    S.data.groups[id] = created;
  }, {render: false});
  closeModal();
  go({kind: 'group', id});
  return null;
}

// -- review and save -------------------------------------------------------------

function diffView(diff) {
  const lines = diff.split('\n');
  if (lines[lines.length - 1] === '') lines.pop();
  return h('pre', {class: 'diff'}, lines.map(line => {
    let cls = '';
    if (line.startsWith('+++') || line.startsWith('---')) cls = 'meta';
    else if (line.startsWith('@@')) cls = 'hunk';
    else if (line.startsWith('+')) cls = 'add';
    else if (line.startsWith('-')) cls = 'del';
    return h('span', {class: cls}, line);
  }));
}

async function openReview() {
  if (!isDirty()) return;
  await runCheck();
  const result = S.check || {errors: [], warnings: [], diff: ''};
  const refused = result.errors.length > 0;
  const list = [
    ...result.errors.map(issue => ({...issue, level: 'error'})),
    ...result.warnings.map(issue => ({...issue, level: 'warning'})),
  ];
  showModal(`Review and save ${S.file}`, [
    refused ? h('p', {class: 'note bad'}, `The backend would refuse this file (${plural(result.errors.length, 'error')}), so it cannot be saved yet.`) : null,
    list.length ? issueList(list, false) : null,
    S.canonical ? null : h('p', {class: 'note warn'}, 'The file on disk is laid out differently from how the editor writes it, so saving also reformats it.'),
    h('h3', null, 'Changes'),
    result.diff ? diffView(result.diff) : h('p', {class: 'muted'}, 'No changes.'),
    h('p', {class: 'muted small'}, `Saving writes ${S.file} in this checkout. The ${S.env} app reads it from its image, so it takes effect with that environment's next image deploy: commit and merge it like any other change.`),
  ], [
    {label: 'Cancel', action: closeModal},
    {label: 'Save', primary: true, disabled: refused || !result.diff, action: () => save(false)},
  ]);
}

async function save(force) {
  let loaded;
  try {
    loaded = await api('/api/save', {env: S.env, data: S.data, etag: S.etag, force});
  } catch (error) {
    if (error.status === 409) {
      showModal('The file changed on disk', [
        h('p', null, `${S.file} changed after you opened it: in another editor, by git, or from another tab.`),
        h('p', null, 'Reload it to see that version (your changes here are dropped), or overwrite it with yours.'),
      ], [
        {label: 'Cancel', action: closeModal},
        {label: 'Reload from disk', action: () => { closeModal(); loadEnv(S.env); }},
        {label: 'Overwrite it', danger: true, action: () => save(true)},
      ]);
      return;
    }
    const errors = (error.body?.errors || []).map(issue => ({...issue, level: 'error'}));
    showModal('Not saved', [h('p', {class: 'note bad'}, error.message), errors.length ? issueList(errors, false) : null],
      [{label: 'Close', action: closeModal}]);
    return;
  }
  closeModal();
  applyLoaded(loaded, {keepUndo: true});
  toast(`Saved ${S.file}`);
}

// -- modal and toast -------------------------------------------------------------

const modalOpen = () => document.getElementById('modal').childElementCount > 0;

function showModal(title, body, buttons) {
  const root = document.getElementById('modal');
  const dialog = h('div', {class: 'dialog', role: 'dialog', 'aria-modal': 'true', 'aria-label': title},
    h('h2', null, title),
    h('div', {class: 'dialog-body'}, body),
    h('div', {class: 'dialog-actions'}, buttons.map(button => h('button', {
      class: `btn${button.primary ? ' primary' : ''}${button.danger ? ' danger' : ''}`,
      disabled: button.disabled, onclick: button.action,
    }, button.label))));
  dialog.addEventListener('keydown', event => {
    if (event.key !== 'Enter' || event.target.tagName === 'TEXTAREA' || event.target.tagName === 'BUTTON') return;
    const primary = dialog.querySelector('.dialog-actions .primary:not([disabled])');
    if (primary) {
      event.preventDefault();
      primary.click();
    }
  });
  root.replaceChildren(h('div', {class: 'overlay', onmousedown: event => { if (event.target === event.currentTarget) closeModal(); }}, dialog));
  (dialog.querySelector('.dialog-body input, .dialog-body select') || dialog.querySelector('.dialog-actions .primary:not([disabled])') || dialog.querySelector('.dialog-actions .btn'))?.focus();
}

function closeModal() {
  document.getElementById('modal').replaceChildren();
}

let toastTimer = null;
function toast(text) {
  const el = document.getElementById('toast');
  el.textContent = text;
  el.classList.add('show');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.remove('show'), 2500);
}

// -- loading -------------------------------------------------------------------

function applyLoaded(loaded, {keepUndo = false} = {}) {
  S.env = loaded.env;
  S.file = loaded.file;
  S.etag = loaded.etag;
  S.canonical = loaded.canonical !== false;
  S.parseError = loaded.parse_error;
  S.rawText = loaded.text || '';
  S.data = loaded.data;
  S.baseline = loaded.data === null ? '' : JSON.stringify(loaded.data);
  S.check = null;
  if (!keepUndo) S.undo = [];
  if (S.page.kind === 'group' && !group(S.page.id)) S.page = {kind: 'overview'};
  updateHash();
  renderAll();
  if (S.data !== null) scheduleCheck(0);
}

async function loadEnv(env) {
  try {
    applyLoaded(await api(`/api/policy?env=${encodeURIComponent(env)}`));
  } catch (error) {
    toast(error.message);
    renderTop();
    if (S.data === null) document.getElementById('main').replaceChildren(h('p', {class: 'note bad'}, error.message));
  }
}

function switchEnv(env) {
  if (env === S.env) return;
  if (isDirty() && !confirm(`Discard your unsaved changes to ${S.file}?`)) {
    renderTop();
    return;
  }
  loadEnv(env);
}

function discard() {
  if (isDirty() && confirm(`Discard your unsaved changes to ${S.file}?`)) loadEnv(S.env);
}

async function start() {
  try {
    [S.envs, S.catalog] = await Promise.all([api('/api/envs'), api('/api/catalog')]);
  } catch (error) {
    document.getElementById('main').replaceChildren(h('p', {class: 'note bad'}, `The editor's server did not answer: ${error.message}`));
    return;
  }
  if (!S.envs.length) {
    document.getElementById('main').replaceChildren(h('p', {class: 'note bad'}, 'There is no config/access-control.<env>.json to edit.'));
    return;
  }
  const [env, key] = parseHash();
  if (key) S.page = pageFromKey(key);
  await loadEnv(S.envs.some(entry => entry.env === env) ? env : S.envs[0].env);
}

document.addEventListener('keydown', event => {
  const mod = event.metaKey || event.ctrlKey;
  if (event.key === 'Escape' && modalOpen()) {
    closeModal();
    return;
  }
  if (mod && event.key.toLowerCase() === 's') {
    event.preventDefault();
    if (modalOpen()) return;
    if (isDirty()) openReview();
    else toast('No changes to save');
    return;
  }
  const typing = ['INPUT', 'TEXTAREA', 'SELECT'].includes(document.activeElement?.tagName)
    && !['checkbox', 'radio'].includes(document.activeElement.type);
  if (mod && !event.shiftKey && event.key.toLowerCase() === 'z' && !typing && !modalOpen()) {
    event.preventDefault();
    undo();
  }
});

window.addEventListener('beforeunload', event => {
  if (!isDirty()) return;
  event.preventDefault();
  event.returnValue = '';
});

start();
