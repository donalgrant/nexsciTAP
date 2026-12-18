'use strict';
// The control panel's script.  It is a file of its own, not a block inside the page, so that the
// panel's Content-Security-Policy (PageHeaders in ../stack.yaml) can allow script from the panel's
// own files alone:  text that reaches the page as markup then cannot run.  Keep it so:  no script
// inside index.html, and no handler written as an attribute (onclick="...") in anything drawn here.
const TABS = ['Status', 'Activity', 'Load', 'Datasets', 'People', 'Cost', 'Components', 'Watch', 'Logs', 'Record'];
const $ = (s) => document.querySelector(s);
const esc = (v) => String(v ?? '').replace(/[&<>"']/g, (c) => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));
const num = (v) => v == null ? '' : Number(v).toLocaleString('en-US');
const imagesCard = (im) => {
  if (!im || !im.kinds.some((k) => k.n)) return '';
  let h = '<div class="card gap"><h2>Images</h2><div class="scroll"><table><tr><th>Asked for</th><th class="num">Requests</th><th class="num">Failed</th><th class="num">Sent</th><th class="num">Read to answer</th><th class="num">Median time</th></tr>' +
    im.kinds.map((k) => `<tr><td>${esc(k.what)}</td><td class="num">${num(k.n)}</td><td class="num">${num(k.failed)}</td><td class="num">${k.what === 'Files' ? 'by the bucket' : bytes(k.bytes)}</td><td class="num">${k.read ? bytes(k.read) : ''}</td><td class="num">${k.medianMs == null ? '' : ms(k.medianMs)}</td></tr>`).join('') +
    '</table></div><p class="note">Requests that are not queries.  A file is handed out by a redirect to the bucket, which sends it;  its size counts toward the client\'s volume.  "Read to answer" is what the service itself read, from the bucket or from the archive that holds the image, to make a cutout or a preview;  a preview already made is not read again.  A search for images is a query, counted above.</p>';
  if (im.failed.length) h += '<h3>Latest that failed</h3><div class="scroll"><table><tr><th>When</th><th>Client</th><th>Asked</th><th>Answer</th></tr>' +
    im.failed.map((r) => `<tr><td class="note" style="white-space:nowrap">${when(r.t)}</td><td class="mono">${esc(r.client)}</td><td class="mono q">${esc(r.path)} ${esc(r.q || '')}</td><td>${esc(r.err)}</td></tr>`).join('') + '</table></div>';
  return h + '</div>';
};
const bytes = (b) => { if (b == null) return ''; const u = ['B', 'KB', 'MB', 'GB', 'TB']; let i = 0; while (b >= 1000 && i < 4) { b /= 1000; i++; } return (b >= 100 || i === 0 ? b.toFixed(0) : b.toFixed(1)) + ' ' + u[i]; };
const money = (v) => v == null ? '' : '$' + Number(v).toFixed(2);
// A time:  a number's own text, or, for anything that is not a number, escaped text (a record's "ms" was once written raw).
const ms = (v) => { if (v == null) return ''; const n = typeof v === 'number' ? v : typeof v === 'string' && v.trim() !== '' ? Number(v) : NaN;
  return !Number.isFinite(n) ? esc(v) : n >= 1000 ? (n / 1000).toFixed(n >= 10000 ? 0 : 1) + ' s' : n + ' ms'; };
const clock = (t) => t ? new Date(t * 1000).toLocaleTimeString([], {hour: '2-digit', minute: '2-digit'}) : '';
const day = (t) => t ? new Date(t * 1000).toLocaleDateString([], {month: 'short', day: 'numeric'}) : '';
const when = (t) => t ? day(t) + ' ' + clock(t) : '';
const ago = (t) => { if (!t) return ''; const s = Math.max(0, Date.now() / 1000 - t); return s < 90 ? Math.round(s) + ' s ago' : s < 5400 ? Math.round(s / 60) + ' min ago' : s < 129600 ? Math.round(s / 3600) + ' h ago' : Math.round(s / 86400) + ' d ago'; };

let tab = (location.hash || '#Status').slice(1);
if (!TABS.includes(tab)) tab = 'Status';
const store = {};

// ---- sign-in --------------------------------------------------------------
// The page holds an access token from Cognito for this tab only, and sends it with each request.
let CONFIG = null;
const HOME = () => (CONFIG && CONFIG.homeName) || 'Caltech';
const b64url = (bytes) => btoa(String.fromCharCode(...new Uint8Array(bytes))).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
const token = () => sessionStorage.getItem('panelToken') || '';
async function goSignIn() {
  const verifier = b64url(crypto.getRandomValues(new Uint8Array(48)));
  const state = b64url(crypto.getRandomValues(new Uint8Array(16)));
  sessionStorage.setItem('pkce', verifier); sessionStorage.setItem('oauthState', state); sessionStorage.setItem('afterSignIn', location.hash);
  const challenge = b64url(await crypto.subtle.digest('SHA-256', new TextEncoder().encode(verifier)));
  location.assign(`https://${CONFIG.host}/oauth2/authorize?` + new URLSearchParams({response_type: 'code', client_id: CONFIG.client, redirect_uri: CONFIG.returnTo,
    scope: 'openid email aws.cognito.signin.user.admin', state, code_challenge: challenge, code_challenge_method: 'S256'}));
  return new Promise(() => {});          // the page is leaving
}
async function signIn() {
  CONFIG = await (await fetch('/api/config', {cache: 'no-store'})).json();
  if (CONFIG.title) {           // the instance's own name (INSTANCES-DESIGN.md)
    document.title = CONFIG.title + ' control panel';
    const h = document.getElementById('paneltitle'); if (h) h.textContent = CONFIG.title + '\u2002control panel';
  }
  if (!CONFIG.signIn) return;
  const q = new URLSearchParams(location.search);
  if (q.get('code')) {
    const ok = q.get('state') && q.get('state') === sessionStorage.getItem('oauthState');
    const r = ok && await fetch(`https://${CONFIG.host}/oauth2/token`, {method: 'POST', headers: {'Content-Type': 'application/x-www-form-urlencoded'},
      body: new URLSearchParams({grant_type: 'authorization_code', client_id: CONFIG.client, code: q.get('code'), redirect_uri: CONFIG.returnTo, code_verifier: sessionStorage.getItem('pkce') || ''})});
    const t = r && r.ok ? await r.json() : null;
    sessionStorage.removeItem('pkce'); sessionStorage.removeItem('oauthState');
    if (t && t.access_token) sessionStorage.setItem('panelToken', t.access_token);
    history.replaceState(null, '', location.pathname + (sessionStorage.getItem('afterSignIn') || ''));
    if (!t) { $('#main').innerHTML = '<div class="notice err">Sign-in did not complete.  <a href="/">Try again</a></div>'; return new Promise(() => {}); }
  } else if (q.get('error')) {
    $('#main').innerHTML = `<div class="notice err">Sign-in was refused:  ${esc(q.get('error_description') || q.get('error'))}.  <a href="/">Try again</a></div>`;
    return new Promise(() => {});
  }
  if (!token()) return goSignIn();
  const out = $('#signout'); out.hidden = false;
  out.onclick = async () => {
    // The sign-in is ended at Cognito too, not only forgotten here.
    const ended = await sendPost('/api/signout', {}).then((r) => r.ok, () => false);
    if (!ended && !confirm('The sign-in could not be ended at its source, so it stays good for up to eight hours for anyone who has a copy of it.  Sign out of this page anyway?')) return;
    sessionStorage.removeItem('panelToken'); location.assign(`https://${CONFIG.host}/logout?` + new URLSearchParams({client_id: CONFIG.client, logout_uri: CONFIG.returnTo}));
  };
}
const withToken = (headers) => (token() ? Object.assign({'X-Panel-Token': token()}, headers || {}) : (headers || {}));
async function answer(r) {
  if (r.status === 401 && CONFIG && CONFIG.signIn) { sessionStorage.removeItem('panelToken'); await goSignIn(); }
  const body = await r.json().catch(() => ({error: 'The panel could not read the answer (' + r.status + ').'}));
  if (!r.ok) throw new Error(body.error || ('HTTP ' + r.status));
  if (body.user) $('#whoami').textContent = body.user;
  return body;
}

async function api(name, params) {
  const qs = params ? '?' + new URLSearchParams(params) : '';
  return answer(await fetch('/api/' + name + qs, {cache: 'no-store', headers: withToken()}));
}
async function get(name, params, fresh) {
  const key = name + JSON.stringify(params || {});
  if (!fresh && store[key] && Date.now() - store[key].at < 60000) return store[key].v;
  const v = await api(name, params);
  store[key] = {v, at: Date.now()};
  return v;
}

async function sendPost(path, body) {
  const text = JSON.stringify(body);
  const hash = Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256', new TextEncoder().encode(text)))).map((b) => b.toString(16).padStart(2, '0')).join('');
  // CloudFront signs what it passes to the functions, and for a request with a body it needs the body's hash from us.
  return fetch(path, {method: 'POST', cache: 'no-store', body: text,
    headers: withToken({'Content-Type': 'application/json', 'X-Panel': '1', 'x-amz-content-sha256': hash})});
}
async function post(body) { return answer(await sendPost('/api/control', body)); }
let toastTimer;
function toast(text) { const t = $('#toast'); t.textContent = text; t.style.display = 'block'; clearTimeout(toastTimer); toastTimer = setTimeout(() => { t.style.display = 'none'; }, 6000); }
async function act(body, done) {
  try { const out = await post(body); for (const k in store) delete store[k]; toast(done(out)); show(true); }
  catch (e) { toast('Not done:  ' + e.message); }
}
async function setTasks(count, current) {
  if (count === current) return;
  if (count === 0) {
    let jobs = [];
    try { jobs = (await api('jobs')).jobs; } catch (e) { /* no list; ask anyway */ }
    const lost = jobs.length ? `\n\n${jobs.length} async job${jobs.length === 1 ? ' is' : 's are'} running and will be lost.` : '';
    if (!confirm('Put the service in standby?\n\nUsers will see a page saying the archive is paused until it is started again.' + lost)) return;
  } else if (count > current && !confirm(`Run ${count} task${count === 1 ? '' : 's'}?  Each task costs about $2.80 a day.`)) return;
  act({action: 'tasks', count}, (o) => count === 0 ? 'Standby:  the task is stopping.' : current === 0 ? 'Starting.  The service answers again in a few minutes.' : `Now asking for ${count} task${count === 1 ? '' : 's'}.`);
}

function nav() {
  $('#nav').innerHTML = TABS.map((t) => `<a class="${t === tab ? 'on' : ''}" data-t="${t}">${t}</a>`).join('');
}
$('#nav').addEventListener('click', (e) => { const t = e.target.dataset.t; if (t) { tab = t; location.hash = t; nav(); show(); } });
$('#refresh').addEventListener('click', () => { for (const k in store) delete store[k]; show(true); });

function pill(s) {
  const words = {running: 'Running', standby: 'Standby', starting: 'Starting', down: 'Down', failing: 'Failing checks'};
  const p = $('#pill');
  p.className = 'pill ' + (words[s.state] ? s.state : 'unknown');
  p.textContent = (words[s.state] || 'Unknown') + (s.state === 'standby' ? '' : ', ' + s.running + (s.running === 1 ? ' task' : ' tasks'));
  const b = $('#power');
  b.hidden = false;
  b.textContent = s.desired === 0 ? 'Start the service' : 'Standby';
  b.className = s.desired === 0 ? 'go' : '';
  b.onclick = () => setTasks(s.desired === 0 ? Math.max(1, (s.schedule || {}).count || 1) : 0, s.desired);
  // While it starts, keep asking whether a task answers yet, so users get the service back promptly.
  clearTimeout(pill.timer);
  if (s.state === 'starting') pill.timer = setTimeout(async () => { try { await post({action: 'settle'}); } catch (e) { /* next time */ } for (const k in store) delete store[k]; show(true); }, 15000);
}

// ---- small charts ---------------------------------------------------------
function bars(perHour) {
  perHour = perHour.map((p) => [Number(p[0]) || 0, Number(p[1]) || 0, Number(p[2]) || 0]);
  const W = 720, H = 150, n = perHour.length, top = Math.max(1, ...perHour.map((p) => p[1] + p[2]));
  const bw = (W - 40) / n;
  let s = `<svg viewBox="0 0 ${W} ${H + 22}" class="bars"><line class="axis" x1="34" x2="${W}" y1="${H}" y2="${H}"/>`;
  s += `<text class="tick" x="28" y="12" text-anchor="end">${top}</text><text class="tick" x="28" y="${H}" text-anchor="end">0</text>`;
  perHour.forEach((p, i) => {
    const x = 36 + i * bw, ok = p[1] / top * (H - 8), bad = p[2] / top * (H - 8);
    s += `<rect x="${x.toFixed(1)}" y="${(H - ok - bad).toFixed(1)}" width="${Math.max(1, bw - 3).toFixed(1)}" height="${ok.toFixed(1)}" rx="2"><title>${when(p[0])}: ${p[1]} answered, ${p[2]} failed</title></rect>`;
    if (bad) s += `<rect class="f" x="${x.toFixed(1)}" y="${(H - bad).toFixed(1)}" width="${Math.max(1, bw - 3).toFixed(1)}" height="${bad.toFixed(1)}" rx="2"/>`;
    if (i % Math.ceil(n / 8) === 0) s += `<text class="tick" x="${x.toFixed(1)}" y="${H + 16}">${n > 48 ? day(p[0]) : clock(p[0])}</text>`;
  });
  return s + '</svg>';
}
function lines(a, b, unit, fixedTop) {
  const W = 720, H = 130, all = (a || []).concat(b || []);
  if (!all.length) return '<p class="note">No measurements in this period.</p>';
  const t0 = Math.min(...all.map((p) => p[0])), t1 = Math.max(...all.map((p) => p[0])) || t0 + 1;
  const top = Math.min(fixedTop || Infinity, Math.max(fixedTop ? 10 : 0, Math.max(...all.map((p) => p[1])) * 1.15)) || 1;
  const X = (t) => 40 + (t - t0) / Math.max(1, t1 - t0) * (W - 44), Y = (v) => H - Math.min(v, top) / top * (H - 8);
  const path = (s) => s.map((p, i) => (i ? 'L' : 'M') + X(p[0]).toFixed(1) + ' ' + Y(p[1]).toFixed(1)).join('');
  let s = `<svg viewBox="0 0 ${W} ${H + 22}"><line class="axis" x1="38" x2="${W}" y1="${H}" y2="${H}"/><line class="gridline" x1="38" x2="${W}" y1="${Y(top / 2)}" y2="${Y(top / 2)}"/>`;
  s += `<text class="tick" x="34" y="12" text-anchor="end">${+top.toPrecision(2)}${unit}</text><text class="tick" x="34" y="${H}" text-anchor="end">0</text>`;
  for (let i = 0; i <= 6; i++) { const t = t0 + (t1 - t0) * i / 6; s += `<text class="tick" x="${X(t).toFixed(1)}" y="${H + 16}" text-anchor="${i === 6 ? 'end' : 'start'}">${t1 - t0 > 172800 ? day(t) : clock(t)}</text>`; }
  if (b && b.length) s += `<path class="line b" d="${path(b)}"/>`;
  if (a && a.length) s += `<path class="line" d="${path(a)}"/>`;
  return s + '</svg>';
}
const last = (s) => s && s.length ? s[s.length - 1][1] : null;
const total = (s) => (s || []).reduce((n, p) => n + p[1], 0);
const meter = (name, frac, text) => `<div class="row"><span class="label">${name}</span><div class="meter"><i style="width:${Math.max(0, Math.min(100, (frac || 0) * 100)).toFixed(0)}%"></i></div><span>${text}</span></div>`;
const tile = (label, big, note) => `<div class="card"><div class="label">${label}</div><div class="big">${big}</div><div class="note">${note || '&nbsp;'}</div></div>`;

function canaryTile(c) {
  if (!c.door) return tile('Service checks', '<span class="dot"></span>Not set up', 'the service does not admit the panel yet');
  const l = c.last;
  if (!l) return tile('Service checks', '<span class="dot"></span>No run yet', 'the canary runs every few minutes');
  if (l.skipped) return tile('Service checks', '<span class="dot"></span>Paused', l.skipped === 'standby' ? 'no checks while in standby' : l.skipped === 'starting' ? 'no checks while the service starts' : 'the service does not admit the panel yet');
  return tile('Service checks', `<span class="dot ${l.ok ? 'ok' : 'bad'}"></span>${l.ok ? 'Passing' : 'Failing'}`,
              `canary ${ago(l.at)}, ${ms(l.ms)}`);
}

// ---- views ----------------------------------------------------------------
const VIEW = {
  async Status(fresh) {
    const [s, load, cost, act, ds] = await Promise.all([
      get('status', null, fresh), get('load', {hours: 24}, fresh).catch((e) => ({error: e.message})),
      get('cost', null, fresh).catch((e) => ({error: e.message})),
      get('activity', {hours: 24}, fresh).catch((e) => ({error: e.message})),
      get('datasets', null, fresh).catch((e) => ({error: e.message}))]);
    pill(s);
    const today = cost.days ? cost.days[cost.days.length - 1] : null;
    const daily = (cost.budgets || []).find((b) => b.unit === 'DAILY');
    const hourAgo = Date.now() / 1000 - 3600;
    const lastHour = load.series ? (load.series.requests || []).filter((p) => p[0] >= hourAgo).reduce((n, p) => n + p[1], 0) : null;
    let h = '<div class="grid g4">';
    h += canaryTile(s.canary);
    h += tile('Tasks', num(s.running) + (s.desired !== s.running ? ` <span class="note">of ${num(s.desired)} wanted</span>` : '') +
              `<span style="flex:1"></span><button class="sm" id="tminus" ${s.desired <= 0 ? 'disabled' : ''} title="One task fewer">&minus;</button><button class="sm" id="tplus" ${s.desired >= s.taskCap ? 'disabled' : ''} title="One task more">+</button>`,
              'most allowed:  ' + num(s.taskCap));
    setTimeout(() => { const m = $('#tminus'), p = $('#tplus'); if (m) m.onclick = () => setTasks(s.desired - 1, s.desired); if (p) p.onclick = () => setTasks(s.desired + 1, s.desired); });
    h += tile('Requests, last hour', lastHour == null ? '?' : num(lastHour),
              act.recorded ? `${num(act.totals.queries)} queries in 24 h, ${num(act.totals.failed)} failed` : 'queries are not recorded yet');
    h += tile('Cost today', today ? money(today.total) : '?', (daily ? 'alarm at ' + money(daily.limit) + ';  ' : '') + 'whole account');
    h += '</div>';

    h += '<div class="grid g2 gap"><div class="card"><h2>' + (act.recorded ? 'Queries per hour, last 24 hours' : 'Requests, last 24 hours') + '</h2>';
    if (act.recorded) h += bars(act.perHour);
    else if (load.series) h += lines(load.series.requests, null, '') + '<p class="note">Requests reaching the load balancer, in 5-minute counts.  Query counts appear once the service records its queries.</p>';
    else h += `<p class="note">${esc(load.error)}</p>`;
    h += '</div><div class="card"><h2>Load</h2>';
    if (load.series) {
      const cpu = last(load.series.cpu), mem = last(load.series.memory);
      h += meter('CPU', cpu / 100, cpu == null ? 'none' : cpu.toFixed(0) + '%') + meter('Memory', mem / 100, mem == null ? 'none' : mem.toFixed(0) + '%');
      const p95 = last(load.series.responseP95);
      h += `<p class="note">Response time, 95th percentile:  ${p95 == null ? 'no requests' : ms(Math.round(p95 * 1000))}</p>`;
      h += `<p class="note">Work area:  ${load.workArea ? bytes(load.workArea.bytes) : 'unknown'}</p>`;
    } else h += `<p class="note">${esc(load.error)}</p>`;
    h += '</div></div>';

    h += '<div class="card gap"><h2>Datasets</h2>' + (ds.tables ? datasetTable(ds, true) : `<p class="note">${esc(ds.error)}</p>`) + '</div>';

    if (s.canary.history && s.canary.history.length) {
      h += `<div class="card gap"><h2>Service checks, last ${num(s.canary.history.length)} runs</h2><div class="strip">` +
        s.canary.history.map((c) => `<i class="${c.ok === null ? 'skip' : c.ok ? '' : 'bad'}" title="${when(c.at)}: ${c.ok === null ? 'skipped' : c.ok ? 'passed, ' + ms(c.ms) : 'failed'}"></i>`).join('') +
        `</div>${(s.canaryTables || []).filter((t) => !t.on).map((t) => `<p class="note warnText">No check on <span class="mono">${esc(t.table)}</span>:  ${esc(t.why || 'switched off')}.</p>`).join('')}<p class="note">${num(s.canary.day.runs)} runs in the last 24 hours, ${num(s.canary.day.failed)} failed${s.canary.day.skipped ? ', ' + num(s.canary.day.skipped) + ' skipped' : ''}.</p>` + canaryDetail(s.canary.last) + '</div>';
    }
    h += reachCard(s);
    h += bannerCard(s);
    h += '<div id="lookslot"></div>';
    setTimeout(lookCard);
    h += scheduleCard(s);
    h += '<div class="card gap"><h2>Service events</h2><table>' + s.events.map((e) => `<tr><td class="note" style="white-space:nowrap">${when(e.at)}</td><td>${esc(e.message)}</td></tr>`).join('') + '</table></div>';
    return h;
  },

  async Activity(fresh) {
    const hours = +(sessionStorage.getItem('hours') || 24);
    const a = await get('activity', {hours}, fresh);
    let h = hoursPicker(hours);
    if (!a.recorded) h += '<div class="notice">No query records found in this period.  The service writes one line per request (starting with <code>TAPQ</code>) only from the version that includes this panel\'s changes;  until that version is deployed, see Load for request counts.</div>';
    const t = a.totals;
    h += '<div class="grid g4">' + tile('Queries', num(t.queries), num(t.async) + ' of them async jobs') + tile('Failed', num(t.failed), t.queries ? (100 * t.failed / t.queries).toFixed(1) + '% of queries' : '') +
         tile('Median time', t.medianMs == null ? 'none' : ms(t.medianMs), t.p95Ms == null ? '' : '95th percentile ' + ms(t.p95Ms)) + tile('Requests of every kind', num(t.requests), 'including status and metadata requests') + '</div>';
    const j = await get('jobs', null, fresh).catch((e) => ({jobs: [], problem: e.message}));
    h += '<div class="card gap"><h2>Async jobs running now</h2>' + (j.jobs.length ? '<div class="scroll"><table><tr><th>Job</th><th>Client</th><th>Started</th><th>Query</th><th></th></tr>' +
      j.jobs.map((x) => `<tr><td class="mono">${esc(x.id)}</td><td class="mono">${esc(x.client)}</td><td class="note" style="white-space:nowrap">${when(x.started)}</td><td class="mono q">${esc(x.q)}</td><td><button class="sm" data-abort="${esc(x.id)}">Stop</button></td></tr>`).join('') + '</table></div>'
      : `<p class="note">${j.problem ? esc(j.problem) : 'None.'}</p>`) + '<p class="note">A sync query cannot be stopped from here;  the service ends it after its time limit.</p></div>';
    setTimeout(() => document.querySelectorAll('[data-abort]').forEach((b) => { b.onclick = () => { if (confirm('Stop job ' + b.dataset.abort + '?  Its client will see it as aborted.')) act({action: 'abort', id: b.dataset.abort}, (o) => 'Job ' + o.job + ' is now ' + o.phase + '.'); }; }));
    h += `<div class="card gap"><h2>Queries per hour</h2>${bars(a.perHour)}<p class="note">Blue answered, red failed.</p></div>`;
    h += '<div class="card gap"><h2>Clients</h2><div class="scroll"><table><tr><th>Client</th><th class="num">Requests</th><th class="num">Queries</th><th class="num">Failed</th><th class="num">Rows returned</th><th class="num">Query time</th></tr>' +
      a.clients.map((c) => `<tr><td class="mono">${esc(c.client)}</td><td class="num">${num(c.requests)}</td><td class="num">${num(c.queries)}</td><td class="num">${num(c.failed)}</td><td class="num">${num(c.rows)}</td><td class="num">${ms(c.ms)}</td></tr>`).join('') +
      '</table></div><p class="note">"panel" is this panel\'s canary.  127.0.0.1 is Firefly, on behalf of all of its users.</p></div>';
    h += imagesCard(a.images);
    h += queryCard('Failed queries', a.failed, true) + queryCard('Slowest queries', a.slow) + queryCard('Most recent queries', a.recent);
    return h;
  },

  async Load(fresh) {
    const hours = +(sessionStorage.getItem('hours') || 24);
    const l = await get('load', {hours}, fresh), s = l.series;
    let h = hoursPicker(hours);
    h += '<div class="grid g4">' + tile('Requests', num(total(s.requests)), 'reaching the load balancer') + tile('Server errors', num(total(s.errors5xx) + total(s.gateway5xx)), '5xx answers') +
         tile('Refused or bad', num(total(s.refused429)), '4xx answers, limits included') + tile('Work area', l.workArea ? bytes(l.workArea.bytes) : '?', 'async results and uploads') + '</div>';
    h += `<div class="grid g11 gap"><div class="card"><h2>CPU, percent of the task</h2>${lines(s.cpu, s.cpuMax, '%', 100)}<p class="note">Blue average, amber peak.</p></div>` +
         `<div class="card"><h2>Memory, percent of the task</h2>${lines(s.memory, s.memoryMax, '%', 100)}<p class="note">Blue average, amber peak.</p></div></div>`;
    h += `<div class="grid g11 gap"><div class="card"><h2>Requests per ${num(l.period / 60)} minutes</h2>${lines(s.requests, null, '')}</div>` +
         `<div class="card"><h2>Response time, seconds</h2>${lines(s.responseP50, s.responseP95, ' s')}<p class="note">Blue median, amber 95th percentile.</p></div></div>`;
    const L = l.limits || {}, F = l.firewall;
    const busyLimits = [l.limitsStatus, F && F.status].some((x) => x && !/_COMPLETE$/.test(x));
    if (F && F.error) h += `<div class="notice err gap">The firewall's numbers could not be read:  ${esc(F.error)}</div>`;
    if (F && F.series) {
      const fs = F.series, blocking = F.mode === 'block';
      h += `<div class="card gap"><h2>Firewall:  the rate limit in front of the service</h2><div class="grid g4">` +
        tile('Let through', num(total(fs.allowed)), 'requests passed to the door') +
        tile(blocking ? 'Refused' : 'Would be refused', num(total(blocking ? fs.refused : fs.overAddress)), blocking ? 'answered 429, over the limit for one address' : 'over the limit for one address;  counting only') +
        tile('Limit, one address', num(F.limit), 'requests in five minutes') +
        tile('Over the overall mark', num(total(fs.overAll)), `requests after all addresses passed ${num(F.overallLimit)} in five minutes;  ${F.overallMode === 'block' ? 'refused' : 'counted, not refused'}`) + '</div>' +
        `<div class="gap">${lines(fs.allowed, blocking ? fs.refused : fs.overAddress, '')}</div><p class="note">Requests per ${num(l.period / 60)} minutes.  Blue let through, amber ${blocking ? 'refused' : 'over the limit (counted only)'}.  The firewall acts before the address check and before the paused page, so it counts requests the door then refuses.  Its numbers reach here a few minutes late.</p>` + ruleSets(F) + refusedAddresses(F) + blockedAddresses(F, busyLimits) + '</div>';
    }
    h += sentCard(l.sent);
    if (busyLimits) {
      h += '<div class="notice gap">The limits are being changed.  A change to the service restarts it on the new settings, which takes about five minutes;  a change to the firewall takes about a minute.  This page refreshes by itself.</div>';
      clearTimeout(VIEW.Load.timer);
      VIEW.Load.timer = setTimeout(() => { if (tab === 'Load' && !document.querySelector('#limsave')) { for (const k in store) delete store[k]; show(true); } }, 15000);
    }
    for (const [what, u] of [['the service', l.limitsUndone], ['the firewall', F && F.undone]])
      if (u && Date.now() / 1000 - u.at < 86400) h += `<div class="notice err gap">The last change to the limits of ${what} (${when(u.at)}) was not made.  CloudFormation undid it, and the limits are as they were.${u.why ? '  It said:  ' + esc(u.why) : ''}</div>`;
    const rows = [['ClientLimit', 'Requests in progress, one client, per task', L.ClientLimit, '', 'service'], ['AsyncClientLimit', 'Async jobs running, one client', L.AsyncClientLimit, '', 'service'],
       ['AsyncLimit', 'Async jobs running, in all', L.AsyncLimit, '', 'service'],
       ...(L.TotalLimit != null ? [['TotalLimit', 'Requests in progress, all clients together, per task', L.TotalLimit, '', 'service']] : []),
       ...(L.FireflyLimit != null ? [['FireflyLimit', 'Requests in progress, all of Firefly\'s users together, per task', L.FireflyLimit, '', 'service'], ['FireflyAsyncLimit', 'Async jobs running, all of Firefly\'s users together', L.FireflyAsyncLimit, '', 'service']] : []),
       ...(L.FireflyUserLimit != null ? [['FireflyUserLimit', 'Requests in progress, one of Firefly\'s users, per task', L.FireflyUserLimit, '', 'service'], ['FireflyUserAsyncLimit', 'Async jobs running, one of Firefly\'s users', L.FireflyUserAsyncLimit, '', 'service']] : []),
       ['QueryMemory', 'Memory, one query', L.QueryMemory, '', 'service'],
       ['QueryTimeout', 'Time, one query', L.QueryTimeout, ' s', 'service'], ['MaxRecLimit', 'Rows, one result', L.MaxRecLimit, '', 'service'],
       ...(L.DownloadLimit != null ? [['DownloadLimit', 'Volume sent to one client in a day', L.DownloadLimit, '', 'service'], ['FireflyDownloadLimit', 'Volume sent to all of Firefly\'s users together in a day', L.FireflyDownloadLimit, '', 'service']] : []),
       ...(L.TotalDownloadLimit != null ? [['TotalDownloadLimit', 'Volume sent to all clients together in a day', L.TotalDownloadLimit, '', 'service'], ['ResultSize', 'Size, one result', L.ResultSize, '', 'service']] : []),
       ...(L.ProcessMemory != null ? [['ProcessMemory', 'Memory, one request\'s process', L.ProcessMemory, '', 'service'], ['WorkAreaAlarmGB', 'Work area size that raises an alarm', L.WorkAreaAlarmGB, ' GB', 'alarm']] : []),
       ...(L.CutoutSize != null ? [['CutoutSize', 'Read of an image, one cutout', L.CutoutSize, '', 'service'], ['PreviewSize', 'Read of an image, one preview', L.PreviewSize, '', 'service']] : []),
       ...(F && F.limit ? [['RateLimit', 'Requests in five minutes, one address (firewall)', F.limit, '', 'firewall'], ['Mode', 'Over that, the firewall', F.mode, '', 'firewall'],
                           ...(F.managed ? [['ManagedRules', 'On a match with one of AWS\'s rule sets, the firewall', F.managed, '', 'firewall']] : []),
                           ['OverallLimit', 'Requests in five minutes, all addresses (firewall)', F.overallLimit, '', 'firewall'],
                           ...(F.overallMode ? [['OverallMode', 'Over that, the firewall', F.overallMode, '', 'firewall']] : [])] : [])];
    limitRows = rows;
    const shown = (r) => r[0] === 'Mode' || r[0] === 'OverallMode' ? (r[2] === 'block' ? (r[0] === 'Mode' ? 'refuses (429)' : 'refuses (503)') : 'only counts') : r[0] === 'ManagedRules' ? (r[2] === 'block' ? 'refuses (403)' : 'only counts') : /DownloadLimit$|^ResultSize$|^CutoutSize$|^PreviewSize$/.test(r[0]) ? (String(r[2]) === '0' ? 'no cap' : esc(String(r[2] ?? '?').replace(/([0-9.]+)([A-Z]+)/, '$1 $2'))) : (/Limit$/.test(r[0]) && r[0] !== 'QueryMemory' ? num(r[2]) : esc(r[2] ?? '?')) + r[3];
    h += '<div class="card gap" id="limits"><h2>Limits in force</h2><table>' +
      rows.map((r) => `<tr><td>${r[1]}${r[4] === 'service' ? ' <span class="restarts" title="A change restarts the service">*</span>' : ''}</td><td class="num" data-limit="${r[0]}">${shown(r)}</td></tr>`).join('') + '</table>' +
      '<p class="note"><span class="restarts">*</span> A change restarts the service on the new setting:  about five minutes, with the old task answering until the new one is ready;  an async job running then is lost.  A change to a limit with no mark takes effect within about a minute and restarts nothing.</p>' +
      `<div class="tools gap"><button id="limedit" ${busyLimits ? 'disabled' : ''}>Change the limits</button><span class="note">Settings of the service's stack, and of the firewall's.  A change here asks CloudFormation to make it, so the stacks stay as the record of what is in force.</span></div></div>`;
    setTimeout(() => { const b = $('#limedit'); if (b) b.onclick = limitEditor; });
    return h;
  },

  async Datasets(fresh) {
    const d = await get('datasets', null, fresh);
    const busy = (d.ingests || []).some((i) => i.status === 'RUNNING' || i.status === 'STARTING') || (d.moves || []).some((m) => m.status === 'RUNNING');
    clearTimeout(VIEW.Datasets.timer);
    if (busy) VIEW.Datasets.timer = setTimeout(() => { if (tab === 'Datasets' && !document.querySelector('#meta, #upbusy')) { delete store['datasets{}']; show(true); } }, 10000);

    let h = d.problem ? `<div class="notice">Table details could not be read from the service:  ${esc(d.problem)}  Sizes below come from the bucket.</div>` : '';
    const moving = (d.moves || []).filter((m) => m.status === 'RUNNING');
    if (moving.length) h += `<div class="notice">In progress:  ${moving.map((m) => esc(m.action + ' ' + m.folder)).join(', ')}.  This page refreshes by itself.</div>`;
    const failed = (d.moves || []).filter((m) => m.status === 'FAILED' && Date.now() / 1000 - m.started < 3600);
    const lost = (d.moves || []).filter((m) => m.status === 'UNKNOWN');
    if (lost.length) h += `<div class="notice">The record of how ${lost.map((m) => esc(m.action + ' ' + m.folder) + ' (' + when(m.started) + ')').join(', ')} ended was lost.  Open the table's Checks to see what is served.</div>`;
    if (failed.length) h += `<div class="notice err">${failed.map((m) => esc(m.action + ' ' + m.folder + ' failed:  ' + m.error)).join('<br>')}</div>`;

    const live = (d.ingests || []).filter((i) => i.status === 'RUNNING' || i.status === 'STARTING');
    const converting = live.filter((i) => i.what !== 'check'), testing = live.filter((i) => i.what === 'check').map((i) => i.folder);
    if (testing.length) h += `<div class="notice">Running the full test of ${testing.map((x) => '<b>' + esc(x) + '</b>').join(', ')}.  It reads every row:  about a minute for a small table, several for a large one.  Nothing served changes.  The page refreshes by itself.</div>`;
    if (converting.length) h += `<div class="notice">Converting ${converting.map((i) => '<b>' + esc(i.folder) + '</b>' + (i.what === 'describe' ? ' (rewritten from the served files)' : '')).join(', ')}.  This takes about a minute for a small table and longer for a large one.  When it finishes, the result appears here, at the top of this page, with a <b>Publish</b> button.  The page refreshes by itself.</div>`;
    h += (d.staged || []).map(stagedCard).join('');

    h += '<div class="card"><h2>Served</h2><div class="scroll"><table><tr><th>Table</th><th class="num">Rows</th><th class="num">Size</th><th class="num">Files</th><th class="num">Columns</th><th>Metadata</th><th>Checks</th><th class="num">Queries, 24 h</th><th>Changed</th><th></th></tr>' +
      d.tables.map((t) => {
        const meta = t.columns == null ? '<span class="note">not served yet</span>' : `<span class="note">${t.noDescription ? num(t.noDescription) + ' lack a description' : 'all described'};  ${num(t.noUnit)} have no unit</span>`;
        const vs = (d.versions || {})[t.folder] || [];
        return `<tr><td>${t.description ? `<a href="#" class="mono" data-desc="${esc(t.table)}" title="Show or hide the description">${esc(t.table)}</a>` : `<span class="mono">${esc(t.table)}</span>`}${t.folder && t.folder !== t.table ? `<div class="note">folder ${esc(t.folder)}</div>` : ''}${t.description ? `<div class="note" style="max-width:34em" data-descof="${esc(t.table)}" ${openDesc.has(t.table) ? '' : 'hidden'}>${esc(t.description)}</div>` : ''}${(d.access || {})[t.folder] ? `<div class="warnText">Private${(d.accessUntil || {})[t.folder] ? ' until ' + esc(d.accessUntil[t.folder]) : ''}:  ${d.access[t.folder].length ? 'groups ' + esc(d.access[t.folder].join(', ')) : 'open to no group'}</div>` : (d.accessEnded || {})[t.folder] ? `<div class="note">Public since ${esc(d.accessEnded[t.folder])}, when its private period ended</div>` : ''}${t.notServedWhy ? `<div class="badText">Not served:  ${esc(t.notServedWhy)}</div>` : t.served === false ? '<div class="warnText">In the bucket, not served yet</div>' : ''}${(t.warnings || []).map((w) => `<div class="warnText">${esc(w)}</div>`).join('')}</td>` +
          `<td class="num">${num(t.rows)}</td><td class="num">${bytes(t.bytes)}</td><td class="num">${num(t.files)}</td><td class="num">${num(t.columns)}</td><td>${meta}</td><td style="white-space:nowrap">${t.checks ? `<a href="#" data-checks="${esc(t.folder)}">${checkSummary(t.checks, testing.includes(t.folder))}</a>` : ''}</td><td class="num">${num(t.queries24h)}</td><td class="note" style="white-space:nowrap">${when(t.modified)}</td>` +
          `<td style="white-space:nowrap">${t.folder ? `<button class="sm" data-meta="${esc(t.table)}" data-folder="${esc(t.folder)}" ${t.columns == null ? 'disabled' : ''}>Edit</button> <button class="sm" data-access="${esc(t.folder)}" data-now="${esc(((d.access || {})[t.folder] || []).join(' '))}" data-until="${esc((d.accessUntil || {})[t.folder] || '')}" ${d.access ? '' : 'disabled'}>Access</button> <button class="sm" data-hide="${esc(t.folder)}">Hide</button> <button class="sm" data-remove="${esc(t.folder)}">Remove</button>` : ''}` +
          (vs.length ? `<div class="note" style="margin-top:4px">${num(vs.length)} earlier version${vs.length === 1 ? '' : 's'}:  ${vs.slice(0, 4).map((v) => `<a href="#" data-restore="${esc(t.folder)}" data-version="${esc(v.version)}">${esc(stampText(v.version))}</a>`).join(', ')}</div>` : '') + '</td></tr>' +
          (t.checks ? `<tr data-checkrow="${esc(t.folder)}" ${openChecks.has(t.folder) ? '' : 'hidden'}><td colspan="10">${checkPanel(t, testing.includes(t.folder))}</td></tr>` : '');
      }).join('') + `</table></div><p class="note">Click a table's name for its description.  Click its checks to see each one, when it was last made and what it found, and to run them again.  ${bytes(d.totalBytes)} in <code>s3://${esc(d.bucket)}/${esc(d.prefix)}/</code>.  The service takes up to five minutes to show a change.  "Remove" keeps the files as an earlier version;  nothing here deletes a served table for good.  "Access" makes a table private to groups, until a date if one is given, or public;  a publish keeps a table's access as it was.</p></div>`;

    h += '<div id="metaslot"></div>';

    const gone = Object.entries(d.versions || {}).filter(([f]) => !d.tables.some((t) => t.folder === f) && !(d.hidden || []).some((x) => x.folder === f));
    if ((d.hidden || []).length || gone.length) {
      h += '<div class="card gap"><h2>Not served</h2><table><tr><th>Folder</th><th>State</th><th class="num">Size</th><th></th></tr>' +
        (d.hidden || []).map((x) => `<tr><td class="mono">${esc(x.folder)}</td><td>hidden</td><td class="num">${bytes(x.bytes)}</td><td><button class="sm" data-unhide="${esc(x.folder)}">Serve again</button></td></tr>`).join('') +
        gone.map(([f, vs]) => `<tr><td class="mono">${esc(f)}</td><td>removed;  ${num(vs.length)} version${vs.length === 1 ? '' : 's'} kept</td><td class="num">${bytes(vs[0].bytes)}</td><td>${vs.slice(0, 3).map((v) => `<button class="sm" data-restore="${esc(f)}" data-version="${esc(v.version)}">Restore ${esc(stampText(v.version))}</button>`).join(' ')}</td></tr>`).join('') + '</table></div>';
    }

    h += '<div class="card gap"><h2>Add a dataset</h2><div class="form">' +
      '<label>File <input type="file" id="ufile" accept=".csv,.parquet,.fits,.fit,.vot,.xml,.votable,.gz,.tbl"></label>' +
      '<label>Table name <input id="uname" size="18" placeholder="my_catalog"></label>' +
      '<label>RA column <input id="ura" size="9" value="ra"></label><label>Dec column <input id="udec" size="9" value="dec"></label></div>' +
      '<div class="form" style="margin-top:10px"><label style="flex:1">Description <input id="udesc" style="width:100%" placeholder="What the table is, shown to users"></label>' +
      '<label>Column list (optional) <input type="file" id="uschema" accept=".csv"></label>' +
      '<label>Time series or astrometry (optional) <input type="file" id="umapping" accept=".json"></label><button id="ugo" class="go">Upload and convert</button></div>' +
      incomingBlock(d) +
      '<p class="note" id="ustate">CSV, Parquet, FITS or VOTable, up to 5 GB from the browser.  Positions must be in degrees.  The column list is a CSV with a header and the columns <code>column_name, datatype, unit, ucd, description</code>;  it gives a CSV file its types and any file its units and descriptions.  The time-series file (JSON, <code>{"timeseries": {...}}</code>) marks a catalog of detections, one row an epoch, and says which columns are time, values and quality;  the service then makes a light curve at any position from it.  The same file may have <code>"astrometry": {...}</code>:  how good the positions are, their epoch and motions, which the match of one object across catalogs uses.  The result goes to staging for you to look at before anything is served.</p></div>';

    h += imageCard(d);

    if ((d.ingests || []).length) {
      h += '<div class="card gap"><h2>Conversions and full tests</h2><table><tr><th>Table</th><th>Kind</th><th>Started</th><th>Took</th><th>State</th><th></th></tr>' +
        d.ingests.map((i) => `<tr><td class="mono">${esc(i.folder)}</td><td>${i.what === 'describe' ? 'rewrite' : i.what === 'check' ? 'full test' : 'new data'}</td><td class="note">${when(i.started)}</td><td class="num">${i.ended ? num(Math.round(i.ended - i.started)) + ' s' : ''}</td>` +
          `<td class="${i.status === 'FAILED' || i.status === 'GONE' ? 'badText' : i.status === 'STAGED' ? 'goodText' : ''}">${esc({STARTING: 'starting', RUNNING: 'running', STAGED: 'finished', FAILED: 'failed', GONE: 'lost'}[i.status] || i.status)}${i.reason ? ' <span class="note">' + esc(i.reason) + '</span>' : ''}</td>` +
          `<td><button class="sm" data-log="${esc(i.task.split('/').pop())}">Log</button></td></tr>`).join('') + '</table><div id="logslot"></div></div>';
    }
    setTimeout(() => wireDatasets(d));
    return h;
  },

  async Cost(fresh) {
    const c = await get('cost', null, fresh);
    const top = Math.max(0.01, ...c.days.map((d) => d.total));
    const names = {};
    c.days.forEach((d) => Object.entries(d.parts).forEach(([k, v]) => { names[k] = (names[k] || 0) + v; }));
    const order = Object.keys(names).sort((a, b) => names[b] - names[a]);
    let h = '<div class="grid g4">' + tile('Today so far', money(c.days[c.days.length - 1].total), 'AWS reports cost hours late') + tile('Yesterday', money((c.days[c.days.length - 2] || {}).total)) +
      tile('This month', money(c.month), c.forecast ? 'forecast ' + money(c.forecast) : '') +
      tile('Alarms', (c.budgets || []).map((b) => money(b.limit) + (b.unit === 'DAILY' ? ' a day' : ' a month')).join('<span class="note">,</span> ') || 'none', 'email when passed;  they stop nothing') + '</div>';
    h += '<div class="card gap"><h2>Cost by day, last two weeks</h2><div class="scroll"><table><tr><th>Day</th><th class="num">Total</th><th style="width:30%"></th>' + order.map((n) => `<th class="num">${esc(short(n))}</th>`).join('') + '</tr>' +
      c.days.slice().reverse().map((d) => `<tr><td>${esc(d.day)}</td><td class="num">${money(d.total)}</td><td><div class="meter"><i style="width:${(100 * d.total / top).toFixed(0)}%"></i></div></td>` +
        order.map((n) => `<td class="num">${d.parts[n] ? Number(d.parts[n]).toFixed(2) : ''}</td>`).join('') + '</tr>').join('') + '</table></div>' +
      `<p class="note">These figures are for the ${esc(c.scope)}, not this project alone.  Read from AWS ${ago(c.at)};  the panel reads Cost Explorer a few times a day because each reading is charged for.</p></div>`;
    return h;
  },

  async Components(fresh) {
    const c = await get('components', null, fresh), v = c.versions || {};
    const up = Object.fromEntries((c.upstream || []).map((u) => [u.repo, u]));
    const tap = c.images.find((i) => i.repo.endsWith('-tap')) || {};
    const firefly = (c.task.containers.find((x) => x.name === 'firefly') || {}).image || '';
    const rows = [
      ['Service code', 'fork commit ' + esc(String((tap.tags || [])[0] || '?').slice(0, 7)), tap.pushed ? 'image built ' + when(tap.pushed) : '', esc(c.stack.sourceRepo || '') + ' @ ' + esc(c.stack.sourceRef || '')],
      ['nexsciTAP', esc(v.nexsciTAP || 'not reported yet'), '', rel(up['Caltech-IPAC/nexsciTAP'], v.nexsciTAP)],
      ['DuckDB', esc(v.duckdb || 'not reported yet'), '', rel(up['duckdb/duckdb'], v.duckdb)],
      ['Python', esc(v.python || 'not reported yet'), '', ''],
      ['pyarrow', esc(v.pyarrow || 'not reported yet'), '', ''],
      ['Firefly', esc(firefly), '', rel(up['Caltech-IPAC/firefly'], null)],
      ['Task', esc(c.task.definition), `${num(c.task.cpu / 1024)} vCPU, ${num(c.task.memory / 1024)} GB`, ''],
      ['Stack', esc(c.stack.name), esc(c.stack.status || ''), 'changed ' + when(c.stack.updated)],
      ['Access', (c.stack.allowed || []).map(esc).join(', '), '', 'address ranges admitted to the service'],
    ];
    let h = '<div class="card"><h2>Components and versions</h2><div class="scroll"><table><tr><th>Piece</th><th>Running</th><th></th><th>Upstream</th></tr>' +
      rows.map((r) => `<tr><td>${r[0]}</td><td class="mono">${r[1]}</td><td class="note">${r[2]}</td><td class="note">${r[3]}</td></tr>`).join('') + '</table></div>' +
      (c.versions ? `<p class="note">Versions as the service reported them at its last start, ${when(v.reported)}.</p>` : '<p class="note">The service reports its own versions (a line starting with <code>TAPV</code>) only from the version that includes this panel\'s changes.</p>') + '</div>';
    h += '<div class="card gap"><h2>Images</h2><table><tr><th>Repository</th><th>Tags on the running image</th><th>Pushed</th></tr>' +
      c.images.map((i) => `<tr><td class="mono">${esc(i.repo)}</td><td class="mono">${esc((i.tags || []).join(', '))}</td><td>${when(i.pushed)}</td></tr>`).join('') + '</table></div>';
    h += '<div class="card gap"><h2>Builds and deployments</h2><table><tr><th class="num">Build</th><th>Started</th><th>Took</th><th>Result</th><th>Commit</th></tr>' +
      c.builds.map((b) => `<tr><td class="num">${esc(b.number)}</td><td>${when(b.started)}</td><td>${b.ended ? num(Math.round((b.ended - b.started) / 60)) + ' min' : 'running'}</td><td class="${b.status === 'SUCCEEDED' ? 'goodText' : b.status === 'IN_PROGRESS' ? '' : 'badText'}">${esc(String(b.status).toLowerCase().replace('_', ' '))}</td><td class="mono">${esc(b.commit)}</td></tr>`).join('') +
      '</table><div class="tools gap"><button id="rebuild">Build a release</button><span class="note">Builds the branch\'s latest commit as a release, for every instance.  About ten minutes.  It changes nothing that runs:  run it here with “Run this one” below.</span></div></div>';
    h += '<div class="card gap"><h2>Earlier images</h2><table><tr><th>Commit</th><th>Built</th><th></th></tr>' +
      (c.earlier || []).map((i) => `<tr><td class="mono">${esc(i.tag)}</td><td>${when(i.pushed)}</td><td>${i.live ? '<span class="goodText">running here</span>' : `<button class="sm" data-back="${esc(i.tag)}">Run this one</button>`}${(i.elsewhere || []).length ? ` <span class="note">also run by ${i.elsewhere.map(esc).join(', ')}</span>` : ''}</td></tr>`).join('') +
      `</table><p class="note">Running a release moves this instance’s own tag (<span class="mono">at-${esc((c.stack || {}).instance || '')}</span>) to it on all three images and restarts the tasks one at a time.  No other instance is touched, and a build moves nothing.</p></div>`;
    setTimeout(() => {
      const r = $('#rebuild'); if (r) r.onclick = () => { if (confirm('Build a release from the latest commit on the branch?\n\nNothing that runs changes;  run the release here afterwards with “Run this one”.')) act({action: 'rebuild'}, (o) => 'Build ' + o.build + ' started.  When it is done, the release appears below.'); };
      document.querySelectorAll('[data-back]').forEach((b) => { b.onclick = () => { if (confirm('Run release ' + b.dataset.back + ' here?\n\nThe tasks restart one at a time;  the service stays up.')) act({action: 'rollback', tag: b.dataset.back}, (o) => 'Now running ' + o.live + (o.restarted ? ';  tasks are restarting.' : '.')); }; });
    });
    return h;
  },

  async Logs(fresh) {
    const p = {minutes: sessionStorage.getItem('logMinutes') || '60', container: sessionStorage.getItem('logContainer') || '', q: sessionStorage.getItem('logQ') || ''};
    const l = await get('logs', p, fresh);
    let h = '<div class="card"><div class="tools"><select id="lc">' + ['', 'tap', 'firefly', 'proxy'].map((c) => `<option value="${c}" ${c === p.container ? 'selected' : ''}>${c || 'all containers'}</option>`).join('') + '</select>' +
      '<select id="lm">' + [[15, 'last 15 minutes'], [60, 'last hour'], [360, 'last 6 hours'], [1440, 'last 24 hours']].map((m) => `<option value="${m[0]}" ${String(m[0]) === String(p.minutes) ? 'selected' : ''}>${m[1]}</option>`).join('') + '</select>' +
      `<input id="lq" placeholder="text to find" value="${esc(p.q)}" size="26"><button id="lgo">Show</button><span class="note">${num(l.found)} lines found, newest ${num(l.lines.length)} shown</span></div>`;
    h += '<div class="log">' + (l.lines.map((x) => `<span class="t">${when(x.at)}</span> <span class="c">${esc(x.container)}</span> ${esc(x.message)}`).join('\n') || 'No lines.') + '</div></div>';
    setTimeout(() => {
      const go = () => { sessionStorage.setItem('logContainer', $('#lc').value); sessionStorage.setItem('logMinutes', $('#lm').value); sessionStorage.setItem('logQ', $('#lq').value); show(true); };
      $('#lgo').onclick = go; $('#lq').onkeydown = (e) => { if (e.key === 'Enter') go(); };
      const box = document.querySelector('.log'); if (box) box.scrollTop = box.scrollHeight;
    });
    return h;
  },
};

VIEW.Watch = async function (fresh) {
  const w = await get('watch', null, fresh);
  const alerting = w.rules.filter((r) => r.state === 'alert');
  let h = alerting.length ? `<div class="notice err"><b>${alerting.length} rule${alerting.length === 1 ? ' is' : 's are'} failing:</b>  ${alerting.map((r) => esc(r.what + ' — ' + (r.detail || ''))).join(';  ')}</div>` : '';
  if (!w.alertsTo) h += '<div class="notice">No address is set to receive alerts.</div>';
  h += '<div class="card"><h2>Rules</h2><div class="scroll"><table><tr><th></th><th>Watching</th><th>Alerts when</th><th>Now</th><th>Since</th></tr>' +
    w.rules.map((r) => `<tr><td><span class="dot ${r.state === 'ok' ? 'ok' : r.state === 'alert' ? 'bad' : ''}"></span></td><td>${esc(r.what)}</td><td class="note">${esc(r.threshold)}</td><td>${r.state === 'unknown' ? '<span class="note">not checked yet</span>' : esc(r.detail || '')}</td><td class="note" style="white-space:nowrap">${r.since ? when(r.since) : ''}</td></tr>`).join('') +
    `</table></div><p class="note">Checked every five minutes, last ${ago(w.checked) || 'never'}.  A rule that starts or stops failing sends one email.  If the checking itself stops for 20 minutes, a separate AWS alarm says so.</p></div>`;

  const rep = w.reports[0];
  const tag = (v) => `<span class="pill ${v === 'quiet' ? 'running' : v === 'look' ? 'starting' : 'down'}">${v === 'quiet' ? 'Quiet' : v === 'look' ? 'Worth a look' : 'Needs action'}</span>`;
  h += '<div class="card gap"><h2>Daily review</h2>';
  if (!rep) h += '<p class="note">No review has been filed yet.  Once a day Claude reads a digest of the previous 24 hours and files a report here.  It can read the digest and write the report, and nothing else.</p>';
  else {
    h += `<p>${tag(rep.verdict)}&ensp;<b>${esc(rep.date)}</b>&ensp;${esc(rep.headline)}</p>` +
      (rep.findings.length ? '<table>' + rep.findings.map((f) => `<tr><td style="white-space:nowrap" class="${f.severity === 'act' ? 'badText' : f.severity === 'look' ? 'warnText' : 'note'}">${esc(f.severity)}</td><td><b>${esc(f.title)}</b><div class="note">${esc(f.detail)}</div></td></tr>`).join('') + '</table>' : '<p class="note">Nothing to report.</p>') +
      `<p class="note">Filed ${when(rep.at)} by ${esc(rep.by)}.  The review reads a day late and can miss things;  it is a second reader, not a guard.</p>`;
    if (w.reports.length > 1) h += '<details class="gap"><summary class="note">Earlier reviews</summary><table>' + w.reports.slice(1).map((r) => `<tr><td style="white-space:nowrap">${esc(r.date)}</td><td>${tag(r.verdict)}</td><td>${esc(r.headline)}</td></tr>`).join('') + '</table></details>';
  }
  h += '</div>';

  const d = w.door;
  h += '<div class="grid g11 gap"><div class="card"><h2>Refused at the door, last 24 hours</h2>' +
    (d.logging ? (d.refused ? `<p>${num(d.refused)} requests from ${num(d.addresses)} address${d.addresses === 1 ? '' : 'es'} outside the allowed ranges.</p><table><tr><th>Address</th><th class="num">Requests</th></tr>${d.top.map((x) => `<tr><td class="mono">${esc(x.who)}</td><td class="num">${num(x.n)}</td></tr>`).join('')}</table>` +
        `<table class="gap"><tr><th>Asked for</th><th class="num">Times</th></tr>${d.paths.map((x) => `<tr><td class="mono q">${esc(x.who)}</td><td class="num">${num(x.n)}</td></tr>`).join('')}</table>` : '<p class="note">None seen.</p>') +
      '<p class="note">From CloudFront\'s own log, which arrives some minutes to an hour late.  The panel\'s check of the door from outside is among them, every five minutes.</p>' : '<p class="note">CloudFront logging is not switched on, so requests refused at the door are not recorded anywhere.</p>') + '</div>';
  h += '<div class="card"><h2>Sent to each client, last 24 hours</h2>' + (w.volume.length ? `<table><tr><th>Client</th><th class="num">Sent</th></tr>${w.volume.map((x) => `<tr><td class="mono">${esc(x.who)}</td><td class="num">${bytes(x.n)}</td></tr>`).join('')}</table>` : '<p class="note">Nothing yet.</p>') +
    (w.refusedByLimits.length ? `<table class="gap"><tr><th>Refused by the limits</th><th class="num">Requests</th></tr>${w.refusedByLimits.map((x) => `<tr><td class="mono">${esc(x.who)}</td><td class="num">${num(x.n)}</td></tr>`).join('')}</table>` : '') +
    '<p class="note">"firefly" is Firefly, on behalf of all of its users;  "panel" is this panel.</p></div></div>';

  h += '<div class="card gap"><h2>Alerts</h2>' + (w.log.length ? '<table><tr><th>When</th><th>Rule</th><th></th><th>What was seen</th></tr>' + w.log.map((a) => `<tr><td class="note" style="white-space:nowrap">${when(a.at)}</td><td>${esc((w.rules.find((r) => r.name === a.rule) || {}).what || a.rule)}</td><td class="${a.state === 'alert' ? 'badText' : 'goodText'}">${a.state === 'alert' ? 'alert' : 'cleared'}</td><td class="note">${esc(a.detail)}</td></tr>`).join('') + '</table>' : '<p class="note">None so far.</p>') + '</div>';
  return h;
};
// A question with fields of its own, where prompt() has one line of text.  check(form) says what is wrong with the
// answer, or nothing;  the question stays until it is right.  Resolves to the form, or null if it was cancelled.
function question(title, inside, button, check) {
  return new Promise((done) => {
    const d = document.createElement('dialog');
    d.className = 'ask';
    d.innerHTML = `<form method="dialog"><h2>${esc(title)}</h2>${inside}<p class="badText" data-wrong hidden></p>` +
      `<div class="form gap"><button class="go" value="ok">${esc(button)}</button><button type="button" data-cancel>Cancel</button></div></form>`;
    document.body.appendChild(d);
    const form = d.querySelector('form'), end = (v) => { d.close(); d.remove(); done(v); };
    d.querySelector('[data-cancel]').onclick = () => end(null);
    // Ticking a group is choosing "only these groups" (askAccess).
    form.onchange = (e) => { if (e.target.name === 'group' && e.target.checked && form.who) form.who.value = 'some'; };
    d.oncancel = (e) => { e.preventDefault(); end(null); };
    form.onsubmit = (e) => {
      e.preventDefault();
      const wrong = check ? check(form) : '';
      const w = d.querySelector('[data-wrong]'); w.hidden = !wrong; w.textContent = wrong || '';
      if (!wrong) end(form);
    };
    d.showModal();
  });
}
// The groups there are, each with a box to tick and what it is for.  One that is named and no longer exists is shown
// as what it is, unticked:  it opens nothing to anyone.
function pickGroups(groups, chosen) {
  const have = groups.filter((g) => g.inPool), gone = chosen.filter((c) => !have.some((g) => g.name === c));
  return (have.length ? '<div class="picks">' + have.map((g) => `<label><input type="checkbox" name="group" value="${esc(g.name)}" ${chosen.includes(g.name) ? 'checked' : ''}> <span class="mono">${esc(g.name)}</span>` +
      `${g.description ? ` <span class="note">${esc(g.description)}</span>` : ''}</label>`).join('') + '</div>'
    : '<p class="note">There are no groups yet.  Make one under Groups on the People tab.</p>') +
    (gone.length ? `<p class="warnText">No longer a group, and left out when you save:  ${esc(gone.join(', '))}.</p>` : '');
}
const picked = (form) => Array.from(form.querySelectorAll('input[name=group]:checked')).map((b) => b.value);
// Who may see a table:  everyone, or the groups ticked, and until when.  chosen:  null for a new table, which has no answer yet.
async function askAccess(title, chosen, until, button) {
  let groups;
  try { groups = (await get('people')).access.groups; } catch (e) { toast('The groups could not be read:  ' + e.message); return null; }
  const is = (v) => (chosen && (chosen.length ? 'some' : 'all') === v ? 'checked' : '');
  const form = await question(title,
    `<div class="picks"><label><input type="radio" name="who" value="all" ${is('all')}> Everyone who can reach the service</label>` +
    `<label><input type="radio" name="who" value="some" ${is('some')}> Only people in these groups</label></div>` +
    `<fieldset data-some>${pickGroups(groups, chosen || [])}` +
    `<p><label>Private until <input type="date" name="until" value="${esc(until || '')}"></label> <span class="note">Empty for no end.  From 00:00 UTC that day the table is public to everyone, by itself.</span></p></fieldset>` +
    '<p class="note">To everyone else a private table does not exist:  not listed, and refused as unknown.  The service sees a change within about five minutes.</p>', button,
    (f) => (!f.who.value ? 'Say who may see it.' : f.who.value === 'some' && !picked(f).length ? 'Tick at least one group, or choose everyone.' : ''));
  return form && (form.who.value === 'all' ? {groups: [], until: ''} : {groups: picked(form), until: form.until.value});
}
const opened = (a) => (a.groups.length ? `open to ${a.groups.join(', ')} only${a.until ? ', until ' + a.until : ''}` : 'open to everyone');

// ---- People:  the service's accounts and every access token (panel.py, view_people) ----
const PERSON_STATE = {FORCE_CHANGE_PASSWORD: 'invited, not signed in yet', CONFIRMED: 'signed in', RESET_REQUIRED: 'must reset the password'};
// A year on from an account's last day, or from today if that is later:  what a renewal suggests.
const yearFrom = (x) => {
  const last = x.until ? Date.parse(x.until) : 0, day = 86400e3;
  return new Date(Math.min(Math.max(last || 0, Date.now()) + 365 * day, Date.now() + 730 * day)).toISOString().slice(0, 10);
};
const ymd = (t) => t ? new Date(t * 1000).toLocaleDateString('en-CA') : '';     // year-month-day, local
VIEW.People = async function (fresh) {
  const p = await get('people', null, fresh);
  if (!p.configured) return '<div class="notice">The panel is not told of the people\'s pool or the store of tokens.  Deploy the panel again after stack aiab-people exists (deploy.sh finds both).</div>';
  const count = {};
  p.tokens.forEach((t) => { if (!t.expired) count[t.user] = (count[t.user] || 0) + 1; });
  setTimeout(() => {
    const inv = $('#pinvite');
    if (inv) inv.onclick = () => {
      const email = $('#pemail').value.trim(), groups = picked($('#pinvitegroups')), until = $('#puntil').value;
      if (!email) { toast('Give the email address first.'); return; }
      if (!confirm(`Invite ${email}${groups.length ? ' into ' + groups.join(', ') : ', in no group'}, until ${until || 'a year from today'}?\n\nCognito emails them a temporary password, good for seven days, and the address of the account page.`)) return;
      act({action: 'people', do: 'invite', email, groups, until}, (o) => `Invited ${o.invited}, until ${o.until}.  The email is on its way.`);
    };
    document.querySelectorAll('[data-pgroups]').forEach((b) => { b.onclick = async () => {
      const email = b.dataset.pgroups, was = b.dataset.now.split(' ').filter(Boolean);
      const form = await question(`Groups of ${email}`, pickGroups(p.access.groups, was) +
        '<p class="note">A group decides which private tables they see, and nothing else.  Their access tokens get the new groups at once.  Their sign-in ends, so they sign in again.</p>', 'Save');
      if (!form) return;
      const groups = picked(form);
      if (groups.slice().sort().join(' ') === was.slice().sort().join(' ')) return;
      act({action: 'people', do: 'groups', email, groups}, (o) => `${o.email}:  ${o.groups.join(', ') || 'no groups'}.  ${o.tokens} token${o.tokens === 1 ? '' : 's'} changed.`);
    }; });
    const WORDS = (v) => `<p><label>What it is for<br><input name="words" maxlength="200" value="${esc(v)}" style="width:100%" placeholder="Colleagues trying the pilot, December 2026"></label></p>`;
    const ng = $('#pnewgroup');
    if (ng) ng.onclick = async () => {
      const form = await question('Create a group', '<p><label>Name<br><input name="name" maxlength="40" autocomplete="off" placeholder="hops_team" style="width:100%"></label></p>' + WORDS('') +
        '<p class="note">Letters, digits, _ and -.  A group cannot be renamed later, only described anew or deleted.  It opens nothing until a table is opened to it (Datasets, Access).</p>', 'Create',
        (f) => (!/^[A-Za-z0-9_-]{1,40}$/.test(f.elements.name.value.trim()) ? 'A name has only letters, digits, _ and -, at most 40 of them.' : !f.words.value.trim() ? 'Say in a few words what the group is for.' : ''));
      if (form) act({action: 'people', do: 'newgroup', group: form.elements.name.value.trim(), description: form.words.value.trim()}, (o) => `Made the group ${o.group}.`);
    };
    document.querySelectorAll('[data-pdescribe]').forEach((b) => { b.onclick = async () => {
      const form = await question(`The group ${b.dataset.pdescribe}`, WORDS(b.dataset.words), 'Save', (f) => (f.words.value.trim() ? '' : 'Say in a few words what the group is for.'));
      if (form && form.words.value.trim() !== b.dataset.words) act({action: 'people', do: 'describegroup', group: b.dataset.pdescribe, description: form.words.value.trim()}, (o) => `Described ${o.group}.`);
    }; });
    document.querySelectorAll('[data-puntil]').forEach((b) => { b.onclick = () => {
      const email = b.dataset.puntil, off = b.dataset.off === '1';
      const day = prompt(`The last day the account of ${email} is good for (YYYY-MM-DD).  It has ${b.dataset.now || 'none'}.\n\n${off ? 'It is switched off, and this switches it on again, with its groups, password and authenticator.  They make their access tokens anew.' : 'On the day after, it is switched off and kept, and their tokens and sign-ins end.  A token that would outlast the new day is cut to it.'}`, b.dataset.next);
      if (day === null || !day.trim() || (day.trim() === b.dataset.now && !off)) return;
      act({action: 'people', do: 'until', email, until: day.trim()}, (o) => `${o.email} is good until ${o.until}${o.switchedOn ? ', and switched on again' : ''}.${o.cut ? `  ${o.cut} cut short.` : ''}`);
    }; });
    document.querySelectorAll('[data-presend]').forEach((b) => { b.onclick = () => {
      if (confirm(`Send ${b.dataset.presend} the invitation again, with a new temporary password?`)) act({action: 'people', do: 'resend', email: b.dataset.presend}, (o) => `Invitation sent again to ${o.reinvited}.`);
    }; });
    document.querySelectorAll('[data-papp]').forEach((b) => { b.onclick = () => {
      const email = b.dataset.papp;
      if (prompt(`Take off the authenticator app of ${email}, for a lost phone?  Their sign-ins end, and at the next one they add a new app.  Their access tokens go on working.\n\nUntil they have added it, their password alone lets someone in:  be sure that it is they who ask, and have them do it at once.\n\nType their email address to confirm.`) !== email) { toast('Not changed.'); return; }
      act({action: 'people', do: 'newapp', email, confirm: email}, (o) => `${o.newapp} adds a new authenticator at the next sign-in.`);
    }; });
    document.querySelectorAll('[data-premove]').forEach((b) => { b.onclick = () => {
      const email = b.dataset.premove;
      if (prompt(`Remove ${email}?  Their account goes, and every token of theirs is revoked.  This cannot be undone.\n\nType their email address to confirm.`) !== email) { toast('Not removed.'); return; }
      act({action: 'people', do: 'remove', email, confirm: email}, (o) => `Removed ${o.removed} and ${o.tokens} token${o.tokens === 1 ? '' : 's'}.`);
    }; });
    const rs = $('#prestore');
    if (rs) rs.onclick = () => {
      const day = prompt('Put back the tokens of the backup that the store does not hold?\n\nNothing in the store is changed, and a token past its end stays out.  A token revoked after the copy was made comes back with it.\n\nGive a day (YYYY-MM-DD) to use that day\'s copy, or leave this empty for the latest.', '');
      if (day === null) return;
      if (prompt('Type the word restore to confirm.') !== 'restore') { toast('Nothing put back.'); return; }
      act({action: 'people', do: 'restoretokens', confirm: 'restore', day: day.trim()}, (o) => `Put back ${o.restored} of the ${o.of} tokens in the backup of ${o.day}.  The door knows them within about a minute.`);
    };
    document.querySelectorAll('[data-pend]').forEach((b) => { b.onclick = () => {
      if (confirm(`End session ${b.dataset.pend} of ${b.dataset.of}?  That browser is anonymous to the service within about a minute, until they sign in again.`)) act({action: 'people', do: 'endsession', id: b.dataset.pend}, (o) => `Ended session ${o.ended} of ${o.of}.`);
    }; });
    document.querySelectorAll('[data-pdelgroup]').forEach((b) => { b.onclick = () => {
      if (confirm(`Delete the group ${b.dataset.pdelgroup}?  Nobody is in it and no table is open to it.`)) act({action: 'people', do: 'delgroup', group: b.dataset.pdelgroup}, (o) => `Deleted the group ${o.deleted}.`);
    }; });
    document.querySelectorAll('[data-prevoke]').forEach((b) => { b.onclick = () => {
      if (confirm(`Revoke token ${b.dataset.prevoke} of ${b.dataset.of}?  Whatever uses it is refused within about a minute.`)) act({action: 'people', do: 'revoke', id: b.dataset.prevoke}, (o) => `Revoked ${o.revoked} of ${o.of}.`);
    }; });
  });
  const people = p.people.length ? '<div class="scroll"><table><tr><th>Person</th><th>State</th><th>Groups</th><th class="num">Tokens in force</th><th>Invited</th><th>Good until</th><th></th></tr>' +
    p.people.map((x) => `<tr><td class="mono">${esc(x.email)}</td><td>${x.enabled ? esc(PERSON_STATE[x.status] || x.status) : `<span class="warnText">${x.ends && x.ends * 1000 < Date.now() ? 'ended, switched off' : 'switched off'}</span>`}</td>` +
      `<td class="mono">${esc(x.groups.join(', ')) || '<span class="note">none</span>'}</td><td class="num">${count[x.email] || 0}</td><td class="note" style="white-space:nowrap">${ymd(x.created)}</td><td class="${x.ends && x.ends * 1000 - Date.now() > 30 * 86400e3 ? 'note' : 'warnText'}" style="white-space:nowrap">${esc(x.until) || 'no date:  give one'}</td>` +
      `<td style="white-space:nowrap"><button class="sm" data-pgroups="${esc(x.email)}" data-now="${esc(x.groups.join(' '))}">Groups</button> <button class="sm" data-puntil="${esc(x.email)}" data-now="${esc(x.until)}" data-next="${yearFrom(x)}" data-off="${x.enabled ? 0 : 1}">${x.enabled ? 'Good until' : 'Renew'}</button>` +
      `${x.status === 'FORCE_CHANGE_PASSWORD' ? ` <button class="sm" data-presend="${esc(x.email)}">Invite again</button>` : ` <button class="sm" data-papp="${esc(x.email)}">New authenticator</button>`} <button class="sm" data-premove="${esc(x.email)}">Remove</button></td></tr>`).join('') + '</table></div>'
    : '<p class="note">No one has an account yet.</p>';
  const tokens = p.tokens.length ? '<div class="scroll"><table><tr><th>Owner</th><th>Name</th><th>Groups</th><th>Made</th><th>Good until</th><th>Hash begins</th><th></th></tr>' +
    p.tokens.map((t) => `<tr><td class="mono">${esc(t.user)}</td><td>${esc(t.name)}</td><td class="mono">${esc((t.groups || []).join(', '))}</td><td class="note" style="white-space:nowrap">${ymd(t.made)}</td>` +
      `<td class="${t.expired ? 'badText' : 'note'}" style="white-space:nowrap">${t.expired ? 'expired ' : ''}${ymd(t.until)}</td><td class="mono">${esc(t.id)}</td>` +
      `<td><button class="sm" data-prevoke="${esc(t.id)}" data-of="${esc(t.user)}">Revoke</button></td></tr>`).join('') + '</table></div>'
    : '<p class="note">No access tokens.</p>';
  const warn = (w) => (w || []).map((x) => `<div class="warnText">${esc(x)}</div>`).join('');
  const a = p.access || {groups: [], tables: []};
  const few = (list) => list.length ? esc(list.slice(0, 4).join(', ')) + (list.length > 4 ? `, and ${list.length - 4} more` : '') : '<span class="note">nobody</span>';
  const privateTables = a.tables.length ? '<div class="scroll"><table><tr><th>Private table</th><th>Open to the groups</th><th>People who can see it</th><th>Private until</th><th></th></tr>' +
    a.tables.map((t) => `<tr><td class="mono">${esc(t.table)}</td><td class="mono">${esc(t.groups.join(', ')) || '<span class="note">none</span>'}</td><td class="mono">${few(t.people)}</td><td class="note">${t.until ? esc(t.until) : 'no end'}</td><td>${warn(t.warnings)}</td></tr>`).join('') + '</table></div>'
    : '<p class="note">No table is private:  every served table is open to everyone who can reach the service.</p>';
  const groupRows = a.groups.length ? '<div class="scroll"><table><tr><th>Group</th><th>What it is for</th><th>People in it</th><th>Tables it opens</th><th class="num">Tokens</th><th class="num">Sessions</th><th></th><th></th></tr>' +
    a.groups.map((g) => `<tr><td class="mono">${esc(g.name)}</td><td>${esc(g.description || '') || '<span class="note">not said</span>'}</td><td class="mono">${few(g.people)}</td><td class="mono">${esc(g.tables.join(', ')) || '<span class="note">none</span>'}</td>` +
      `<td class="num">${num(g.tokens)}</td><td class="num">${num(g.sessions)}</td><td>${warn(g.warnings)}</td>` +
      `<td style="white-space:nowrap">${g.inPool ? `<button class="sm" data-pdescribe="${esc(g.name)}" data-words="${esc(g.description || '')}">Describe</button>` : ''}${g.inPool && !g.people.length && !g.tables.length ? ` <button class="sm" data-pdelgroup="${esc(g.name)}">Delete</button>` : ''}</td></tr>`).join('') + '</table></div>'
    : '<p class="note">No groups yet.</p>';
  const sessions = (p.sessions || []).length ? '<div class="scroll"><table><tr><th>Person</th><th>Groups</th><th>Good until</th><th>Hash begins</th><th></th></tr>' +
    p.sessions.map((x) => `<tr><td class="mono">${esc(x.user)}</td><td class="mono">${esc((x.groups || []).join(', '))}</td><td class="note" style="white-space:nowrap">${when(x.until)}</td><td class="mono">${esc(x.id)}</td>` +
      `<td><button class="sm" data-pend="${esc(x.id)}" data-of="${esc(x.user)}">End</button></td></tr>`).join('') + '</table></div>'
    : '<p class="note">Nobody\'s browser is signed in to the service now.</p>';
  const ACT = {list: 'looked at their tokens', make: 'made a token', revoke: 'revoked a token', session: 'signed in (a browser session)', endsession: 'signed out', end: 'signed out', handoff: 'asked for a sign-in code', redeem: 'used a sign-in code'};
  const activity = p.activity === null ? '<p class="note">The panel is not told of the store keeper\'s log.</p>'
    : (p.activity || []).length ? '<div class="scroll"><table><tr><th>When</th><th>Person</th><th>From</th><th>What</th><th></th></tr>' +
      p.activity.slice(0, 60).map((x) => `<tr><td class="note" style="white-space:nowrap">${when(x.at)}</td><td class="mono">${esc(x.who) || '<span class="note">not signed in</span>'}</td><td class="mono">${esc(x.addr)}</td>` +
        `<td>${esc(ACT[x.act] || x.act)}</td><td class="${x.status >= 400 ? 'badText' : 'note'}">${x.status >= 400 ? 'refused (' + esc(x.status) + ')' : ''}</td></tr>`).join('') + '</table></div>' +
      (p.activity.length > 60 ? `<p class="note">The latest 60 of ${num(p.activity.length)}.</p>` : '')
    : '<p class="note">Nothing on the account page in the last 24 hours.</p>';
  const bk = p.backup;
  const backup = p.backupProblem ? `<p class="note warnText">${esc(p.backupProblem)}</p>`
    : !bk ? '<p class="note">No backup has been made yet;  the timer makes one within five minutes.</p>'
    : `<p>The latest copy was made ${when(bk.at)} and holds ${num(bk.tokens)} token${bk.tokens === 1 ? '' : 's'}.  There are copies for ${num(bk.days.length)} day${bk.days.length === 1 ? '' : 's'}${bk.days.length ? ' (' + esc(bk.days[0]) + ' to ' + esc(bk.days[bk.days.length - 1]) + ')' : ''}.</p>` +
      (bk.missing ? `<p class="warnText">${num(bk.missing)} token${bk.missing === 1 ? '' : 's'} of that copy ${bk.missing === 1 ? 'is' : 'are'} not in the store now:  revoked since it was made, or lost with the store.</p>` : '') +
      '<div class="form"><button id="prestore">Put back tokens from the backup</button></div>';
  return '<div class="card"><h2>Invite a person</h2><div class="form"><input id="pemail" type="email" placeholder="name@example.edu" style="min-width:18em">' +
    '<label class="note">Good until <input id="puntil" type="date" value="' + yearFrom({}) + '"></label></div>' +
    '<div id="pinvitegroups"><span class="note">Groups, if any:</span>' + pickGroups(a.groups, []) + '</div><div class="form"><button id="pinvite" class="go">Invite</button></div>' +
    '<p class="note">Cognito emails them a temporary password, good for seven days.  They sign in on the service\'s account page (/account/), choose their own password, and make their own access tokens there.  The sign-in has them add an authenticator app, which every account needs.  Groups are what a private table is opened to (Datasets, Access).</p></div>' +
    `<div class="card gap"><h2>People (${num(p.people.length)})</h2>${people}<p class="note">An account ends by itself after its last day:  it is switched off and kept, its tokens and sign-ins end, and \'Renew\' brings it back.  You have an email two weeks before and on the day.  Remove a person who has left, and an invitation never taken up.</p></div>` +
    `<div class="card gap"><h2>Who can see what</h2>${a.problem ? `<p class="note warnText">${esc(a.problem)}</p>` : ''}${privateTables}<h3 style="margin-top:1em">Groups</h3>${groupRows}<div class="form gap"><button id="pnewgroup">Create group</button></div>` +
    '<p class="note">A private table is seen by the people in any of its groups, and by nobody else.  A group can be deleted once nobody is in it and no table is open to it.  Set a table\'s groups in Datasets (Access), a person\'s groups above.</p></div>' +
    `<div class="card gap"><h2>Browser sessions (${num((p.sessions || []).length)})</h2>${sessions}` +
    '<p class="note">A session starts when a person signs in on the account page and lasts eight hours.  Ending one makes that browser anonymous to the service within about a minute.</p></div>' +
    `<div class="card gap"><h2>Access tokens (${p.tokens.filter((t) => !t.expired).length} in force)</h2>${tokens}` +
    '<p class="note">Every token the service\'s door knows, made on the account page or with tools/access_token.py.  Only its hash is kept;  a token cannot be shown again.  Removing a person revokes their tokens.</p></div>' +
    `<div class="card gap"><h2>Backup of the access tokens</h2>${backup}` +
    '<p class="note">The tokens live only in the store the service\'s door reads, which goes if the service\'s stack is ever deleted or replaced.  The panel copies them to its own bucket when they change and once a day, and keeps 35 days.  Only what the store holds is copied (a hash, never a token).  Sessions are not copied:  people sign in again.</p></div>' +
    `<div class="card gap"><h2>On the account page, last 24 hours</h2>${p.activityProblem ? `<p class="note warnText">${esc(p.activityProblem)}</p>` : ''}${activity}` +
    '<p class="note">Sign-ins, and tokens made and revoked, from the store keeper\'s own record.  Queries are in Activity.</p></div>';
};
VIEW.Record = async function (fresh) {
  const r = await get('record', null, fresh);
  return '<div class="card"><h2>Record of controls used</h2>' + (r.entries.length ? '<div class="scroll"><table><tr><th>When</th><th>From</th><th>Control</th><th>Detail</th></tr>' +
    r.entries.map((e) => `<tr><td class="note" style="white-space:nowrap">${when(e.at)}</td><td class="mono">${esc(e.who)}</td><td>${esc(e.action)}</td><td class="mono q">${esc(detail(e))}</td></tr>`).join('') + '</table></div>' : '<p class="note">No control has been used yet.</p>') +
    '<p class="note">A control is recorded by who was signed in and the address it came from;  entries from before sign-in was added show the address alone.  "schedule" is the panel\'s own timer.</p></div>';
};
function detail(e) {
  const d = e.detail || {};
  if (d.before !== undefined && d.after !== undefined && typeof d.before !== 'object') return d.before + ' \u2192 ' + d.after + (d.why === 'schedule' ? '  (by the schedule)' : '');
  return JSON.stringify(d);
}
const DAYS = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'];
function reachCard(s) {
  const r = s.reach || {};
  if (r.error) return `<div class="card gap"><h2>Who may reach the service</h2><p class="note warnText">${esc(r.error)}</p></div>`;
  setTimeout(() => {
    const add = $('#radd');
    if (add) add.onclick = () => {
      const range = $('#rrange').value.trim(), note = $('#rnote').value.trim();
      if (!range || !note) { toast('Give the range, and what it is for.'); return; }
      const cidr = range.includes('/') ? range : range + '/32';
      if (!confirm(`Let ${cidr} reach the service, as ${HOME()}'s addresses do?\n\nAnyone there may then search and download without signing in, within the limits for each address.  The door has it within about a minute.\n\nFor:  ${note}`)) return;
      act({action: 'reach', do: 'add', range, note, confirm: cidr}, () => `${cidr} let in.  The door has it within about a minute.`);
    };
    document.querySelectorAll('[data-rdrop]').forEach((b) => { b.onclick = () => {
      const cidr = b.dataset.rdrop;
      if (confirm(`Take ${cidr} away?  The door stops letting it in within about a minute.`)) act({action: 'reach', do: 'drop', range: cidr}, () => `${cidr} taken away.`);
    }; });
    const open = $('#ropen');
    if (open) open.onclick = () => {
      const hours = +$('#rhours').value, note = $('#rwhy').value.trim();
      if (!note) { toast('Say what the opening is for.'); return; }
      if (!confirm(`Open the service to people OUTSIDE ${HOME()} who sign in, for ${hours >= 24 ? hours / 24 + ' day(s)' : hours + ' hour(s)'}?\n\nWithout a sign-in nobody outside gets in.  It closes by itself, and you are emailed when it opens and closes.\n\nFor:  ${note}`)) return;
      act({action: 'reach', do: 'open', hours, note, confirm: 'open'}, () => 'Outside access is open.  The door has it within about a minute.');
    };
    const close = $('#rclose');
    if (close) close.onclick = () => { if (confirm('Close outside access now?')) act({action: 'reach', do: 'close'}, () => 'Outside access closed.  The door has it within about a minute.'); };
  });
  const ranges = r.ranges || [], inStore = r.inStore || [];
  const differs = ranges.map((x) => x.cidr).join(' ') !== inStore.join(' ');
  let h = '<div class="card gap"><h2>Who may reach the service</h2>';
  h += `<p class="note">Always, without a sign-in:  ${(r.fixed || []).map((c) => `<span class="mono">${esc(c)}</span>`).join(' and ')} (${esc(HOME())};  the service's stack).  The control panel itself has ranges of its own.</p>`;
  h += '<table><tr><th>Also let in</th><th>For</th><th>Added</th><th></th></tr>' +
    (ranges.length ? ranges.map((x) => `<tr><td class="mono">${esc(x.cidr)}</td><td>${esc(x.note)}</td><td class="note">${when(x.at)}, ${esc(x.by)}</td><td><button data-rdrop="${esc(x.cidr)}">Take away</button></td></tr>`).join('')
                   : '<tr><td colspan="4" class="note">No other range.</td></tr>') + '</table>';
  if (differs) h += `<p class="note warnText">The door's store holds ${inStore.length ? inStore.map(esc).join(', ') : 'no range'}, which is not this list.  Adding or taking away a range writes the list again.</p>`;
  h += `<div class="form"><input id="rrange" placeholder="128.149.0.0/16" size="18"><input id="rnote" placeholder="What it is for, e.g. JPL, for the testers there" style="flex:1;min-width:16em" maxlength="120"><button id="radd">Let it in</button></div>`;
  h += `<p class="note">A range as wide as /${num(r.widest || 12)} at most, ${num(r.most || 20)} in all.  Everyone at such an address comes in as from ${esc(HOME())}:  no sign-in, the same limits for each address.  To find an organization's ranges, look up its name at ARIN (search.arin.net), or ask its network people.</p>`;
  h += '<h3>Outside access, with a sign-in</h3>';
  if (r.mode === 'on') h += '<p class="note">Open all the time, by the service\'s stack (<span class="mono">OutsideAccess=on</span>).</p>';
  else if (r.mode !== 'panel') h += '<p class="note">Closed, and the panel cannot open it:  the service\'s stack has <span class="mono">OutsideAccess=off</span>.  <span class="mono">tools/stack-set.sh OutsideAccess=panel</span> lets this card open it for a time;  that alone opens nothing.</p>';
  else if (r.open) h += `<p class="note warnText"><b>Open</b> until ${when(r.open.until)}, opened ${when(r.open.at)} by ${esc(r.open.by)}:  ${esc(r.open.note)}.  It closes by itself then.</p><div class="form"><button id="rclose">Close it now</button></div>`;
  else h += `<p class="note">Closed.  Anyone outside ${esc(HOME())} is refused.</p>` +
    '<div class="form"><select id="rhours"><option value="1">for 1 hour</option><option value="4">for 4 hours</option><option value="8">for 8 hours</option><option value="24" selected>for a day</option><option value="72">for 3 days</option><option value="168">for a week</option><option value="336">for 2 weeks</option></select>' +
    `<input id="rwhy" placeholder="What for, e.g. the testers away from ${esc(HOME())}" style="flex:1;min-width:16em" maxlength="120"><button id="ropen">Open it</button></div>` +
    '<p class="note">Opened, a person outside comes in only with an account\'s sign-in or access token;  anyone else gets the sign-in page, or 401.  There is no way here to let the whole world in without a sign-in.</p>';
  return h + '</div>';
}
function bannerCard(s) {
  const b = s.banner || {}, most = Math.floor(Number(s.bannerMost)) || 300;
  setTimeout(() => {
    const save = $('#bsave'); if (!save) return;
    const text = $('#btext'), left = $('#bleft');
    const count = () => { left.textContent = `${text.value.length} of ${most}`; };
    text.oninput = count; count();
    save.onclick = () => {
      const message = text.value.trim();
      if (!message) { toast('Write the notice first, or use "Take it away".'); return; }
      if (!confirm('Show this notice to everyone who uses the service?\n\n' + message)) return;
      act({action: 'banner', message, level: $('#blevel').value},
        (o) => o.paused ? 'Notice set.  The service is in standby, so it is on the paused page now.' : 'Notice set.  The pages show it within about a minute.');
    };
    const clear = $('#bclear');
    if (clear) clear.onclick = () => { if (confirm('Take the notice away?  It leaves the pages within about a minute.')) act({action: 'banner', message: ''}, () => 'Notice taken away.  It leaves the pages within about a minute.'); };
  });
  const now = b.error ? `<p class="note warnText">The notice could not be read:  ${esc(b.error)}</p>`
    : b.message ? `<p class="note">Showing now, set ${when(b.set)}.  The Record says by whom.</p>`
    : '<p class="note">No notice is showing.</p>';
  return '<div class="card gap"><h2>Notice to users</h2>' + now +
    `<div class="form"><textarea id="btext" rows="2" maxlength="${most}" style="flex:1;min-width:20em" placeholder="For example:  The archive will be unavailable on Thursday from 9 to 11 am Pacific for maintenance.">${esc(b.message || '')}</textarea></div>` +
    `<div class="form"><select id="blevel"><option value="info" ${b.level === 'warn' ? '' : 'selected'}>Information (blue)</option><option value="warn" ${b.level === 'warn' ? 'selected' : ''}>Warning (amber)</option></select>` +
    `<span class="note" id="bleft"></span><button id="bsave">Show this notice</button>${b.message ? '<button id="bclear">Take it away</button>' : ''}</div>` +
    '<p class="note">A strip across the top of the front page, the examples page and Firefly, as plain text.  In standby it is on the paused page.  It is not sent to TAP clients such as pyvo or TOPCAT.</p></div>';
}
// The instance's look (INSTANCES-DESIGN.md):  what the front page, the examples page and the account page
// show of it.  Logos and links are written one to a line, "picture | words | https link".
async function lookCard() {
  const slot = $('#lookslot'); if (!slot) return;
  let L;
  try { L = await api('look'); } catch (e) { slot.innerHTML = `<div class="card gap"><h2>Look</h2><p class="note warnText">The look could not be read:  ${esc(e.message)}</p></div>`; return; }
  const b = L.brand || {}, c = b.colors || {}, lim = (L.limits || {}).text || {};
  const lines = (list) => (list || []).map((g) => [g.file, g.alt || '', g.href || '', g.size || ''].join(' | ').replace(/( \| )+$/, '')).join('\n');
  const field = (k, label, rows) => `<label class="d" style="display:block;margin:.4em 0">${label}<br>` + (rows
    ? `<textarea id="lk_${k}" rows="${rows}" maxlength="${lim[k] || 600}" style="width:100%">${esc(b[k] || '')}</textarea>`
    : `<input id="lk_${k}" maxlength="${lim[k] || 80}" style="width:100%" value="${esc(b[k] || '')}">`) + '</label>';
  const color = (k, label) => `<label class="d">${label} <input id="lc_${k}" placeholder="#rrggbb" size="8" value="${esc(c[k] || '')}"></label>`;
  slot.innerHTML = `<div class="card gap"><h2>Look</h2>` +
    `<p class="note">How the instance <span class="mono">${esc(L.instance || '')}</span> looks to its users:  its title, words, colors and logos on the front page, the examples page and the account page.  Empty fields keep the page's own words.  ${L.brand ? '' : 'No look is set:  the pages show the pilot\u2019s.'}</p>` +
    field('title', 'Title') + field('tagline', 'What it is (under the title)', 2) + field('status', 'Who may use it, and when', 2) +
    field('credit', 'Credit line (at the foot)', 2) + field('homeName', 'What the always-admitted addresses are called (e.g. Caltech)') +
    field('exampleTable', 'The table the pages\' examples ask (empty:  allwise, the pilot\'s)') +
    `<div class="form">${color('dark', 'Dark')}${color('accent', 'Accent')}${color('link', 'Links')}${color('background', 'Background')}</div>` +
    `<label class="d" style="display:block;margin:.4em 0">Header logos, left then right (picture | words | link | small or large)<br><textarea id="lk_header" rows="2" style="width:100%">${esc(lines(b.header))}</textarea></label>` +
    `<label class="d" style="display:block;margin:.4em 0">Footer logos (picture | words | link | small or large)<br><textarea id="lk_footer" rows="3" style="width:100%">${esc(lines(b.footer))}</textarea></label>` +
    `<label class="d" style="display:block;margin:.4em 0">Links at the foot (words | https link)<br><textarea id="lk_links" rows="2" style="width:100%">${esc((b.links || []).map((x) => x.text + ' | ' + x.href).join('\n'))}</textarea></label>` +
    `<div class="form"><button id="lksave">Save the look</button></div>` +
    `<h3>Pictures</h3><table>${(L.pictures || []).map((p) => `<tr><td class="mono">${esc(p.file)}</td><td class="num">${bytes(p.bytes)}</td><td><button class="sm" data-unpic="${esc(p.file)}">Remove</button></td></tr>`).join('') || '<tr><td class="note">None yet.</td></tr>'}</table>` +
    `<div class="form"><input type="file" id="lkfile" accept=".png,.jpg,.jpeg,.webp"><button id="lkadd">Add the picture</button><span class="note">PNG, JPEG or WebP, at most ${Math.round(((L.limits || {}).picture || 300000) / 1000)} KB.  Not SVG.</span></div>` +
    '<p class="note">Each change is in the Record and emailed.  The pages show it within about a minute;  nothing restarts.</p></div>';
  const parse = (id, n) => $(id).value.split('\n').map((l) => l.split('|').map((x) => x.trim())).filter((p) => p[0]);
  $('#lksave').onclick = () => {
    const brand = {};
    ['title', 'tagline', 'status', 'credit', 'homeName', 'exampleTable'].forEach((k) => { brand[k] = $('#lk_' + k).value; });
    brand.colors = {}; ['dark', 'accent', 'link', 'background'].forEach((k) => { brand.colors[k] = $('#lc_' + k).value.trim(); });
    brand.header = parse('#lk_header').map((p) => ({file: p[0], alt: p[1] || '', href: p[2] || '', size: p[3] || ''}));
    brand.footer = parse('#lk_footer').map((p) => ({file: p[0], alt: p[1] || '', href: p[2] || '', size: p[3] || ''}));
    brand.links = parse('#lk_links').map((p) => ({text: p[0], href: p[1] || ''}));
    if (!confirm('Show this look to everyone who uses the service?')) return;
    act({action: 'look', do: 'set', brand}, () => 'Look saved.  The pages show it within about a minute.');
  };
  $('#lkadd').onclick = () => {
    const f = $('#lkfile').files[0]; if (!f) return toast('Choose a picture first.');
    if (f.size > ((L.limits || {}).picture || 300000)) return toast('That picture is too large.');
    const r = new FileReader();
    r.onload = () => act({action: 'look', do: 'picture', file: f.name.toLowerCase(), data: String(r.result).split(',')[1] || ''}, (o) => 'Added ' + o.picture + '.  Name it in the header or footer logos to show it.');
    r.readAsDataURL(f);
  };
  document.querySelectorAll('[data-unpic]').forEach((x) => { x.onclick = () => { if (confirm('Remove the picture ' + x.dataset.unpic + '?')) act({action: 'look', do: 'unpicture', file: x.dataset.unpic}, () => 'Removed.'); }; });
}
function scheduleCard(s) {
  const c = s.schedule || {};
  setTimeout(() => {
    const b = $('#ssave'); if (!b) return;
    b.onclick = () => {
      const on = $('#son').checked;
      if (!confirm(on ? 'Save this schedule?\n\nOutside its hours the service is put in standby, at the schedule\'s next start or stop time.'
                      : 'Switch the schedule off?\n\nThe service then stays as it is, running or in standby, until it is changed by hand.')) return;
      act({action: 'schedule', enabled: on, days: DAYS.map((d, i) => $('#sd' + i).checked ? i : -1).filter((i) => i >= 0),
        start: $('#sstart').value, end: $('#send').value, tz: $('#stz').value, count: +$('#scount').value},
        (o) => o.schedule.enabled ? 'Schedule saved.  It acts at its next start or stop time.' : 'Schedule saved, and switched off.');
    };
  });
  const now = !c.enabled ? 'No schedule:  the service runs until it is put in standby.' : `By the schedule the service should be ${s.scheduleNow === 'run' ? 'running' : 'in standby'} now.  A change made by hand stands until the schedule's next start or stop time.`;
  return '<div class="card gap"><h2>Standby schedule</h2><div class="form">' +
    `<label class="d"><input type="checkbox" id="son" ${c.enabled ? 'checked' : ''}> Run only</label>` +
    DAYS.map((d, i) => `<label class="d"><input type="checkbox" id="sd${i}" ${(c.days || []).includes(i) ? 'checked' : ''}> ${d}</label>`).join('') +
    `<span>from <input type="time" id="sstart" value="${esc(c.start || '07:00')}"> to <input type="time" id="send" value="${esc(c.end || '19:00')}"></span>` +
    `<select id="stz">${['America/Los_Angeles', 'America/Denver', 'America/Chicago', 'America/New_York', 'UTC', 'Europe/London', 'Europe/Paris'].map((z) => `<option ${z === c.tz ? 'selected' : ''}>${z}</option>`).join('')}</select>` +
    `<span>with <select id="scount">${Array.from({length: Math.max(1, Math.min(20, Math.floor(Number(s.taskCap)) || 1))}, (_, i) => `<option ${i + 1 === (c.count || 1) ? 'selected' : ''}>${i + 1}</option>`).join('')}</select> task(s)</span>` +
    `<button id="ssave">Save</button></div><p class="note">${now}  Outside those hours the service is in standby.  The timer looks every five minutes.</p></div>`;
}
function stampText(v) { const m = /^(\d{4})(\d\d)(\d\d)T(\d\d)(\d\d)/.exec(v); return m ? `${m[2]}/${m[3]} ${m[4]}:${m[5]} UTC${v.endsWith('removed') ? ' (removed)' : ''}` : v; }
function incomingBlock(d) {
  const area = d.uploadArea || '', list = d.incoming || [];
  return '<details class="gap" ' + (list.length ? 'open' : '') + '><summary>A file too large for the browser, or already on a machine with the AWS command line</summary>' +
    '<p class="note gap">Copy it to the incoming area yourself, then start the conversion here.  Fill in the table name and the other fields above first;  they apply to whichever item you convert.</p>' +
    `<p class="note">One file:</p><div class="log">aws s3 cp MY_TABLE.csv ${esc(area)}</div>` +
    `<p class="note gap">Several CSV files, or several Parquet files, that together are one table:</p><div class="log">aws s3 cp MY_FOLDER ${esc(area)}MY_TABLE/ --recursive</div>` +
    '<p class="note gap">The command line sends a large file in parts, so there is no 5 GB limit.  Files left in the incoming area are deleted after seven days.</p>' +
    (list.length ? '<table class="gap"><tr><th>In the incoming area</th><th class="num">Size</th><th>Copied</th><th></th></tr>' +
      list.map((x) => `<tr><td class="mono">${esc(x.name)}${x.files ? ` <span class="note">${num(x.files)} file${x.files === 1 ? '' : 's'}</span>` : ''}</td><td class="num">${bytes(x.bytes)}</td><td class="note">${when(x.modified)}</td><td><button class="sm" data-incoming="${esc(x.key)}">Convert this</button></td></tr>`).join('') + '</table>'
      : '<p class="note gap">Nothing is in the incoming area now.  <a href="#" id="increfresh">Look again</a></p>') + '</details>';
}
// An image collection:  FITS files described as a table with a row for each image.  The files are a folder
// in the incoming area, which the conversion copies into the bucket, or a list of addresses, which stay put.
function imageCard(d) {
  const area = d.uploadArea || '', folders = (d.incoming || []).filter((x) => x.name.endsWith('/'));
  return '<div class="card gap"><h2>Add an image collection</h2><div class="form">' +
    '<label>Table name <input id="iname" size="18" placeholder="my_images"></label>' +
    '<label>Collection <input id="icoll" size="14" placeholder="as users know it"></label>' +
    '<label>Calibration level <select id="ilevel"><option value="0">0  raw, instrument format</option><option value="1">1  raw, standard format</option>' +
    '<option value="2" selected>2  calibrated</option><option value="3">3  mosaics and other products</option><option value="4">4  analysis products</option></select></label>' +
    '<label>Mapping (optional) <input type="file" id="imap" accept=".json"></label></div>' +
    '<div class="form" style="margin-top:10px"><label style="flex:1">Description <input id="idesc" style="width:100%" placeholder="What the images are, shown to users"></label>' +
    '<label class="check"><input type="checkbox" id="iskip"> Leave out files that fail a check</label></div>' +
    '<h3 class="gap">Files to be held by this service</h3>' +
    `<p class="note">Copy the folder of FITS files to the incoming area, keeping its own folders:</p><div class="log">aws s3 cp MY_IMAGES ${esc(area)}MY_COLLECTION/ --recursive</div>` +
    (folders.length ? '<table class="gap"><tr><th>Folders in the incoming area</th><th class="num">Size</th><th>Copied</th><th></th></tr>' +
      folders.map((x) => `<tr><td class="mono">${esc(x.name)} <span class="note">${num(x.files)} file${x.files === 1 ? '' : 's'}</span></td><td class="num">${bytes(x.bytes)}</td><td class="note">${when(x.modified)}</td><td><button class="sm" data-images="${esc(x.key)}">Describe these images</button></td></tr>`).join('') + '</table>'
      : '<p class="note gap">No folder is in the incoming area now.</p>') +
    '<h3 class="gap">Files that stay where they are</h3>' +
    '<div class="form"><label>A text file of their addresses, one a line <input type="file" id="ilist" accept=".txt,.csv,.list"></label><button id="igo">Describe the images at these addresses</button></div>' +
    '<p class="note gap" id="istate">Only the headers of the FITS files are read.  Each two-dimensional image with sky coordinates becomes a row, and so does each cube whose third axis is spectral (a cube\'s wavelengths, and a spectral image\'s per-pixel wavelength table, are read from the file), with its center, footprint, time, band and the file\'s address, in the IVOA\'s ObsCore columns;  the table goes to staging like any other.  Files in a folder are copied into the catalog bucket unchanged and are handed out by the service, counted against the download caps.  Files given by address are not copied, and the service\'s caps do not cover them.  A file that is not FITS, is cut short, holds a cube whose third axis is not spectral, or has no sky coordinates stops the collection, unless the box above is ticked.  The mapping is a JSON file of header keywords, constants and bands for collections whose headers do not use the usual names.</p></div>';
}
async function describeImages(key, list) {
  const name = $('#iname').value.trim(), map = $('#imap').files[0], state = $('#istate');
  if (!/^[a-z][a-z0-9_]{0,62}$/.test(name)) return toast('Give the table a name first:  a letter, then lower-case letters, digits and "_".');
  const collection = $('#icoll').value.trim() || name;
  if (!/^[A-Za-z0-9][A-Za-z0-9_.-]{0,62}$/.test(collection)) return toast('A collection name has letters, digits, ".", "_" and "-", and no spaces.');
  if (!key && !list) return toast('Choose the text file of addresses first.');
  if (!confirm(key ? `Describe the images in ${key.replace('upload/incoming/', '')} as a table named ${name}?\n\nTheir files will be copied into the catalog bucket.`
                   : `Describe the images listed in ${list.name} as a table named ${name}?\n\nThe files stay where they are.`)) return;
  try {
    let mappingKey = '';
    if (map) { const m = await post({action: 'upload', filename: 'mapping.json'}); await putFile(m.url, map, () => {}); mappingKey = m.key; }
    if (list) { const u = await post({action: 'upload', filename: 'addresses.txt'}); await putFile(u.url, list, () => {}); key = u.key; }
    await post({action: 'ingest', kind: 'images', name, key, mappingKey, collection, calibLevel: +$('#ilevel').value,
                description: $('#idesc').value, skipBad: $('#iskip').checked});
    for (const k in store) delete store[k];
    toast('The images of ' + name + ' are being described.  The table appears at the top of this page when it is staged.');
    window.scrollTo({top: 0, behavior: 'smooth'});
    show(true);
  } catch (e) { state.innerHTML = `<span class="badText">${esc(e.message)}</span>`; }
}
async function convertIncoming(key) {
  const name = $('#uname').value.trim(), schema = $('#uschema').files[0];
  if (!/^[a-z][a-z0-9_]{0,62}$/.test(name)) return toast('Give the table a name first:  a letter, then lower-case letters, digits and "_".');
  if (!confirm(`Convert ${key.replace('upload/incoming/', '')} into a table named ${name}?`)) return;
  try {
    let schemaKey = '', mappingKey = '';
    if (schema) { const s2 = await post({action: 'upload', filename: 'schema.csv'}); await putFile(s2.url, schema, () => {}); schemaKey = s2.key; }
    const map = $('#umapping').files[0];
    if (map) { const m = await post({action: 'upload', filename: 'mapping.json'}); await putFile(m.url, map, () => {}); mappingKey = m.key; }
    await post({action: 'ingest', name, key, schemaKey, mappingKey, description: $('#udesc').value, ra: $('#ura').value, dec: $('#udec').value});
    for (const k in store) delete store[k];
    toast('Conversion of ' + name + ' started.  A large table can take many minutes;  it appears at the top of this page when it finishes.');
    window.scrollTo({top: 0, behavior: 'smooth'});
    show(true);
  } catch (e) { toast('Not started:  ' + e.message); }
}
const openChecks = new Set();
const openDesc = new Set();
const CHECK_WORD = {pass: 'pass', warn: 'warning', fail: 'FAILED', none: 'not run', waiting: 'waiting', na: '\u2014'};
const CHECK_CLASS = {pass: 'goodText', warn: 'warnText', fail: 'badText', none: 'note', waiting: 'note', na: 'note'};
function checkSummary(list, testing) {
  const n = (s) => list.filter((c) => c.status === s).length, counted = list.filter((c) => c.status !== 'na').length;
  const fail = n('fail'), warn = n('warn'), none = n('none'), wait = n('waiting'), pass = n('pass');
  const dot = fail ? 'bad' : warn || wait ? 'warn' : none ? '' : 'ok';
  const parts = [];
  if (fail) parts.push(`<span class="badText">${fail} failed</span>`);
  if (warn) parts.push(`<span class="warnText">${warn} warning${warn === 1 ? '' : 's'}</span>`);
  parts.push(`${pass} of ${counted} pass`);
  if (none) parts.push(`${none} not run`);
  if (wait) parts.push(`${wait} waiting`);
  return `<span class="dot ${dot}"></span> ${parts.join(', ')}${testing ? ' <span class="note">(testing\u2026)</span>' : ''}`;
}
function checkTable(list) {
  return '<table class="gap"><tr><th>Check</th><th>Result</th><th>What was found</th><th>When</th><th>By</th></tr>' + list.map((c) =>
    `<tr><td>${esc(c.name)}</td><td class="${esc(CHECK_CLASS[c.status] || 'note')}" style="white-space:nowrap">${esc(CHECK_WORD[c.status] || c.status)}</td><td class="note">${esc(c.detail)}</td><td class="note" style="white-space:nowrap">${c.at ? when(c.at) : ''}</td><td class="note" style="white-space:nowrap">${c.at ? esc(c.by || '') : ''}</td></tr>`).join('') + '</table>';
}
function checkPanel(t, testing) {
  const from = t.checkedFrom || {}, f = esc(t.folder);
  const basis = t.restored ? `These files are the earlier version ${esc(stampText(t.restored.version))}, restored ${when(t.restored.at)}.  ` : t.published ? `Published ${when(t.published.at)} by ${esc((t.published.who || '?').split(' ')[0])}.  ` : 'Put in the bucket by hand, or published before the panel kept these reports.  ';
  const read = from.kind === 'full test' ? `The checks on the files are from the full test of ${when(from.at)}.` : from.kind === 'ingest' ? `The checks on the files are from its conversion, ${when(from.at)}.` : 'No test has been run on the files served now.';
  return `<p class="note">${basis}${read}</p>${checkTable(t.checks)}` +
    `<div class="tools gap"><button class="sm" data-ask="${f}">Ask the service again</button><button class="sm" data-fulltest="${f}" ${testing ? 'disabled' : ''}>${testing ? 'Full test running\u2026' : 'Run the full test'}</button>` +
    '<span class="note">"Ask the service again" takes seconds:  the row count and one cone search, against what the files hold.  "Run the full test" reads every row in a task of its own, for a few cents:  about a minute for a small table, several for a large one.  Neither changes what is served.</span></div>';
}
function stagedCard(r) {
  const f = esc(r.folder);
  if (!r.ok) return `<div class="card" style="margin-bottom:16px"><h2>Staged:  <span class="mono">${f}</span> ${r.running ? '<span class="warnText">not finished</span>' : '<span class="badText">failed</span>'}</h2><p>${esc(r.error || 'The conversion did not finish.')}</p>${r.running ? '<p class="note">This is what a conversion leaves while it runs.  If the conversions listed above show this one as failed or gone, it was stopped part way:  start it again, or discard it.</p>' : ''}${r.checks ? `<details class="gap" open><summary>${checkSummary(r.checks)}</summary>${checkTable(r.checks)}</details>` : ''}${r.toolOutput ? `<details><summary class="note">Output of the conversion</summary><div class="log">${esc(r.toolOutput)}</div></details>` : ''}<div class="tools gap"><button data-discard="${f}">Discard</button></div></div>`;
  const p = r.position || {}, deg = (v) => v == null ? '?' : Number(v).toFixed(4);
  let h = `<div class="card" style="margin-bottom:16px"><h2>Staged:  <span class="mono">${f}</span> ${r.replaces ? '<span class="warnText">replaces the served table of that name</span>' : '<span class="note">a new table</span>'}</h2>`;
  h += `<div class="grid g4">${tile('Rows', num(r.rows), '')}${tile('Size', bytes(r.bytes), (r.files || []).length + ' file' + ((r.files || []).length === 1 ? '' : 's'))}${tile('Columns', num((r.columns || []).length - 1), `${num(r.noDescription)} lack a description;  ${num(r.noUnit)} have no unit`)}` +
       tile('Positions', `<span style="font-size:14px;font-weight:400">RA ${deg(p.raMin)} to ${deg(p.raMax)}<br>Dec ${deg(p.decMin)} to ${deg(p.decMax)}</span>`, r.samePosition ? num(r.samePosition) + ' rows share a position' : 'no repeated positions') + '</div>';
  if (r.description) h += `<p class="gap">${esc(r.description)}</p>`;
  if (r.images) h += `<p class="note gap"><b>An image collection.</b>  ${num(r.images.images)} image${r.images.images === 1 ? '' : 's'} in ${num(r.images.files)} FITS file${r.images.files === 1 ? '' : 's'}, one row each.  ` +
    (r.images.folder ? `The files (${bytes(r.images.bytes)}) were copied to <span class="mono">${esc(r.images.folder)}</span> and are handed out by the service once the table is published.` : 'The files stay where they are;  the table gives their addresses.') +
    ((r.images.left_out || []).length ? `  <span class="warnText">${num(r.images.left_out.length)} file${r.images.left_out.length === 1 ? ' was' : 's were'} left out:</span>  <span class="mono">${esc(r.images.left_out.slice(0, 6).join(', '))}${r.images.left_out.length > 6 ? ' \u2026' : ''}</span>` : '') + '</p>';
  if (r.checks) h += `<details class="gap" open><summary>${checkSummary(r.checks)}</summary>${checkTable(r.checks)}</details>`;
  const c = r.compare;
  if (c && c.problem) h += `<p class="note gap">Could not compare with the served table:  ${esc(c.problem)}</p>`;
  else if (c) h += `<div class="${c.warn ? 'notice' : 'note'} gap" style="margin-bottom:0"><b>Against the table it replaces:</b>  rows ${num(c.rowsBefore)} \u2192 ${num(c.rowsAfter)}` +
    (c.rowsAfter !== c.rowsBefore ? ` (${c.rowsAfter > c.rowsBefore ? '+' : ''}${num(c.rowsAfter - c.rowsBefore)})` : ' (unchanged)') +
    (c.removed.length ? `;  <b>${num(c.removed.length)} column${c.removed.length === 1 ? '' : 's'} removed:</b>  <span class="mono">${esc(c.removed.slice(0, 12).join(', '))}${c.removed.length > 12 ? ' \u2026' : ''}</span>` : ';  no column removed') +
    (c.added.length ? `;  ${num(c.added.length)} added:  <span class="mono">${esc(c.added.slice(0, 12).join(', '))}${c.added.length > 12 ? ' \u2026' : ''}</span>` : '') + '</div>';
  if ((r.notes || []).length) h += '<div class="notice gap" style="margin-bottom:0">' + r.notes.map(esc).join('<br>') + '</div>';
  if (r.sample) h += `<details class="gap"><summary class="note">First rows</summary><div class="scroll"><table><tr>${r.sample.columns.map((c) => `<th>${esc(c)}</th>`).join('')}</tr>${r.sample.rows.map((row) => `<tr>${row.map((v) => `<td class="mono">${v == null ? '<span class="note">null</span>' : esc(v)}</td>`).join('')}</tr>`).join('')}</table></div></details>`;
  h += `<details class="gap"><summary class="note">Columns</summary><div class="scroll"><table><tr><th>Column</th><th>Type</th><th>Unit</th><th class="num">Empty</th><th>Description</th></tr>${(r.columns || []).map((c) => `<tr><td class="mono">${esc(c.name)}</td><td class="note">${esc(c.type)}</td><td>${esc(c.unit)}${c.unitProblem ? `<div class="warnText">${esc(c.unitProblem)}</div>` : ''}</td><td class="num">${num(c.nulls)}</td><td class="note">${esc(c.description)}${c.ucd ? `<div class="mono">${esc(c.ucd)}</div>` : ''}${c.ucdProblem ? `<div class="warnText">UCD ${esc(c.ucdProblem)}</div>` : ''}</td></tr>`).join('')}</table></div></details>`;
  return h + `<div class="tools gap"><button class="go" data-publish="${f}" data-replaces="${r.replaces ? 1 : ''}">Publish</button><button data-discard="${f}">Discard</button><span class="note">Converted ${when(r.ended)}${r.mode === 'describe' ? ';  rewritten from the served files, with the same rows' : ''}.</span></div></div>`;
}
function wireDatasets(d) {
  const each = (sel, fn) => document.querySelectorAll(sel).forEach((b) => { b.onclick = (e) => { e.preventDefault(); fn(b.dataset); }; });
  const move = (action, folder, more, done) => act(Object.assign({action, folder}, more || {}), () => done);
  each('[data-publish]', (x) => {
    if (x.replaces) {
      if (confirm(`Publish ${x.publish}?\n\nIt replaces the served table of that name, and keeps who may see it.  The files it replaces are kept as an earlier version.`)) move('publish', x.publish, null, 'Publishing ' + x.publish + '.');
      return;
    }
    // A new table:  who may see it is said now, so that a private one is never public, even for minutes.
    askAccess(`Publish ${x.publish}:  who may see it?`, null, '', 'Publish').then((a) => {
      if (a) move('publish', x.publish, {access: a.groups, until: a.until}, `Publishing ${x.publish}, ${opened(a)}.  The service lists it within five minutes.`);
    });
  });
  each('[data-discard]', (x) => { if (confirm(`Discard the staged ${x.discard}?  Its converted files are deleted, and so are image files its ingest copied into the bucket;  nothing served changes.`)) move('discard', x.discard, null, 'Discarding.'); });
  each('[data-hide]', (x) => { if (confirm(`Hide ${x.hide}?\n\nThe service stops listing it within five minutes.  Its files are kept and it can be served again.`)) move('hide', x.hide, null, 'Hiding ' + x.hide + '.'); });
  each('[data-unhide]', (x) => { if (confirm(`Serve ${x.unhide} again?\n\nThe service lists it within five minutes, to whoever could see it before it was hidden.`)) move('unhide', x.unhide, null, 'Serving ' + x.unhide + ' again.'); });
  each('[data-access]', (x) => {
    const was = x.now.split(' ').filter(Boolean);
    askAccess(`Who may see ${x.access}?`, was, x.until, 'Save').then((a) => {
      if (!a || (a.groups.slice().sort().join(' ') === was.slice().sort().join(' ') && a.until === (x.until || ''))) return;
      if (was.length && !a.groups.length && !confirm(`Make ${x.access} public?\n\nIt is private now.  Everyone who can reach the service will see it, and what they have fetched cannot be called back.`)) return;
      act({action: 'access', folder: x.access, groups: a.groups, until: a.until}, (o) => o.groups ? `${o.folder} is open to ${o.groups.join(', ')} only${o.until ? ', until ' + o.until : ''}.  ${o.note}` : `${o.folder} is public.  ${o.note}`);
    });
  });
  each('[data-remove]', (x) => { const typed = prompt(`Remove ${x.remove} from the service?\n\nIts files are kept as an earlier version and can be restored.  Type the folder name to confirm.`); if (typed !== null) move('remove', x.remove, {confirm: typed.trim()}, 'Removing ' + x.remove + '.'); });
  each('[data-restore]', (x) => { if (confirm(`Serve the version of ${x.restore} kept at ${stampText(x.version)}?\n\nWhat is served now, if anything, is kept as another earlier version.`)) move('restore', x.restore, {version: x.version}, 'Restoring ' + x.restore + '.'); });
  each('[data-log]', async (x) => { const slot = $('#logslot'); slot.innerHTML = '<p class="note">Reading…</p>'; try { const l = await api('ingestlog', {task: x.log}); slot.innerHTML = '<div class="log gap">' + (l.lines.map((y) => `<span class="t">${clock(y.at)}</span> ${esc(y.message)}`).join('\n') || 'No lines yet.') + '</div>'; } catch (e) { slot.innerHTML = `<p class="badText">${esc(e.message)}</p>`; } });
  each('[data-meta]', (x) => metaEditor(x.meta, x.folder));
  each('[data-desc]', (x) => { const el = document.querySelector(`[data-descof="${x.desc}"]`); if (!el) return; el.hidden = !el.hidden; el.hidden ? openDesc.delete(x.desc) : openDesc.add(x.desc); });
  each('[data-checks]', (x) => { const row = document.querySelector(`[data-checkrow="${x.checks}"]`); if (!row) return; row.hidden = !row.hidden; row.hidden ? openChecks.delete(x.checks) : openChecks.add(x.checks); });
  each('[data-fulltest]', (x) => { if (confirm(`Run the full test of ${x.fulltest}?\n\nIt reads every row of the served files and changes nothing.`)) act({action: 'fulltest', folder: x.fulltest}, () => 'Full test of ' + x.fulltest + ' started.  Its results replace the list when it finishes.'); });
  each('[data-ask]', (x) => act({action: 'ask', folder: x.ask}, (o) => o.ok === true ? `The service answers as the files of ${x.ask} say.${o.canary ? '  The canary will now ask this every five minutes.' : ''}` : o.ok === false ? `The service does NOT answer as the files of ${x.ask} say.  See the list.` : `The service says ${num(o.seen.rows)} rows.  There is no report to compare with;  run the full test first.`));
  each('[data-incoming]', (x) => convertIncoming(x.incoming));
  each('[data-images]', (x) => describeImages(x.images, null));
  { const b = $('#igo'); if (b) b.onclick = () => describeImages('', $('#ilist').files[0]); }
  const again = $('#increfresh'); if (again) again.onclick = (e) => { e.preventDefault(); delete store['datasets{}']; show(true); };
  const go = $('#ugo'); if (go) go.onclick = () => uploadAndConvert();
  const file = $('#ufile'); if (file) file.onchange = () => { const n = $('#uname'); if (!n.value && file.files[0]) n.value = file.files[0].name.replace(/\.[^.]*$/, '').toLowerCase().replace(/[^a-z0-9_]+/g, '_').replace(/^[^a-z]+/, '').slice(0, 40); };
}
function putFile(url, file, onProgress) {
  return new Promise((resolve, reject) => {
    const x = new XMLHttpRequest();
    x.open('PUT', url);
    x.upload.onprogress = (e) => { if (e.lengthComputable) onProgress(e.loaded / e.total); };
    x.onload = () => (x.status >= 200 && x.status < 300 ? resolve() : reject(new Error('The upload was refused (' + x.status + ').')));
    x.onerror = () => reject(new Error('The upload did not go through.'));
    x.send(file);
  });
}
async function uploadAndConvert() {
  const file = $('#ufile').files[0], schema = $('#uschema').files[0], name = $('#uname').value.trim(), state = $('#ustate');
  if (!file) return toast('Choose a file first.');
  if (!/^[a-z][a-z0-9_]{0,62}$/.test(name)) return toast('A table name starts with a letter and has only lower-case letters, digits and "_".');
  if (file.size > 5e9) return toast('That file is over 5 GB.  Copy it to the bucket from the command line instead.');
  const go = $('#ugo'); go.disabled = true; go.id = 'upbusy';
  try {
    const slot = await post({action: 'upload', filename: file.name});
    await putFile(slot.url, file, (f) => { state.textContent = `Uploading ${file.name}:  ${(100 * f).toFixed(0)}% of ${bytes(file.size)}`; });
    let schemaKey = '', mappingKey = '';
    if (schema) { const s2 = await post({action: 'upload', filename: 'schema.csv'}); await putFile(s2.url, schema, () => {}); schemaKey = s2.key; }
    const map = $('#umapping').files[0];
    if (map) { const m = await post({action: 'upload', filename: 'mapping.json'}); await putFile(m.url, map, () => {}); mappingKey = m.key; }
    state.textContent = 'Uploaded.  Starting the conversion.';
    await post({action: 'ingest', name, key: slot.key, schemaKey, mappingKey, description: $('#udesc').value, ra: $('#ura').value, dec: $('#udec').value});
    for (const k in store) delete store[k];
    toast('Conversion of ' + name + ' started.  In about a minute it appears at the top of this page, to publish.');
    window.scrollTo({top: 0, behavior: 'smooth'});
    show(true);
  } catch (e) { state.innerHTML = `<span class="badText">${esc(e.message)}</span>`; const b = $('#upbusy'); if (b) { b.disabled = false; b.id = 'ugo'; } }
}
let limitRows = [];
// Whom the firewall refused, and the addresses blocked by hand: two tables inside the Firewall card.
function refusedAddresses(F) {
  const byLog = F.refusedAddresses || [], samples = F.sampled || [];
  const why = {};
  for (const x of samples) (why[x.address] = why[x.address] || []).push(x);
  const blocked = new Set((F.blocked || []).map((a) => a.replace(/\/32$/, '')));
  const seen = new Set(byLog.map((r) => r.address));
  const rows = byLog.map((r) => ({address: r.address, refused: r.refused, rate: r.rate, last: r.last}))
    .concat(Object.keys(why).filter((a) => !seen.has(a)).map((a) => ({address: a, refused: null})));
  if (!rows.length) return '<p class="note gap">No address was refused by the firewall in the last day.</p>';
  setTimeout(() => document.querySelectorAll('[data-block]').forEach((b) => { b.onclick = () => blockAddress(b.dataset.block, true); }));
  return '<h3 class="gap">Addresses the firewall refused</h3><table><tr><th>Address</th><th class="num">Refused, last day</th><th class="num">For its rate (429)</th><th>Rule, by the last three hours\' samples</th><th></th></tr>' +
    rows.map((r) => `<tr><td class="mono">${esc(r.address)}</td><td class="num">${r.refused == null ? 'not yet in the log' : num(r.refused)}</td><td class="num">${r.refused == null ? '' : num(r.rate)}</td>` +
      `<td>${(why[r.address] || []).map((x) => `${esc(x.rule)} (${num(x.count)}${x.uri ? ', ' + esc(x.uri) : ''})`).join('<br>') || '<span class="note">no sample</span>'}</td>` +
      `<td>${!F.canBlock ? '' : blocked.has(r.address) ? '<span class="note">blocked</span>' : `<button data-block="${esc(r.address)}">Block</button>`}</td></tr>`).join('') +
    '</table><p class="note">Counts are from CloudFront\'s log, which arrives up to an hour late, and take a refusal to be any 403 or 429 answered within 10 ms.  The rule comes from AWS\'s samples of the last three hours, which say who and why, not how many.  Scanners refused by AWS\'s rule sets are ordinary.</p>';
}
function blockedAddresses(F, busy) {
  if (!F.canBlock) return '<p class="note gap">Blocking an address from here needs the firewall\'s stack to be deployed again from deploy/fargate/waf.yaml.</p>';
  const list = F.blocked || [];
  setTimeout(() => {
    const b = $('#blockadd'); if (!b) return;
    b.onclick = () => { const a = $('#blockaddr').value.trim(); if (a) blockAddress(a, true); };
    document.querySelectorAll('[data-unblock]').forEach((u) => { u.onclick = () => blockAddress(u.dataset.unblock, false); });
  });
  return '<h3 class="gap">Blocked addresses</h3>' +
    (list.length ? '<table>' + list.map((a) => `<tr><td class="mono">${esc(a)}</td><td><button data-unblock="${esc(a)}" ${busy ? 'disabled' : ''}>Unblock</button></td></tr>`).join('') + '</table>'
                 : '<p class="note">None.</p>') +
    `<div class="form gap"><input id="blockaddr" placeholder="192.0.2.7 or 192.0.2.0/24" size="24"><button id="blockadd" ${busy ? 'disabled' : ''}>Block this address</button></div>` +
    '<p class="note">A blocked address is answered 403 by the firewall, before anything else looks at its request.  It takes effect in about a minute and restarts nothing.  The panel itself is not behind this firewall.</p>';
}
function blockAddress(address, on) {
  if (!confirm(on ? `Block ${address}?\n\nEvery request from it to the service will be refused until it is unblocked here.` : `Stop blocking ${address}?`)) return;
  act({action: 'block', address, on}, (o) => on ? `Blocking ${o.address}.  It takes effect in about a minute.` : `No longer blocking ${o.address}.  It takes effect in about a minute.`);
}
// What each client was sent in the last day, against the cap on it.
function sentCard(v) {
  if (!v) return '';
  if (v.error) return `<div class="notice err gap">What clients were sent could not be read:  ${esc(v.error)}</div>`;
  const rows = v.clients || [];
  const cap = (c) => c ? bytes(c) : 'no cap';
  return '<div class="card gap"><h2>Sent in the last day, by client</h2>' +
    (rows.length ? '<table><tr><th>Client</th><th class="num">Sent</th><th class="num">Cap</th><th class="num">Of the cap</th></tr>' +
      rows.map((r) => `<tr><td class="mono">${esc(r.client)}</td><td class="num">${bytes(r.bytes)}</td><td class="num">${cap(r.cap)}</td><td class="num ${r.share >= 0.8 ? 'warnText' : ''}">${r.share == null ? '' : (r.share * 100).toFixed(r.share < 0.1 ? 1 : 0) + '%'}</td></tr>`).join('') + '</table>'
      : '<p class="note">Nothing of size was sent in the last day.</p>') +
    `<p class="note">The caps are ${cap(v.cap)} a day for one client and ${cap(v.sharedCap)} for Firefly's users together.  Added up from the service's request records, without answers under 4 KB, as the service counts;  the service's own count is what refuses.</p></div>`;
}
// What AWS's rule sets matched: a table inside the Firewall card.  Nothing when the firewall has none.
function ruleSets(F) {
  if (!F.managed) return '';
  const blocking = F.managed === 'block';
  let h = `<h3 class="gap">AWS's rule sets</h3>`;
  if (F.rulesError) return h + `<p class="note">Their numbers could not be read:  ${esc(F.rulesError)}</p>`;
  const rows = F.rules || [];
  if (!rows.length) return h + `<p class="note">Nothing matched in this period.  A match is ${blocking ? 'refused with status 403, except for the rules ordinary use matches, which are only counted' : 'only counted'}.</p>`;
  return h + '<table><tr><th>Set</th><th>Rule</th><th class="num">Refused (403)</th><th class="num">Counted, let through</th></tr>' +
    rows.map((r) => `<tr><td>${esc(r.set)}</td><td>${esc(r.rule)}</td><td class="num">${num(r.refused)}</td><td class="num">${num(r.counted)}</td></tr>`).join('') +
    `</table><p class="note">Only rules that matched something are listed.  ${blocking ? 'A rule with requests under "Counted" is one that ordinary use of the service matches (an uploaded table, Firefly\'s own requests, a client with no User-Agent), so it never refuses.' : 'The rule sets are only counting:  nothing is refused.'}  If something ordinary was refused, its rule is the one to move to counting in <code>deploy/fargate/waf.yaml</code>.</p>`;
}
function limitEditor() {
  const card = $('#limits'); if (!card) return;
  clearTimeout(VIEW.Load.timer);
  card.querySelectorAll('td[data-limit]').forEach((td) => {
    const r = limitRows.find((x) => x[0] === td.dataset.limit);
    td.innerHTML = r[0] === 'Mode' || r[0] === 'ManagedRules' || r[0] === 'OverallMode'
      ? `<select data-set="${r[0]}"><option value="block" ${r[2] === 'block' ? 'selected' : ''}>refuses (${r[0] === 'ManagedRules' ? 403 : r[0] === 'OverallMode' ? 503 : 429})</option><option value="count" ${r[2] === 'count' ? 'selected' : ''}>only counts</option></select>`
      : `<input data-set="${r[0]}" size="10" style="text-align:right" value="${esc(r[2] ?? '')}">${r[3]}`;
  });
  card.querySelector('.tools').innerHTML = '<button class="go" id="limsave">Save</button><button id="limcancel">Cancel</button><span class="note">A change to a limit marked * restarts the service;  the others restart nothing.  0 means no limit for the counts, and no cap for the two volumes, which are written like 20GB.</span>';
  $('#limcancel').onclick = () => show(true);
  $('#limsave').onclick = () => {
    const changes = {}, said = [];
    card.querySelectorAll('[data-set]').forEach((el) => {
      const r = limitRows.find((x) => x[0] === el.dataset.set), v = el.value.trim();
      if (v !== String(r[2] ?? '')) { changes[r[0]] = v; said.push(`${r[1]}:  ${r[2]} to ${v}`); }
    });
    if (!said.length) return toast('Nothing was changed.');
    const restarts = limitRows.some((r) => r[4] === 'service' && r[0] in changes);
    if (!confirm('Change these limits?\n\n' + said.join('\n') + (restarts ? '\n\nThe service restarts on the new settings.  That takes about five minutes;  an async job running now is lost, and the number of tasks returns to the stack\'s own setting.' : '\n\nNothing restarts.'))) return;
    act({action: 'limits', changes}, (out) => 'The change is under way' + (out.restarts ? ';  the service is restarting on the new settings.' : '.') + (out.notes && out.notes.length ? '  ' + out.notes.join('  ') : ''));
  };
}
async function metaEditor(table, folder) {
  const slot = $('#metaslot');
  slot.innerHTML = '<div class="card gap"><p class="note">Reading the columns…</p></div>';
  try {
    const c = await api('columns', {table});
    slot.innerHTML = `<div class="card gap" id="meta"><h2>Metadata and columns of <span class="mono">${esc(table)}</span></h2>` +
      `<label>Description of the table <input id="mdesc" style="width:100%" value="${esc(c.description)}"></label>` +
      '<div class="scroll gap" style="max-height:55vh;overflow:auto"><table><tr><th>Column</th><th>Type</th><th>Unit</th><th>UCD</th><th style="width:55%">Description</th></tr>' +
      c.columns.map((x, i) => `<tr><td class="mono">${x.column_name === 'ra' || x.column_name === 'dec' ? esc(x.column_name) : `<input data-i="${i}" data-k="name" class="mono" size="18" value="${esc(x.column_name)}">`}</td><td class="note">${esc(x.datatype)}</td><td><input data-i="${i}" data-k="unit" size="9" value="${esc(x.unit)}"></td><td><input data-i="${i}" data-k="ucd" size="16" value="${esc(x.ucd)}"></td><td><input data-i="${i}" data-k="description" style="width:100%" value="${esc(x.description)}"></td></tr>`).join('') +
      '</table></div>' +
      `<label class="gap" style="display:block"><input type="checkbox" id="mregroup"> Also write the rows in row groups sized for this table's ${num(c.columns.length)} columns.  <span class="note">For a table written before 20 November 2026, or placed in the bucket by hand, on which a query for every column runs out of memory.  The rows and their order stay the same.</span></label>` +
      '<label class="gap" style="display:block">Astrometry (optional) <input type="file" id="mastro" accept=".json"> <span class="note">A JSON file, <code>{"astrometry": {...}}</code>:  how good the positions are, their epoch and motions, for the match of one object across catalogs.  Without it, what the files say is kept.</span></label>' +
      '<div class="tools gap"><button class="go" id="msave">Save to staging</button><button id="mcancel">Cancel</button><span class="note">Saving rewrites the files, which takes about a minute for a small table.  The result then appears at the top of this page with a Publish button.  A column takes a new name if you change it here (<span class="mono">ra</span> and <span class="mono">dec</span> keep theirs);  queries that use the old name must change.  The rows do not change, and nothing is served until you publish.</span></div></div>';
    slot.scrollIntoView({behavior: 'smooth'});
    $('#mcancel').onclick = () => { slot.innerHTML = ''; };
    $('#msave').onclick = async () => {
      slot.querySelectorAll('input[data-i]').forEach((el) => { c.columns[+el.dataset.i][el.dataset.k] = el.value; });
      const named = (x) => (x.name == null ? x.column_name : x.name.trim());
      const rename = c.columns.filter((x) => named(x) !== x.column_name).map((x) => ({from: x.column_name, to: named(x)}));
      const bad = rename.find((r) => !/^[a-z][a-z0-9_]{0,62}$/.test(r.to));
      if (bad) return toast(`"${bad.to}" cannot be a column name:  lower-case letters, digits and "_", starting with a letter.`);
      if (rename.length && !confirm('Rename ' + rename.map((r) => r.from + ' to ' + r.to).join(', ') + '?\n\nOnce published, queries that use the old name' + (rename.length > 1 ? 's' : '') + ' will fail.')) return;
      let mappingKey = '';
      const astro = $('#mastro').files[0];
      if (astro) {
        try { const m = await post({action: 'upload', filename: 'mapping.json'}); await putFile(m.url, astro, () => {}); mappingKey = m.key; }
        catch (e) { return toast('The astrometry file could not be uploaded:  ' + e.message); }
      }
      act({action: 'describe', folder, description: $('#mdesc').value, rename, rowGroup: $('#mregroup').checked ? 'auto' : '', mappingKey,
           columns: c.columns.map((x) => ({column_name: named(x), unit: x.unit, ucd: x.ucd, description: x.description}))},
          () => { window.scrollTo({top: 0, behavior: 'smooth'}); return 'Rewriting ' + folder + '.  In about a minute it appears at the top of this page, to publish.'; });
    };
  } catch (e) { slot.innerHTML = `<div class="notice err gap">The columns could not be read:  ${esc(e.message)}</div>`; }
}
function short(n) { return n.replace('Amazon ', '').replace('AWS ', '').replace('Elastic Container Service', 'ECS (tasks)').replace('Elastic Load Balancing', 'Load balancer').replace('Virtual Private Cloud', 'Public addresses').replace('Simple Storage Service', 'S3').replace('Elastic File System', 'EFS').replace('EC2 Container Registry (ECR)', 'ECR').replace('Elastic Compute Cloud - Compute', 'EC2'); }
function rel(u, have) { if (!u) return ''; if (u.error) return 'could not check'; const same = have && String(u.tag).replace(/^v/, '') === String(have).replace(/^v/, ''); return `latest release ${esc(u.tag)}${have ? (same ? ' <span class="goodText">(same)</span>' : ' <span class="warnText">(differs)</span>') : ''}`; }
function hoursPicker(hours) {
  setTimeout(() => { const s = $('#hp'); if (s) s.onchange = () => { sessionStorage.setItem('hours', s.value); show(); }; });
  return '<div class="tools"><select id="hp">' + [[6, 'last 6 hours'], [24, 'last 24 hours'], [72, 'last 3 days'], [168, 'last 7 days']].map((m) => `<option value="${m[0]}" ${m[0] === hours ? 'selected' : ''}>${m[1]}</option>`).join('') + '</select></div>';
}
function canaryDetail(l) {
  if (!l || !l.checks || !l.checks.length) return '';
  return '<table class="gap"><tr><th>Check</th><th class="num">Expected</th><th class="num">Got</th><th class="num">Time</th><th>Result</th></tr>' + l.checks.map((c) =>
    `<tr><td>${esc(c.name)}</td><td class="num">${num(c.expected)}</td><td class="num">${num(c.got)}</td><td class="num">${ms(c.ms)}</td><td class="${c.ok ? 'goodText' : 'badText'}">${c.ok ? 'pass' : esc(c.error || 'wrong answer')}</td></tr>`).join('') + '</table>';
}
function datasetTable(d, brief) {
  return '<div class="scroll"><table><tr><th>Table</th><th class="num">Rows</th><th class="num">Size</th><th class="num">Files</th><th class="num">Columns</th><th>Metadata</th><th class="num">Queries, 24 h</th>' + (brief ? '' : '<th>Changed</th><th>Description</th>') + '</tr>' +
    d.tables.map((t) => {
      const meta = t.columns == null ? '<span class="note">unknown</span>' : (t.noUnit || t.noDescription) ? `<span class="note">${t.noDescription ? num(t.noDescription) + ' lack a description' : 'all described'};  ${num(t.noUnit)} have no unit</span>` : 'complete';
      const state = t.served === false ? ' <span class="warnText">(in the bucket, not served)</span>' : t.folder ? '' : ' <span class="warnText">(served, no folder found)</span>';
      return `<tr><td class="mono">${esc(t.table)}${state}</td><td class="num">${num(t.rows)}</td><td class="num">${bytes(t.bytes)}</td><td class="num">${num(t.files)}</td><td class="num">${num(t.columns)}</td><td>${meta}</td><td class="num">${num(t.queries24h)}</td>` +
        (brief ? '' : `<td class="note" style="white-space:nowrap">${when(t.modified)}</td><td class="note">${esc(t.description || '')}</td>`) + '</tr>';
    }).join('') + '</table></div>';
}
function queryCard(title, list, withError) {
  if (!list || !list.length) return '';
  return `<div class="card gap"><h2>${title}</h2><div class="scroll"><table><tr><th>When</th><th>Client</th><th class="num">Time</th><th class="num">Rows</th><th>Query</th></tr>` +
    list.map((r) => `<tr><td class="note" style="white-space:nowrap">${when(r.t)}</td><td class="mono">${esc(r.client)}</td><td class="num">${ms(r.ms)}</td><td class="num">${r.phase === 'ERROR' ? '<span class="badText">failed</span>' : num(r.rows)}</td><td class="mono q">${esc(r.q)}${r.job ? ' <span class="note">(async)</span>' : ''}${withError || r.err ? `<div class="badText">${esc(r.err || '')}</div>` : ''}</td></tr>`).join('') + '</table></div></div>';
}

let turn = 0;
async function show(fresh) {
  const mine = ++turn, main = $('#main');
  if (!main.innerHTML) main.innerHTML = '<p class="note">Reading…</p>';
  try {
    const html = await VIEW[tab](fresh);
    if (mine !== turn) return;
    main.innerHTML = html;
    if (tab !== 'Status') get('status').then(pill).catch(() => {});
    $('#foot').textContent = 'Read ' + new Date().toLocaleTimeString() + '.  Every control used is in the Record.';
  } catch (e) {
    if (mine === turn) main.innerHTML = `<div class="notice err">This view could not be read:  ${esc(e.message)}</div>`;
  }
}
nav(); signIn().then(show).catch((e) => { $('#main').innerHTML = `<div class="notice err">The panel could not start:  ${esc(e.message)}</div>`; });
setInterval(() => { if (document.visibilityState === 'visible' && tab === 'Status') show(true); }, 120000);
