'use strict';
const $ = id => document.getElementById(id);
// Text always goes in as text, never as HTML: commit titles and logs come from strangers.
const el = (tag, props = {}, ...kids) => { const n = Object.assign(document.createElement(tag), props); n.append(...kids.filter(k => k != null)); return n; };
const svgEl = (tag, attrs) => { const n = document.createElementNS('http://www.w3.org/2000/svg', tag); for (const k in attrs) n.setAttribute(k, attrs[k]); return n; };
const pct = v => Math.round(v * 100) + '%';
const bar = v => { const i = el('i'); i.style.width = pct(Math.min(1, v)); return el('div', { className: 'track' }, i); };
const link = (text, href) => el('a', { textContent: text, href, target: '_blank', rel: 'noopener noreferrer' });
let setup = {};

async function request(url, options = {}) {
  let reply;
  try { reply = await fetch(url, options); } catch { throw new Error('Verdict could not be reached. Check your connection and try again.'); }
  const data = await reply.json().catch(() => ({}));
  if (!reply.ok) throw Object.assign(new Error(typeof data.detail === 'string' ? data.detail : 'Something went wrong. Try again.'), { status: reply.status });
  return data;
}
const post = (url, body) => request(url, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
let toastTimer;
function toast(text) { $('toast').textContent = text; $('toast').hidden = false; clearTimeout(toastTimer); toastTimer = setTimeout(() => $('toast').hidden = true, 4000); }

function route() {
  const tab = location.hash === '#lab' ? 'lab' : 'repos';
  for (const id of ['repos', 'lab']) $(id).hidden = id !== tab;
  for (const a of document.querySelectorAll('[data-tab]')) a.dataset.tab === tab ? a.setAttribute('aria-current', 'page') : a.removeAttribute('aria-current');
  scrollTo(0, 0);
}
addEventListener('hashchange', route);

/* ---------- Your repositories ---------- */
const NAME = /^[A-Za-z0-9-]{1,39}\/[A-Za-z0-9._-]{1,100}$/, LIMIT = 25;
const load = (key, fallback) => { try { return JSON.parse(localStorage.getItem(key)) ?? fallback; } catch { return fallback; } };
let repos = load('verdict.repos', []).filter(r => NAME.test(r)), alerts = load('verdict.alerts', false);
const reports = new Map(), cards = new Map();
let checkedAt = 0, checking = false;
const queue = [];
const token = () => sessionStorage.getItem('verdict.token');
const github = path => request('/api/github/' + path, token() ? { headers: { 'X-GitHub-Token': token() } } : {});
// GitHub allows 60 requests an hour without a token and 5,000 with one, so pace checks to fit.
const interval = () => 1000 * (token() || setup.github_token ? Math.max(60, repos.length * 6) : Math.max(300, repos.length * 240));
const save = () => localStorage.setItem('verdict.repos', JSON.stringify(repos));

function ago(iso) {
  const s = (Date.now() - new Date(iso)) / 1000;
  for (const [unit, size] of [['day', 86400], ['hour', 3600], ['minute', 60]]) { const n = Math.floor(s / size); if (n >= 1) return `${n} ${unit}${n > 1 ? 's' : ''} ago`; }
  return 'just now';
}
const RULING = { proven: 'Cause proven', likely: 'Likely cause', narrowed: 'Suspects narrowed down', not_code: 'Not caused by code', unknown: 'Cause unknown' };

function diagnosis(d) {
  const facts = el('dl'), fact = (name, ...value) => facts.append(el('dt', { textContent: name }), el('dd', {}, ...value));
  if (d.failing_step) fact('What fails', d.failing_step);
  fact('Failing since', `${ago(d.failing_since)} (${d.failed_runs} failed run${d.failed_runs > 1 ? 's' : ''})`);
  if (d.suspects.length) fact(d.total_suspects > 1 ? 'Suspects' : 'The commit', el('ul', {}, ...d.suspects.map(c => el('li', {}, link(c.title, c.url), ` by ${c.author}`))),
    d.total_suspects > d.suspects.length ? `and ${d.total_suspects - d.suspects.length} more` : null);
  if (d.files.length) fact('Files changed', el('span', { className: 'mono', textContent: d.files.slice(0, 6).join(', ') + (d.files.length > 6 ? '…' : '') }));
  if (d.suspects.length) {
    fact('Fails repeatedly', d.checks.failed_again ? 'Yes' : 'Not confirmed yet');
    if (d.total_suspects === 1) fact('Works without it', d.checks.last_good_still_passes ? 'Yes, re-run since and still passes' : 'It did before. Not re-run since.');
  }
  const links = el('p', { className: 'hint' });
  if (d.compare_url) links.append(link('See the code changes', d.compare_url));
  if (d.retest_url && ['likely', 'narrowed'].includes(d.ruling)) links.append(links.childNodes.length ? ' · ' : '', link('Open the last good run', d.retest_url));
  return el('div', { className: 'diagnosis' }, el('span', { className: 'pill ' + d.ruling, textContent: RULING[d.ruling] }), el('h3', { textContent: d.summary }), facts,
    el('div', { className: 'next' }, el('p', {}, el('b', { textContent: 'What to do next: ' }), d.next_step), links));
}

function card(name) {
  const { report, error } = reports.get(name) ?? {};
  const state = error ? 'unknown' : report?.state;
  const label = error ? 'Could not check' : !report ? 'Checking…' : { failing: 'Something is failing', passing: 'All passing', unknown: 'No results yet' }[state];
  const remove = el('button', { className: 'remove', textContent: 'Remove', ariaLabel: `Stop watching ${name}`, onclick: () => { repos = repos.filter(r => r !== name); reports.delete(name); save(); render(); } });
  const node = el('article', { className: 'card' }, el('div', { className: 'row' }, el('div', { className: 'title' }, el('h2', {}, link(name, 'https://github.com/' + name)), el('span', { className: 'pill ' + (state ?? ''), textContent: label })), remove));
  if (error) node.append(el('p', { className: 'notice', textContent: error }));
  if (report && !report.workflows.length) node.append(el('p', { className: 'hint', textContent: `No GitHub Actions runs on the ${report.branch} branch yet. Verdict needs at least one workflow to watch.` }));
  const row = w => {
    const good = w.history.filter(Boolean).length;
    const runs = el('div', { className: 'runs', role: 'img', ariaLabel: `Last ${w.history.length} results: ${good} passed, ${w.history.length - good} failed`, title: 'Recent results, newest on the right. Tall red bars failed.' }, ...w.history.map(ok => el('i', { className: ok ? '' : 'bad' })));
    return el('div', { className: 'flow' }, el('span', {}, link(w.name, w.url), w.state === 'failing' ? el('b', { textContent: '  Failing' }) : null), runs, el('span', { className: 'when', textContent: w.running ? 'Running now' : w.finished_at ? ago(w.finished_at) : 'No result' }));
  };
  if (report) {
    const failing = report.workflows.filter(w => w.state === 'failing'), rest = report.workflows.filter(w => w.state !== 'failing');
    for (const w of failing) node.append(row(w), w.diagnosis ? diagnosis(w.diagnosis) : '');
    if (rest.length > 4) node.append(el('details', {}, el('summary', { textContent: `${rest.length} other workflows` }), ...rest.map(row)));
    else node.append(...rest.map(row));
  }
  return node;
}

function render() {
  $('watching').hidden = !repos.length; $('first-time').hidden = !!repos.length;
  const rank = r => ({ failing: 0, unknown: 1, passing: 2 }[reports.get(r)?.report?.state] ?? 1);
  const nodes = [...repos].sort((a, b) => rank(a) - rank(b) || a.localeCompare(b)).map(name => {
    // Redraw a card only when its content changed, so open sections and focus survive a refresh.
    const key = JSON.stringify(reports.get(name) ?? null) + Math.floor(Date.now() / 60000), old = cards.get(name);
    if (old?.key === key) return old.node;
    const node = card(name), open = old?.node.querySelector('details')?.open;
    if (open && node.querySelector('details')) node.querySelector('details').open = true;
    cards.set(name, { key, node }); return node;
  });
  const current = [...$('cards').children];
  if (current.length !== nodes.length || nodes.some((n, i) => n !== current[i])) $('cards').replaceChildren(...nodes);
  const failing = repos.filter(r => reports.get(r)?.report?.state === 'failing').length;
  document.title = (failing ? `(${failing}) ` : '') + 'Verdict: find the change that broke it';
  const minutes = Math.ceil(interval() / 60000), every = minutes === 1 ? 'every minute' : `every ${minutes} minutes`;
  $('summary').textContent = checking ? 'Checking GitHub…' : checkedAt ? `${failing ? `${failing} of ${repos.length} need attention` : `Watching ${repos.length}, nothing failing`}. Updates ${every}.` : '';
  $('notify').setAttribute('aria-pressed', alerts); $('notify').textContent = alerts ? 'Alerts on' : 'Alert me';
}

async function check(names = repos) {
  // One shared queue: names added during a check join it instead of being skipped.
  for (const name of names) if (!queue.includes(name)) queue.push(name);
  if (checking || !queue.length) return;
  checking = true; $('refresh').disabled = true; render();
  const worker = async () => { for (let name; (name = queue.shift());) {
    const before = reports.get(name)?.report?.state;
    try {
      const report = await github('check?repository=' + encodeURIComponent(name));
      if (!repos.includes(name)) continue;
      reports.set(name, { report });
      if (before && before !== report.state && ['failing', 'passing'].includes(report.state)) announce(name, report);
    } catch (e) {
      // Keep the last good answer through a brief problem.
      if (!reports.get(name)?.report || [401, 404].includes(e.status)) reports.set(name, { error: e.message }); else toast(e.message);
    }
    render();
  } };
  await Promise.all([worker(), worker(), worker()]);
  checkedAt = Date.now(); checking = false; $('refresh').disabled = false; render();
}
function announce(name, report) {
  const text = report.state === 'failing' ? `${name} started failing` : `${name} is passing again`;
  toast(text);
  if (alerts && 'Notification' in window && Notification.permission === 'granted')
    new Notification(text, { body: report.workflows.find(w => w.diagnosis)?.diagnosis.summary ?? 'All workflows pass.', icon: '/static/icon.svg', tag: name });
}
function watch(names) {
  const fresh = names.filter(n => NAME.test(n) && !repos.some(r => r.toLowerCase() === n.toLowerCase())), room = LIMIT - repos.length;
  if (fresh.length > room) toast(`You can watch up to ${LIMIT} repositories.`);
  const added = fresh.slice(0, Math.max(0, room)); repos.push(...added); save(); render();
  if (added.length) check(added); return added;
}
function addError(text) { $('add-error').textContent = text ?? ''; $('add-error').hidden = !text; }

$('add').onsubmit = async event => {
  event.preventDefault(); addError(); $('picker').hidden = true;
  const button = $('add').querySelector('button'), text = $('target').value.trim().replace(/^(https?:\/\/)?(www\.)?github\.com\//i, '').replace(/\/+$/, '');
  const [owner, repo] = text.split('/'); button.disabled = true;
  try {
    if (repo) {
      const report = await github('check?repository=' + encodeURIComponent(`${owner}/${repo.replace(/\.git$/, '')}`));
      if (repos.includes(report.repository)) toast(`You already watch ${report.repository}.`);
      else if (repos.length >= LIMIT) addError(`You can watch up to ${LIMIT} repositories. Remove one first.`);
      else { repos.push(report.repository); reports.set(report.repository, { report }); checkedAt ||= Date.now(); save(); render(); toast(`Now watching ${report.repository}.`); }
      $('target').value = '';
    } else pick(owner, await github('repositories?owner=' + encodeURIComponent(owner)));
  } catch (e) { addError(e.message); if (e.status === 404 && !token()) $('access').open = true; }
  button.disabled = false;
};
function pick(owner, found) {
  const list = el('ul', {}, ...found.map(r => {
    const button = el('button', { textContent: 'Watch', ariaLabel: `Watch ${r.name}`, onclick: () => { if (watch([r.name]).length) { button.textContent = 'Watching'; button.disabled = true; } } });
    if (repos.includes(r.name)) { button.textContent = 'Watching'; button.disabled = true; }
    return el('li', {}, el('div', {}, el('b', { textContent: r.name.split('/')[1] + (r.private ? ' (private)' : '') }), el('small', { textContent: r.description })), button);
  }));
  const close = el('button', { textContent: 'Done', onclick: () => $('picker').hidden = true });
  $('picker').replaceChildren(el('div', { className: 'row' }, el('h2', { textContent: found.length ? `Choose from ${owner}` : `${owner} has no repositories you can see` }), close), list);
  $('picker').hidden = false;
}
function showToken() {
  $('token-form').hidden = !!token();
  $('token-state').replaceChildren(token() ? 'Token in use for this tab. ' : "Your token stays in this browser tab and is forgotten when you close it. Verdict's server uses it to ask GitHub, but never saves it.");
  if (token()) $('token-state').append(el('button', { textContent: 'Remove token', onclick: () => { sessionStorage.removeItem('verdict.token'); showToken(); reports.clear(); render(); check(); } }));
}
$('token-form').onsubmit = event => { event.preventDefault(); const value = $('token').value.trim(); if (!value) return; sessionStorage.setItem('verdict.token', value); $('token').value = ''; showToken(); addError(); toast('Token added for this tab.'); check(); };
$('refresh').onclick = () => check();
$('example').onclick = () => watch(['pallets/flask', 'fastapi/fastapi']);
$('share').onclick = async () => {
  const url = `${location.origin}/?watch=${repos.map(encodeURIComponent).join(',')}#repos`;
  try { await navigator.clipboard.writeText(url); toast('Link copied. Anyone who opens it will watch the same repositories.'); } catch { prompt('Copy this link:', url); }
};
$('notify').onclick = async () => {
  if (!alerts) {
    if (!('Notification' in window)) return toast('This browser does not support alerts.');
    if (await Notification.requestPermission() !== 'granted') return toast('Allow notifications for this site in your browser settings first.');
    toast('You will be alerted while this page is open, even in the background.');
  }
  alerts = !alerts; localStorage.setItem('verdict.alerts', alerts); render();
};
setInterval(() => { if (repos.length && Date.now() - checkedAt >= interval() && (alerts || !document.hidden)) check(); }, 5000);
document.addEventListener('visibilitychange', () => { if (!document.hidden && Date.now() - checkedAt >= interval()) check(); });

/* ---------- Practice lab ---------- */
let chosen = 'missing_index', current = null, source = null, chartData = null;
function draw(points, opts = {}) {
  chartData = { points, opts };
  const svg = document.querySelector('#chart svg'), W = svg.clientWidth || 800, H = 220, L = 52, R = 10, T = 22, B = 26;
  svg.replaceChildren(); svg.setAttribute('viewBox', `0 0 ${W} ${H}`);
  const end = points.at(-1).t + 4, top = Math.max(400, ...points.map(p => p.p95_ms)) * 1.12;
  const x = t => L + t / end * (W - L - R), y = v => H - B - v / top * (H - T - B);
  const add = (tag, attrs, text) => { const n = svgEl(tag, attrs); if (text) n.textContent = text; svg.append(n); return n; };
  if (opts.from != null) {
    add('rect', { x: x(opts.from), y: T, width: x(end) - x(opts.from), height: H - T - B, fill: opts.good ? '#d8eee4' : '#f7e1dc' });
    add('text', { x: x(opts.from) + 6, y: T - 7 }, opts.good ? 'fix applied' : 'outage');
  }
  for (const f of [0, .5, 1]) { const v = f * top / 1.12;
    add('line', { x1: L, x2: W - R, y1: y(v), y2: y(v), stroke: '#cfd8d4' });
    add('text', { x: L - 8, y: y(v) + 4, 'text-anchor': 'end' }, v >= 1000 ? (v / 1000).toFixed(1) + 's' : Math.round(v) + 'ms'); }
  for (const c of opts.changes || []) { const n = add('path', { d: `M${x(c.deployed_at_s)} ${H - B} l-5 9 h10 z`, fill: '#14211e' }), t = svgEl('title', {}); t.textContent = c.summary; n.append(t); }
  add('path', { d: points.map((p, i) => `${i ? 'L' : 'M'}${x(p.t + 2)} ${y(p.p95_ms)}`).join(''), fill: 'none', stroke: '#14211e', 'stroke-width': 2, 'stroke-linejoin': 'round' });
  add('text', { x: W - R, y: H - 4, 'text-anchor': 'end' }, end + 's');
  if (opts.changes) add('text', { x: L, y: H - 4 }, '▲ change released');
  const cross = add('line', { y1: T, y2: H - B, stroke: '#50605b', visibility: 'hidden' }), tip = document.querySelector('.tip');
  svg.onpointermove = e => { const px = e.clientX - svg.getBoundingClientRect().left, p = points.reduce((a, b) => Math.abs(x(b.t + 2) - px) < Math.abs(x(a.t + 2) - px) ? b : a), cx = x(p.t + 2);
    cross.setAttribute('x1', cx); cross.setAttribute('x2', cx); cross.setAttribute('visibility', 'visible');
    tip.hidden = false; tip.style.left = Math.min(W - 90, Math.max(90, cx)) + 'px'; tip.textContent = `${p.t}s  ${p.p95_ms}ms  ${(p.error_rate * 100).toFixed(1)}% errors`; };
  svg.onpointerleave = () => { cross.setAttribute('visibility', 'hidden'); tip.hidden = true; };
}
addEventListener('resize', () => chartData && !$('lab').hidden && draw(chartData.points, chartData.opts));
function numbers(h, label) { $('nums').replaceChildren(el('span', {}, label, el('b', { textContent: h.p95_ms + 'ms' })), el('span', {}, 'failed orders', el('b', { textContent: (h.error_rate * 100).toFixed(1) + '%' }))); }
function step(n) { [...$('steps').children].forEach((li, i) => li.className = i < n ? 'done' : i === n ? 'now' : ''); }
const entry = (...body) => $('log').append(el('div', { className: 'entry' }, ...body));
const notice = text => { $('empty').hidden = true; $('live').hidden = false; $('outcome').append(el('p', { className: 'notice', textContent: text })); };
const fixText = fix => Object.entries(fix).map(([k, v]) => `${k} = ${v}`).join(', ');
const TOOL = { get_alert: 'Read the alert', query_metrics: 'Compared each part of the shop before and during the outage', list_changes: 'Listed recent changes', search_logs: 'Searched the logs', get_trace: 'Followed one order through the shop', propose_fix: 'Suggested a fix', run_experiment: 'Tried an experiment' };
const named = (suspect, label) => label !== suspect ? label : { 'env:traffic': 'Traffic outgrew capacity', 'env:provider': 'Payment provider slowed down' }[suspect] ?? current.changes.find(c => 'change:' + c.id === suspect)?.summary ?? suspect;
const score = (text, v) => el('div', { className: 'score' }, el('span', { textContent: text }), bar(v), el('span', { className: 'mono', textContent: pct(v) }));
const handlers = {
  tool: e => entry(el('p', { textContent: e.tool === 'model' ? e.note : e.note.startsWith('Refused') ? `${TOOL[e.tool] ?? e.tool}. ${e.note}` : TOOL[e.tool] ?? e.note })),
  thought: e => entry(el('p', { textContent: e.text })),
  hypotheses: e => entry(el('p', { textContent: 'Ranked the suspects. These are only guesses until tested.' }), el('ul', { className: 'ranked' }, ...e.items.map(h => el('li', {}, el('span', { textContent: h.label }), bar(h.evidence), el('span', { className: 'mono', textContent: pct(h.evidence) }))))),
  experiment: e => { step(1); entry(el('div', { className: 'test ' + e.ruling }, el('div', { className: 'title' }, el('b', { textContent: 'Tested: ' + named(e.suspect, e.label) }), el('span', { className: 'pill ' + e.ruling, textContent: { proven: 'Proven', cleared: 'Innocent', contributing: 'Part of it' }[e.ruling] })), score('Shop recovers without it', e.rescue_score), score('Breaks a healthy shop', e.reproduce_score))); },
  verdict: e => {
    step(3); const proven = e.outcome === 'proven', box = el('div', { className: 'verdict ' + e.outcome });
    box.append(el('h3', { textContent: proven ? 'Cause proven' : 'No single cause proven' }), el('p', { textContent: e.explanation }));
    if (proven) { const button = el('button', { className: 'primary', textContent: 'Approve and apply the fix' }); button.onclick = () => approve(button, box); box.append(el('p', {}, 'Suggested fix: ', el('span', { className: 'mono', textContent: fixText(e.fix) })), button); }
    else if (e.contributing.length) box.append(el('p', { textContent: 'Involved: ' + [...new Set(e.contributing.map(c => named(c.suspect, c.label)))].join('; ') }));
    $('outcome').replaceChildren(box);
  },
  reveal: e => entry(el('p', {}, el('b', { textContent: 'Answer: ' }), `you chose “${e.scenario}”`)),
  error: e => notice(e.message),
};
async function approve(button, box) {
  button.disabled = true; button.textContent = 'Applying…';
  try {
    const p = await post(`/api/incidents/${current.alert.incident_id}/approve`, { token: current.approval_token });
    draw(p.recovery, { from: 12, good: true }); numbers(p.recovery.at(-1), 'now'); button.remove(); box.append(el('p', {}, el('b', { textContent: 'Fix applied. The chart below shows the shop recovering.' })));
  } catch (err) { button.disabled = false; button.textContent = 'Approve and apply the fix'; notice(err.message); }
}
async function run() {
  source?.close(); $('go').disabled = true; $('go').textContent = 'Investigating…'; $('log').replaceChildren(); $('outcome').replaceChildren(); step(0);
  const finish = () => { source?.close(); $('go').disabled = false; $('go').textContent = 'Break it and investigate'; };
  try {
    current = await post('/api/incidents', { scenario: chosen });
    $('empty').hidden = true; $('live').hidden = false;
    draw(current.timeline, { from: 40, changes: current.changes }); numbers(current.alert.during_incident, 'during outage');
    if (innerWidth < 820) $('live').scrollIntoView({ block: 'start' });
    source = new EventSource(`/api/incidents/${current.alert.incident_id}/investigate?agent=${$('agent').value}`);
    source.onmessage = m => { const e = JSON.parse(m.data); e.type === 'done' ? finish() : handlers[e.type]?.(e); };
    source.onerror = () => { finish(); notice('The connection dropped before the investigation finished. Run it again.'); };
  } catch (err) { finish(); notice(err.message); }
}
$('go').onclick = run;
const choose = key => { chosen = key; for (const b of $('faults').querySelectorAll('button')) b.setAttribute('aria-pressed', b.dataset.key === key); };

/* ---------- Start ---------- */
(async () => {
  route(); showToken();
  $('snippet').textContent = `claude mcp add --transport http verdict \\\n  ${location.origin}/mcp\n\n# then ask, for example:\n# "Use Verdict to check pallets/flask"\n# "Start a Verdict drill and prove the cause"`;
  const shared = new URLSearchParams(location.search).get('watch');
  try { setup = await request('/api/setup'); } catch (e) { toast(e.message); return; }
  if (shared) { history.replaceState(null, '', '/#repos'); route(); const added = watch(shared.split(',')); if (added.length) toast(`Added ${added.length} from the team link.`); }
  render(); check();
  for (const f of [...setup.scenarios, { key: 'random', title: 'Surprise me', detail: 'A random fault' }]) {
    const button = el('button', { onclick: () => choose(f.key) }, el('span', { textContent: f.title }), el('small', { textContent: f.detail }));
    button.dataset.key = f.key; $('faults').append(el('li', {}, button)); }
  choose(chosen);
  if (setup.gemini) $('agent').add(new Option('Gemini AI (a few minutes)', 'gemini'));
  if (setup.claude) $('agent').add(new Option('Claude AI', 'claude'));
  const b = setup.benchmark; if (!b) return;
  $('results-copy').textContent = `Across ${b.single_cause_incidents} outages with one cause, Verdict named the right one ${pct(b.accuracy.verdict)} of the time. In ${b.multi_cause_incidents} more, two harmless events combined, and it declined to blame either one alone in ${b.multi_cause_correctly_declined === b.multi_cause_incidents ? 'all' : b.multi_cause_correctly_declined} of them.`;
  for (const [k, name] of [['latest_change', 'Blame the latest change'], ['top_hypothesis', 'Trust the top hypothesis'], ['verdict', 'Verdict: test, then decide']]) {
    const track = bar(b.accuracy[k]); if (k === 'verdict') track.classList.add('best');
    $('bars').append(el('div', {}, el('div', { className: 'name' }, el('span', { textContent: name }), el('span', { className: 'mono', textContent: pct(b.accuracy[k]) })), track)); }
  $('table').hidden = false;
  for (const f of setup.scenarios) { const r = b.by_scenario[f.key]; $('table').querySelector('tbody').append(el('tr', {}, ...[f.title, pct(r.latest_change), pct(r.top_hypothesis), r.declined === 1 ? 'Declined' : pct(r.verdict)].map(t => el('td', { textContent: t })))); }
})();
