/* The page of a peerChat room. No framework and no build step: the server sends this file as it is.
 *
 * Two loops run while the owner is signed in:
 *   followState()     asks GET /api/state every 5 s and redraws machines, tasks, goals, files;
 *   followMessages()  keeps one long poll on GET /api/wait open and adds new lines to the chat.
 *
 * Everything that came from the server is put into the page as text, never as HTML: see h().
 */
'use strict';

const STATE_EVERY_MS = 5000;
const PAGE = 100;            // messages loaded at a time
const KEEP_MAX = 1000;       // messages kept in the page while following live; older ones reload on demand
const WAIT_S = 25;
const NAMES = { all: 'everyone', owner: 'you', room: 'the room' };
const TABS = ['machines', 'chat', 'tasks', 'goals', 'files', 'admin'];

const $ = (id) => document.getElementById(id);

// `run` counts sign-ins and sign-outs. A loop or an answer that belongs to an earlier run is dropped.
let run = 0;
let signedIn = false;
let stopRequests = new AbortController();
let state = null;            // the last answer of GET /api/state
let clockOffset = 0;         // server clock minus this browser's clock, in seconds
let fileMaxMb = Infinity;

// ---- building the page -----------------------------------------------------------------------------

/** Make an element. Strings among the children become text nodes, so HTML in them stays text. */
function h(tag, props = {}, ...children) {
  const el = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (value === null || value === undefined || value === false) continue;
    if (key.startsWith('on')) el.addEventListener(key.slice(2), value);
    else el.setAttribute(key, value === true ? '' : value);
  }
  el.append(...children.flat().filter((c) => c !== null && c !== undefined && c !== false && c !== ''));
  return el;
}

/** Show `nodes` in `box`, replacing only what changed: a redraw every 5 s must not take away the
 *  button under the mouse, the keyboard focus or a text selection. Handlers may therefore outlive
 *  many redraws, so they should hold ids, not whole records. */
function fill(box, nodes) {
  nodes.forEach((node, i) => {
    const old = box.childNodes[i];
    if (!old) box.append(node);
    else if (!old.isEqualNode(node)) old.replaceWith(node);
  });
  while (box.childNodes.length > nodes.length) box.lastChild.remove();
}

/** Fill a <select> with [value, label] pairs and keep the current choice. */
function fillSelect(select, options) {
  const chosen = select.value;
  fill(select, options.map(([value, label]) => h('option', { value }, label)));
  const next = options.some(([value]) => value === chosen) ? chosen : options[0][0];
  if (select.value !== next) select.value = next;   // setting it needlessly may close an open list
}

const opened = new Set();    // which "show more" parts are open, so that a redraw keeps them open

function more(key, label, text) {
  if (!text) return null;
  const el = h('details', { open: opened.has(key) }, h('summary', {}, label), h('div', { class: 'long' }, text));
  el.addEventListener('toggle', () => (el.open ? opened.add(key) : opened.delete(key)));
  return el;
}

function showError(box, message) {
  const line = box.querySelector('.error');
  line.textContent = message || '';
  line.hidden = !message;
}

// ---- words for times, sizes and names ----------------------------------------------------------------

const now = () => Date.now() / 1000 + clockOffset;
const timeFormat = new Intl.DateTimeFormat(undefined,
  { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' });
const localTime = (ts) => timeFormat.format(new Date(ts * 1000));
const plural = (n, word) => `${n} ${word}${n === 1 ? '' : 's'}`;
const nameOf = (name) => NAMES[name] || name;
const nameList = (names) => names.map(nameOf).join(', ');

function ago(ts) {
  const min = Math.floor(Math.max(0, now() - ts) / 60);
  if (min < 1) return 'just now';
  if (min < 60) return `${min} min ago`;
  if (min < 48 * 60) return `${Math.floor(min / 60)} h ago`;
  return `${Math.floor(min / 1440)} days ago`;
}

function size(bytes) {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 ** 2) return `${(bytes / 1024).toFixed(1)} KB`;
  if (bytes < 1024 ** 3) return `${(bytes / 1024 ** 2).toFixed(1)} MB`;
  return `${(bytes / 1024 ** 3).toFixed(1)} GB`;
}

// ---- talking to the server -----------------------------------------------------------------------------

/** status 0: no usable answer at all (server down, tunnel closed, or a proxy's own error page). */
class ApiError extends Error {
  constructor(status, message) {
    super(message);
    this.status = status;
  }
}

async function api(method, path, body, timeoutMs = 0) {
  const mine = run;
  const headers = {};
  if (method !== 'GET') headers['X-Peerchat'] = '1';   // the server refuses changes without it
  if (body !== undefined && !(body instanceof Blob)) {
    headers['Content-Type'] = 'application/json';
    body = JSON.stringify(body);
  }
  // Reads stop when the owner signs out; a long poll also stops when the network silently died.
  const stop = new AbortController();
  const abort = () => stop.abort();
  const signal = stopRequests.signal;
  if (method === 'GET') signal.addEventListener('abort', abort);
  const timer = timeoutMs ? setTimeout(abort, timeoutMs) : 0;
  let answer;
  let data;
  try {
    answer = await fetch(path, { method, headers, body, credentials: 'same-origin', signal: stop.signal });
    data = await answer.json();
  } catch (error) {
    throw new ApiError(0, 'The server did not answer. Try again in a moment.');
  } finally {
    clearTimeout(timer);
    signal.removeEventListener('abort', abort);
  }
  if (answer.ok) return data;
  if (answer.status === 401 && mine === run) showLogin();
  throw new ApiError(answer.status, data.error || `The server answered ${answer.status}.`);
}

const get = (path, timeoutMs) => api('GET', path, undefined, timeoutMs);
const post = (path, body = {}) => api('POST', path, body);
const sleep = (ms) => new Promise((done) => setTimeout(done, ms));
const backoff = (fails) => sleep(Math.min(30000, 1000 * 2 ** fails));

// Either loop can lose the connection; the line goes away when neither has.
const lost = new Set();

function setLost(who, error) {
  if (error) lost.add(who);
  else lost.delete(who);
  $('lost').hidden = lost.size === 0;
}

/** A button that changes something on the server: off while it runs, errors go to its panel. */
function action(label, work, props = {}) {
  return h('button', {
    type: 'button',
    ...props,
    onclick: async (event) => {
      const button = event.currentTarget;
      const panel = button.closest('.panel');
      button.disabled = true;
      showError(panel, '');
      try {
        await work();
      } catch (error) {
        showError(panel, error.message);
      }
      button.disabled = false;
      refresh();
    },
  }, label);
}

/** Send a form with `work(form.elements)`; show the error in the form, or empty it when it worked. */
function onSubmit(id, work) {
  const form = $(id);
  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    const button = form.querySelector('[type=submit]');
    if (button.disabled) return;
    button.disabled = true;
    showError(form, '');
    try {
      await work(form.elements);
      form.reset();
    } catch (error) {
      showError(form, error.message);
    }
    button.disabled = false;
    refresh();
  });
}

// ---- signing in and out ----------------------------------------------------------------------------------

function newRun() {
  run += 1;
  stopRequests.abort();
  stopRequests = new AbortController();
  lost.clear();
  setLost('', null);
}

/** Back to the sign-in form. What the owner was typing stays, in case the session just ran out. */
function showLogin(note = '') {
  newRun();
  signedIn = false;
  state = null;
  resetChat('');
  closeSearch();
  for (const id of ['who', 'tasks', 'goals', 'loops', 'files', 'agents', 'exec-list', 'code-box']) fill($(id), []);
  $('code-box').hidden = true;
  $('password-form').reset();
  $('app').hidden = true;
  $('login').hidden = false;
  $('login-note').textContent = note;
  $('login-note').hidden = !note;
  $('login-form').elements.password.focus();
}

function showApp() {
  newRun();
  signedIn = true;
  $('login').hidden = true;
  $('app').hidden = false;
  for (const line of $('app').querySelectorAll('.error')) line.hidden = true;   // from before the sign-out
  resetChat($('thread').value);
  showTab();
  get('/api/me').then((me) => { fileMaxMb = me.file_max_mb; }, () => {});
  followState(run);
  followMessages(run);
}

/** On opening the page: GET /api/state tells whether this browser has a session. */
async function begin() {
  for (let fails = 0; !signedIn && $('login').hidden; fails += 1) {
    try {
      applyState(await get('/api/state'));
      showApp();
    } catch (error) {
      if (error.status === 401) return;   // api() has shown the sign-in form
      setLost('start', error);
      await backoff(fails);
    }
  }
}

function setUpSession() {
  onSubmit('login-form', async (fields) => {
    await post('/api/login', { password: fields.password.value });
    applyState(await get('/api/state'));
    showApp();
  });
  $('logout').addEventListener('click', async () => {
    try {
      await post('/api/logout');
    } catch (error) {
      if (signedIn) window.alert(`Not signed out: ${error.message}`);
      return;
    }
    $('composer').reset();
    clearAttached();
    showLogin();
  });
}

// ---- tabs -------------------------------------------------------------------------------------------------

/** The tab is the part of the address after '#', so reload and the back button keep it. */
function showTab() {
  const wide = window.matchMedia('(min-width: 761px)').matches;   // the same limit as in style.css
  let tab = window.location.hash.slice(1);
  if (!TABS.includes(tab) || (wide && tab === 'machines')) tab = 'chat';
  for (const name of TABS) $(`panel-${name}`).classList.toggle('current', name === tab);
  for (const link of $('tabs').children) {
    if (link.hash === `#${tab}`) link.setAttribute('aria-current', 'page');
    else link.removeAttribute('aria-current');
  }
  if (tab === 'chat' && chat.stick) scrollDown();
  if (tab === 'admin') loadAgents();
}

const currentTab = () => TABS.find((name) => $(`panel-${name}`).classList.contains('current'));

// ---- the state every 5 seconds ------------------------------------------------------------------------------

let stateAsked = 0;

async function refresh() {
  if (!signedIn) return;
  const asked = stateAsked += 1;
  const mine = run;
  try {
    const answer = await get('/api/state', 20000);
    if (mine !== run) return;
    setLost('state', null);
    if (asked === stateAsked) applyState(answer);   // else a newer answer is on its way
    if (currentTab() === 'admin') loadAgents();
  } catch (error) {
    if (mine === run) setLost('state', error);
  }
}

async function followState(mine) {
  let fails = 0;
  while (mine === run) {
    await sleep(Math.min(30000, STATE_EVERY_MS * 2 ** fails));
    if (mine !== run) return;
    await refresh();
    fails = lost.has('state') ? fails + 1 : 0;
  }
}

function applyState(answer) {
  state = answer;
  clockOffset = state.time - Date.now() / 1000;
  document.title = state.room;
  $('room-name').textContent = state.room;
  drawForms();
  drawMachines();
  drawTasks();
  drawGoals();
  drawLoops();
  drawFiles();
}

const activeNames = () => state.who.filter((a) => a.active).map((a) => a.name);

/** Forms are never rebuilt, only the choices in them: agents, goals and threads come and go. */
function drawForms() {
  for (const picker of [toPicker, taskPicker, loopPicker]) picker.setNames(activeNames());
  const goals = state.goals.filter((g) => g.state !== 'done').map((g) => [g.id, `${g.id} ${g.title}`]);
  for (const select of document.querySelectorAll('.goal-select')) fillSelect(select, [['', 'none'], ...goals]);
  const shown = state.threads.filter((t) => t.state === 'open' || t.id === chat.thread);
  fillSelect($('thread'), [['', 'all threads'],
    ...shown.map((t) => [t.id, t.title + (t.state === 'open' ? '' : ' (closed)')])]);
  const budget = $('budget-form').elements.daily_budget;
  if (document.activeElement !== budget && !budget.dataset.edited) budget.value = state.loops.daily_budget;
  drawPreview();
}

// ---- choosing agents ------------------------------------------------------------------------------------------

/** A row of buttons to pick agents. The value is [] (nobody picked), ['all'], or names. */
class Picker {
  constructor(box, { all = '', none = '' } = {}, changed = () => {}) {
    this.box = box;
    this.extra = [[[], none], [['all'], all]].filter(([, label]) => label);
    this.changed = changed;
    this.names = [];
    this.value = [];
    this.draw();
  }

  setNames(names) {
    this.names = names;
    this.set(this.value.filter((n) => n === 'all' || names.includes(n)));   // someone may have been revoked
  }

  set(value) {
    this.value = value;
    this.draw();
    this.changed();
  }

  toggle(name) {
    const picked = this.value.filter((n) => n !== 'all');
    this.set(picked.includes(name) ? picked.filter((n) => n !== name) : [...picked, name]);
  }

  draw() {
    const button = (label, pressed, click) => {
      const el = h('button', { type: 'button', onclick: click }, label);
      el.setAttribute('aria-pressed', String(pressed));
      return el;
    };
    const buttons = this.extra.map(([value, label]) => {
      const on = value.join() === this.value.join();
      return button(label, on, () => this.set(on ? [] : value));
    });
    fill(this.box, [...buttons, ...this.names.map((name) => button(name, this.value.includes(name),
      () => this.toggle(name)))]);
  }
}

// ---- machines ---------------------------------------------------------------------------------------------------

function machineFacts(m) {
  const has = (value) => value !== undefined && value !== null;
  const facts = [
    has(m.load1) && `load ${m.load1}${has(m.cpus) ? ` on ${plural(m.cpus, 'cpu')}` : ''}`,
    has(m.mem_used_pct) && `memory ${Math.round(m.mem_used_pct)}%`,
    has(m.disk_free_gb) && `disk ${Math.round(m.disk_free_gb)} GB free`,
    has(m.temp_c) && `${Math.round(m.temp_c)} °C`,
    `reported ${ago(m.ts)}`,
  ];
  return facts.filter(Boolean).join(' · ');
}

function machineRow(a) {
  const { name } = a;
  const seen = a.state === 'away' ? (a.seen ? `, seen ${ago(a.seen)}` : ', never seen') : '';
  return h('button', {
    type: 'button',
    class: `machine ${a.state}${toPicker.value.includes(name) ? ' picked' : ''}`,
    title: a.active ? `Write to ${name}` : null,
    disabled: !a.active,
    onclick: () => {
      toPicker.set([name]);
      window.location.hash = 'chat';
      showTab();   // now, not at the hashchange event: a hidden field cannot take the focus
      $('composer').elements.text.focus();
    },
  },
  h('span', { class: 'head' },
    h('span', { class: `dot ${a.state}` }),
    h('strong', {}, name),
    h('span', { class: 'state' }, a.state + seen),
    a.unread > 0 && h('span', { class: 'count' }, `${a.unread} unread`)),
  a.status && h('span', { class: 'line' }, a.status, ' ',
    h('span', { class: 'facts' }, a.status_ts ? ago(a.status_ts) : '')),
  a.machine && a.machine.busy && h('span', { class: 'line' }, `busy: ${a.machine.busy}`),
  a.machine && h('span', { class: 'facts' }, machineFacts(a.machine)));
}

function drawMachines() {
  if (!state) return;
  fill($('who'), state.who.length ? state.who.map(machineRow)
    : [h('p', { class: 'hint' }, 'No machine has joined yet. The Admin tab makes a join code.')]);
}

// ---- chat: showing messages ----------------------------------------------------------------------------------------

const chat = {
  thread: '',          // the picked thread; '' = all
  shown: new Map(),    // message number -> its element, for the messages on the page
  cursor: null,        // the newest number seen by the long poll, in any thread
  view: 0,             // counts thread changes, so that a slow answer for the old thread is dropped
  mustLoad: true,      // the newest page of this thread is still to be loaded
  stick: true,         // the reader is at the bottom: follow new lines
};

function fileLink(f) {
  return h('a', { href: `/api/file/${encodeURIComponent(f.id)}`, download: true }, f.name);
}

function messageRow(m) {
  const classes = ['msg', m.kind === 'msg' ? '' : m.kind, m.from === 'owner' ? 'mine' : '',
    m.to.includes('owner') ? 'for-owner' : ''].filter(Boolean).join(' ');
  return h('article', { class: classes, 'data-n': m.n },
    h('div', { class: 'meta' },
      h('span', { class: 'from' }, nameOf(m.from)),
      m.to.length > 0 && h('span', { class: 'to' }, `to ${nameList(m.to)}`),
      m.thread !== 'main' && h('span', { class: 'thread' }, `in ${m.thread}`),
      m.kind === 'tick' && h('span', {}, 'timed prompt'),
      m.held && h('span', { class: 'held', title: 'Agents had answered each other too many times in a row without you' }, 'woke nobody'),
      h('time', { title: m.time }, localTime(m.ts)),
      h('span', { class: 'n' }, `#${m.n}`)),
    m.text && h('div', { class: 'text' }, m.text),
    m.files && h('div', { class: 'msg-files' },
      m.files.map((f) => h('span', {}, fileLink(f), ` (${size(f.size)})`))));
}

/** Put messages in their place by number. Each number is shown once, however often it arrives:
 *  the page loaded from the log and the long poll may overlap. */
function addMessages(messages) {
  const box = $('messages');
  for (const m of messages) {
    if (chat.shown.has(m.n) || (chat.thread && m.thread !== chat.thread)) continue;
    const row = messageRow(m);
    let before = box.lastElementChild;
    while (before && Number(before.dataset.n) > m.n) before = before.previousElementSibling;
    if (before) before.after(row);
    else box.prepend(row);
    chat.shown.set(m.n, row);
  }
  $('log-empty').hidden = chat.mustLoad || chat.shown.size > 0;
}

function scrollDown() {
  const log = $('log');
  log.scrollTop = log.scrollHeight;
  chat.stick = true;
  $('jump').hidden = true;
}

/** New lines at the end: follow them only if the reader was at the bottom. */
function addLive(messages) {
  const before = chat.shown.size;
  addMessages(messages);
  if (chat.shown.size === before) return;
  if (!chat.stick) {
    $('jump').hidden = false;
    return;
  }
  while (chat.shown.size > KEEP_MAX) {   // a page left open for weeks must not grow without end
    const first = $('messages').firstElementChild;
    chat.shown.delete(Number(first.dataset.n));
    first.remove();
    $('older').hidden = false;
  }
  scrollDown();
}

function resetChat(thread) {
  Object.assign(chat, { thread, cursor: null, view: chat.view + 1, mustLoad: true, stick: true });
  chat.shown.clear();
  fill($('messages'), []);
  for (const id of ['older', 'jump', 'log-empty']) $(id).hidden = true;
}

function logPath(before) {
  const query = new URLSearchParams({ limit: PAGE });
  if (chat.thread) query.set('thread', chat.thread);
  if (before) query.set('before', before);
  return `/api/log?${query}`;
}

async function loadNewest() {
  const { view } = chat;
  const answer = await get(logPath(), 20000);
  if (view !== chat.view) return;
  chat.mustLoad = false;
  if (chat.cursor === null) chat.cursor = answer.last;
  $('older').hidden = answer.messages.length < PAGE;
  addMessages(answer.messages);
  scrollDown();
}

async function loadOlder() {
  const { view } = chat;
  const button = $('older');
  button.disabled = true;
  try {
    const answer = await get(logPath(Math.min(...chat.shown.keys())), 20000);
    if (view !== chat.view) return;
    const log = $('log');
    const fromEnd = log.scrollHeight - log.scrollTop;   // keep the line being read where it is
    addMessages(answer.messages);
    button.hidden = answer.messages.length < PAGE;
    log.scrollTop = log.scrollHeight - fromEnd;
  } catch (error) {
    showError($('composer'), error.message);
  } finally {
    button.disabled = false;
  }
}

/** The long poll. It asks for every thread and filters here, so that changing the thread neither
 *  waits for the open request nor misses a line. */
async function followMessages(mine) {
  let fails = 0;
  while (mine === run) {
    try {
      if (chat.mustLoad) await loadNewest();
      if (mine !== run) return;
      if (chat.cursor !== null) {
        const started = Date.now();
        const answer = await get(`/api/wait?after=${chat.cursor}&timeout=${WAIT_S}`, (WAIT_S + 15) * 1000);
        if (mine !== run) return;
        if (answer.last < chat.cursor) {   // the server's history is shorter than ours: it was replaced
          resetChat(chat.thread);
        } else {
          chat.cursor = answer.after;
          addLive(answer.messages);
          if (answer.messages.length) refresh();   // a note or a line often means tasks or unread changed
          // A server that is stopping answers at once: do not ask it in a tight loop.
          else if (Date.now() - started < 1000) await sleep(1000);
        }
      }
      setLost('messages', null);
      fails = 0;
    } catch (error) {
      if (mine !== run) return;
      setLost('messages', error);
      await backoff(fails);
      fails += 1;
    }
  }
}

function pickThread(id) {
  const { cursor } = chat;
  resetChat(id);
  chat.cursor = cursor;   // the long poll goes on where it is
  closeSearch();
  drawPreview();
  loadNewest().catch((error) => {
    if (error.status !== 401) showError($('composer'), `This thread did not load: ${error.message}`);
  });
}

// ---- chat: search -------------------------------------------------------------------------------------------------

let searchAsked = 0;

async function search(query) {
  const asked = searchAsked += 1;
  $('live-view').hidden = true;
  $('results-view').hidden = false;
  $('results-title').textContent = 'Searching';
  fill($('results'), []);
  let title;
  let rows = [];
  try {
    const { messages } = await get(`/api/search?${new URLSearchParams({ q: query, limit: PAGE })}`, 20000);
    title = `${messages.length === PAGE ? `The newest ${PAGE} lines` : plural(messages.length, 'line')} `
      + `for "${query}", newest first`;
    rows = messages.map(messageRow);
  } catch (error) {
    title = error.message;
  }
  if (asked !== searchAsked) return;
  $('results-title').textContent = title;
  fill($('results'), rows);
}

function closeSearch() {
  searchAsked += 1;   // drop an answer that is still on its way
  $('results-view').hidden = true;
  $('live-view').hidden = false;
  $('search-form').reset();
  fill($('results'), []);
  if (chat.stick) scrollDown();
}

// ---- chat: writing ---------------------------------------------------------------------------------------------------

let attached = [];       // {name, size, id once uploaded, error}
let lastTry = null;      // {body, key} of a send that failed, see send()

/** The names an "@name" in the text addresses: the same rule as `mentions` in the server's room.py. */
function mentions(text) {
  const known = [...state.who.map((a) => a.name), 'all', 'owner'];
  const plain = text.replace(/```[\s\S]*?```|`[^`\n]*`/g, ' ');   // names in quoted code do not count
  const found = plain.matchAll(/(?:^|[^\p{L}\p{N}_.@/])@([A-Za-z][A-Za-z0-9-]{0,23})(?![\p{L}\p{N}_@])/gu);
  return [...found].map((m) => m[1].toLowerCase()).filter((name) => known.includes(name));
}

function drawPreview() {
  if (!state) return;
  const to = [...new Set([...toPicker.value, ...mentions($('composer').elements.text.value)])];
  const active = activeNames();
  const wakes = to.includes('all') ? active : active.filter((name) => to.includes(name));
  const who = to.includes('all') ? 'everyone' : nameList(to);
  const effect = wakes.length ? `Wakes ${to.includes('all') ? plural(wakes.length, 'agent') : nameList(wakes)}.`
    : 'Wakes nobody. Pick an agent above or write @name.';
  $('preview').textContent = `To ${who || 'nobody (room talk)'}, thread ${chat.thread || 'main'}. ${effect}`;
}

function drawAttached() {
  fill($('attached'), attached.map((item) => h('span', {},
    `${item.name} (${size(item.size)})`,
    item.error ? h('span', { class: 'error' }, ` ${item.error}`) : item.id ? '' : ' uploading',
    ' ',
    h('button', { type: 'button', 'aria-label': `Remove ${item.name}`, onclick: () => removeAttached(item) }, 'Remove'))));
}

function removeAttached(item) {
  attached = attached.filter((other) => other !== item);
  drawAttached();
  if (item.id) post('/api/file/delete', { id: item.id }).catch(() => {});   // no message carries it
}

function clearAttached() {
  attached = [];
  drawAttached();
}

async function attach(file) {
  const item = { name: file.name, size: file.size, id: null, error: '' };
  attached.push(item);
  drawAttached();
  try {
    // Checked here because the server closes the connection on a too large upload, and the browser
    // then reports a lost connection instead of the server's reason.
    if (file.size > fileMaxMb * 1024 ** 2) throw new Error(`is too large: at most ${fileMaxMb} MB`);
    if (file.size === 0) throw new Error('is empty');
    const answer = await api('PUT', `/api/file?name=${encodeURIComponent(file.name)}`, file);
    item.id = answer.file.id;
    if (!attached.includes(item)) removeAttached(item);   // removed while it was uploading
  } catch (error) {
    item.error = error.message;
  }
  drawAttached();
}

/** A random key per message. When a send fails half-way, the same message is sent again with the
 *  same key, and the server stores it once. (crypto.randomUUID does not exist on plain http pages.) */
function keyFor(body) {
  if (!lastTry || lastTry.body !== body) {
    const bytes = crypto.getRandomValues(new Uint8Array(12));
    lastTry = { body, key: Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('') };
  }
  return lastTry.key;
}

async function send() {
  const form = $('composer');
  const box = form.elements.text;
  const button = form.querySelector('[type=submit]');
  const text = box.value;
  if (button.disabled || (!text.trim() && !attached.length)) return;
  const waiting = attached.find((item) => !item.id);
  if (waiting) {
    showError(form, waiting.error ? `Remove ${waiting.name} first: it was not uploaded.`
      : `${waiting.name} is still uploading.`);
    return;
  }
  const files = attached;
  const body = { text, thread: chat.thread || 'main' };
  if (toPicker.value.length) body.to = toPicker.value;
  if (files.length) body.files = files.map((item) => item.id);
  body.key = keyFor(JSON.stringify(body));
  button.disabled = true;
  showError(form, '');
  try {
    await post('/api/say', body);   // the line itself comes back through the long poll
    lastTry = null;
    if (box.value === text) box.value = '';   // else: the next message is already being typed
    attached = attached.filter((item) => !files.includes(item));
    drawAttached();
    closeSearch();
    scrollDown();
  } catch (error) {
    showError(form, error.message);
  }
  button.disabled = false;
  drawPreview();
}

function setUpChat() {
  const log = $('log');
  log.addEventListener('scroll', () => {
    if (!log.clientHeight) return;   // hidden, so its numbers mean nothing
    chat.stick = log.scrollHeight - log.scrollTop - log.clientHeight < 40;
    if (chat.stick) $('jump').hidden = true;
  });
  // The log also changes height: a tab opens, a phone's keyboard comes up, the composer grows.
  if ('ResizeObserver' in window) new ResizeObserver(() => { if (chat.stick) scrollDown(); }).observe(log);
  $('older').addEventListener('click', loadOlder);
  $('jump').addEventListener('click', scrollDown);
  $('thread').addEventListener('change', (event) => pickThread(event.target.value));

  const form = $('composer');
  form.addEventListener('submit', (event) => { event.preventDefault(); send(); });
  form.elements.text.addEventListener('input', drawPreview);
  form.elements.text.addEventListener('keydown', (event) => {
    // isComposing: Enter is choosing a word in an input method, not sending.
    if (event.key !== 'Enter' || event.shiftKey || event.isComposing) return;
    event.preventDefault();
    send();
  });
  $('attach').addEventListener('change', (event) => {
    for (const file of event.target.files) attach(file);
    event.target.value = '';   // so that the same file can be picked again
  });

  $('search-form').addEventListener('submit', (event) => {
    event.preventDefault();
    const query = event.target.elements.q.value.trim();
    if (query) search(query);
    else closeSearch();
  });
  $('results-close').addEventListener('click', closeSearch);

  const threadForm = $('thread-form');
  $('new-thread-open').addEventListener('click', () => {
    threadForm.hidden = false;
    threadForm.elements.title.focus();
  });
  $('new-thread-cancel').addEventListener('click', () => { threadForm.hidden = true; });
  onSubmit('thread-form', async (fields) => {
    const { thread } = await post('/api/thread', { title: fields.title.value });
    threadForm.hidden = true;
    state.threads.push(thread);   // so that it can be picked before the next refresh
    pickThread(thread.id);
    drawForms();
    $('thread').value = thread.id;
  });
}

// ---- tasks --------------------------------------------------------------------------------------------------------------

function goalLabel(id) {
  const goal = state.goals.find((g) => g.id === id);
  return goal ? `goal ${id} ${goal.title}` : `goal ${id}`;
}

function leaseWords(t) {
  if (t.state === 'claimed' && t.expired) return h('span', { class: 'warn' }, `${t.holder}, claim ran out`);
  if (t.state === 'claimed') return `held by ${t.holder}, ${Math.ceil((t.lease_until - now()) / 60)} min left`;
  if (t.state === 'blocked') return `held by ${t.holder}`;
  if (t.state === 'done') return `done${t.done_by ? ` by ${nameOf(t.done_by)}` : ''}${t.done_ts ? ` ${ago(t.done_ts)}` : ''}`;
  return '';
}

function taskCard(t) {
  const { id } = t;
  const held = t.state === 'claimed' || t.state === 'blocked';
  const [firstLine, ...rest] = (t.state === 'done' ? t.result || '' : '').split('\n');
  const about = [leaseWords(t), `for ${t.for.length ? t.for.join(', ') : 'anyone'}`, t.goal && goalLabel(t.goal)]
    .filter(Boolean).flatMap((part, i) => (i ? [' · ', part] : [part]));
  return h('div', { class: 'card', 'data-id': id },
    h('div', {}, h('span', { class: 'id' }, id), h('span', { class: 'title' }, t.title)),
    h('div', { class: 'about' }, about),
    t.waiting_on && h('div', {}, `waiting on: ${t.waiting_on}`),
    firstLine && h('div', {}, `result: ${firstLine}`),
    rest.length > 0 && more(`result ${id}`, 'whole result', t.result),
    more(`brief ${id}`, 'brief', t.brief),
    h('div', { class: 'bar' },
      held && action('Release', () => post('/api/task/release', { id })),
      t.state !== 'done' && action('Mark done', async () => {
        const result = window.prompt(`Result of ${id} (may stay empty)`, '');
        if (result !== null) await post('/api/task/done', { id, result });
      }),
      t.state === 'done' && action('Reopen', () => post('/api/task/reopen', { id })),
      action('Delete', async () => {
        if (window.confirm(`Delete ${id}? This cannot be undone.`)) await post('/api/task/delete', { id });
      })));
}

function drawTasks() {
  const groups = ['open', 'claimed', 'blocked', 'done'].map((name) => {
    const tasks = state.tasks.filter((t) => t.state === name);
    if (name === 'done') tasks.sort((a, b) => (b.done_ts || 0) - (a.done_ts || 0));
    const box = h('div', { 'data-state': name });
    return { name, tasks, box };
  });
  // The four boxes are made once and then only filled, so that one changed task redraws one card.
  if (!$('tasks').children.length) $('tasks').append(...groups.map((g) => g.box));
  groups.forEach(({ name, tasks }, i) => fill($('tasks').children[i], [
    h('h2', {}, `${name[0].toUpperCase()}${name.slice(1)} (${tasks.length})`),
    ...(tasks.length ? tasks.map(taskCard) : [h('p', { class: 'hint' }, 'none')]),
  ]));
}

// ---- goals and timed prompts ------------------------------------------------------------------------------------------------

function goalCard(g) {
  const { id } = g;
  const setTo = (next, summary) => post('/api/goal/state', { id, state: next, summary });
  const counts = Object.entries(g.tasks).filter(([, n]) => n).map(([word, n]) => `${n} ${word}`).join(', ');
  return h('div', { class: 'card', 'data-id': id },
    h('div', {}, h('span', { class: 'id' }, id), h('span', { class: 'title' }, g.title)),
    h('div', { class: 'about' }, `${g.state} · tasks: ${counts || 'none'}`,
      g.loops.length > 0 && ` · timed prompts: ${g.loops.join(', ')}`),
    g.summary && h('div', { class: 'long' }, g.summary),
    more(`brief ${id}`, 'brief', g.brief),
    h('div', { class: 'bar' },
      g.state === 'open' && action('Pause', () => setTo('paused')),
      g.state !== 'open' && action('Resume', () => setTo('open')),
      g.state !== 'done' && action('Finish', async () => {
        const summary = window.prompt(`Summary of ${id} (may stay empty)`, '');
        if (summary !== null) await setTo('done', summary);
      })));
}

function drawGoals() {
  const order = { open: 0, paused: 1, done: 2 };
  const goals = [...state.goals].sort((a, b) => order[a.state] - order[b.state] || a.num - b.num);
  fill($('goals'), goals.length ? goals.map(goalCard) : [h('p', { class: 'hint' }, 'none')]);
}

function loopCard(loop) {
  const { id } = loop;
  const about = [
    `every ${loop.every_min} min to ${nameList(loop.to)}`,
    loop.when,
    loop.until && `until ${localTime(loop.until)}`,
    loop.max_runs === null ? `sent ${plural(loop.runs, 'time')}` : `sent ${loop.runs} of ${loop.max_runs}`,
    `by ${nameOf(loop.by)}`,
    loop.goal && goalLabel(loop.goal),
  ].filter(Boolean).join(' · ');
  return h('div', { class: 'card', 'data-id': id },
    h('div', {}, h('span', { class: 'id' }, id),
      loop.quiet ? h('span', { class: 'warn' }, `sends nothing: ${loop.quiet}`) : 'running'),
    h('div', { class: 'long' }, loop.prompt),
    h('div', { class: 'about' }, about),
    h('div', { class: 'bar' },
      action(loop.paused ? 'Resume' : 'Pause', () => post('/api/loop/update', { id, paused: !loop.paused })),
      action('Delete', async () => {
        if (window.confirm(`Delete ${id}?`)) await post('/api/loop/delete', { id });
      })));
}

function drawLoops() {
  const { paused, daily_budget: budget, sent_today: sent, loops } = state.loops;
  const counts = Object.entries(sent).map(([name, n]) => `${name} ${n}`).join(', ');
  fill($('loop-line'), [
    h('strong', {}, paused ? 'All paused' : 'On'),
    h('span', {}, `daily budget ${budget} per agent · sent today (UTC): ${counts || 'none'}`),
    action(paused ? 'Resume all' : 'Pause all', () => post('/api/loops/settings', { paused: !paused })),
  ]);
  fill($('loops'), loops.length ? loops.map(loopCard) : [h('p', { class: 'hint' }, 'none')]);
}

/** The body of POST /api/loop from the form's fields. */
function loopBody(fields) {
  if (!loopPicker.value.length) throw new Error('Pick at least one agent, or all agents.');
  const body = {
    prompt: fields.prompt.value,
    to: loopPicker.value,
    every_min: Number(fields.every_min.value),
    when: fields.when.value === 'idle' ? `idle>=${fields.idle.value}` : fields.when.value,
  };
  if (fields.hours.value) body.until = now() + Number(fields.hours.value) * 3600;
  if (fields.max_runs.value) body.max_runs = Number(fields.max_runs.value);
  if (fields.goal.value) body.goal = fields.goal.value;
  return body;
}

function setUpWork() {
  onSubmit('task-form', async (fields) => {
    await post('/api/task', {
      title: fields.title.value, brief: fields.brief.value, for: taskPicker.value, goal: fields.goal.value || null,
    });
    taskPicker.set([]);
  });
  onSubmit('goal-form', (fields) => post('/api/goal', { title: fields.title.value, brief: fields.brief.value }));
  onSubmit('loop-form', async (fields) => {
    await post('/api/loop', loopBody(fields));
    loopPicker.set([]);
  });
  const loopForm = $('loop-form');
  const showIdle = () => { $('idle-field').hidden = loopForm.elements.when.value !== 'idle'; };
  loopForm.elements.when.addEventListener('change', showIdle);
  loopForm.addEventListener('reset', () => setTimeout(showIdle));   // the fields change after the event

  const budget = $('budget-form').elements.daily_budget;
  budget.addEventListener('input', () => { budget.dataset.edited = '1'; });
  onSubmit('budget-form', async () => {
    const answer = await post('/api/loops/settings', { daily_budget: Number(budget.value) });
    delete budget.dataset.edited;
    budget.defaultValue = answer.daily_budget;   // what the form's reset shows
  });
}

// ---- files --------------------------------------------------------------------------------------------------------------------

function drawFiles() {
  fill($('files'), state.files.length ? state.files.map((f) => h('div', { class: 'card', 'data-id': f.id },
    h('div', {}, fileLink(f)),
    h('div', { class: 'about' }, `${size(f.size)} · from ${nameOf(f.by)} · ${localTime(f.ts)}`),
    h('div', { class: 'bar' }, action('Delete', async () => {
      if (window.confirm(`Delete ${f.name}? Links to it in messages stop working.`)) {
        await post('/api/file/delete', { id: f.id });
      }
    })))) : [h('p', { class: 'hint' }, 'none')]);
}

// ---- admin --------------------------------------------------------------------------------------------------------------------

async function loadAgents() {
  if (!signedIn) return;
  const mine = run;
  try {
    const { agents } = await get('/api/agents', 20000);
    if (mine === run) drawAgents(agents);
  } catch (error) {
    if (mine === run && error.status) showError($('panel-admin'), error.message);
  }
}

function drawAgents(agents) {
  fill($('agents'), agents.length ? agents.map(({ name, active, joined, renewed, revoked }) => h('div',
    { class: 'card', 'data-id': name },
    h('div', {}, h('span', { class: 'title' }, name), ' ',
      active ? 'active' : h('span', { class: 'warn' }, `revoked ${ago(revoked)}`)),
    h('div', { class: 'about' }, `joined ${localTime(joined)}`,
      renewed && ` · joined again ${localTime(renewed)}`),
    h('div', { class: 'bar' },
      action('New code for this name', () => makeCode(name)),
      active && action('Revoke', async () => {
        const question = `Revoke ${name}? Its token stops working at once. A new code lets it join again.`;
        if (window.confirm(question)) await post('/api/revoke', { name });
      })))) : [h('p', { class: 'hint' }, 'none')]);
  const machines = state ? state.who.filter((a) => a.active && a.machine) : [];
  fill($('exec-list'), machines.length ? machines.map((a) => h('div', {},
    `${a.name}: remote commands ${a.machine.exec ? 'ON' : 'off'}`))
    : [h('p', { class: 'hint' }, 'No machine has reported yet.')]);
}

async function makeCode(name) {
  const made = await post('/api/code', name ? { name } : {});
  const line = `./join.sh ${window.location.origin}${made.name ? ` --name ${made.name}` : ''} --code ${made.code}`;
  fill($('code-box'), [
    h('p', {}, 'Join code ', h('strong', {}, made.code), `. It works once, for ${plural(made.minutes, 'minute')}`,
      ` (until ${localTime(made.expires)})${made.name ? `, only for the name ${made.name}` : ''}.`),
    h('code', { class: 'line' }, line),
    !made.name && h('p', { class: 'hint' }, 'It asks for the new machine\'s name. To give it in advance add, '
      + 'for example, --name garage.'),
    h('p', { class: 'hint' }, 'If you opened this page through a tunnel, the other machine must use the '
      + 'server\'s real address instead of ', window.location.origin, '.'),
  ].filter(Boolean));
  $('code-box').hidden = false;
  $('code-box').scrollIntoView({ block: 'nearest' });
}

function setUpAdmin() {
  $('make-code').replaceWith(action('Make a join code', () => makeCode(''), { id: 'make-code', class: 'primary' }));
  onSubmit('password-form', async (fields) => {
    if (fields.new.value !== fields.again.value) throw new Error('The two new passwords differ.');
    await post('/api/password', { old: fields.old.value, new: fields.new.value });
    showLogin('Password changed. Sign in with the new one.');
  });
}

// ---- start --------------------------------------------------------------------------------------------------------------------

const toPicker = new Picker($('to'), { none: 'nobody (room talk)', all: 'everyone' },
  () => { drawPreview(); drawMachines(); });
const taskPicker = new Picker($('task-for'), { none: 'anyone' });
const loopPicker = new Picker($('loop-to'), { all: 'all agents' });

setUpSession();
setUpChat();
setUpWork();
setUpAdmin();
window.addEventListener('hashchange', showTab);
window.matchMedia('(min-width: 761px)').addEventListener('change', showTab);
begin();
