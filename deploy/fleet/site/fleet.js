'use strict';
// The fleet view's script (INSTANCES-DESIGN.md, phase 5).  A file of its own so that the page's
// Content-Security-Policy can allow script from this site's own files alone.  Everything drawn from an
// answer goes through esc():  instance titles and alert details are text others wrote.
const $ = (s) => document.querySelector(s);
const esc = (v) => String(v ?? '').replace(/[&<>"']/g, (c) => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));
const num = (v) => v == null ? '' : Number(v).toLocaleString('en-US');
const money = (v) => v == null ? '' : '$' + Number(v).toFixed(2);
const ago = (t) => { if (!t) return ''; const s = Math.max(0, Date.now() / 1000 - t); return s < 90 ? Math.round(s) + ' s ago' : s < 5400 ? Math.round(s / 60) + ' min ago' : s < 129600 ? Math.round(s / 3600) + ' h ago' : Math.round(s / 86400) + ' d ago'; };
// Only an https address is drawn as a link.
const link = (u, text) => (typeof u === 'string' && /^https:\/\/[A-Za-z0-9.-]+(\/[^\s"'<>]*)?$/.test(u)) ? `<a href="${esc(u)}" rel="noopener noreferrer" target="_blank">${esc(text)}</a>` : '';

// ---- sign-in (as the control panel's) --------------------------------------
let CONFIG = null;
const b64url = (b) => btoa(String.fromCharCode(...new Uint8Array(b))).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
const token = () => sessionStorage.getItem('fleetToken') || '';
async function goSignIn() {
  const verifier = b64url(crypto.getRandomValues(new Uint8Array(48)));
  const state = b64url(crypto.getRandomValues(new Uint8Array(16)));
  sessionStorage.setItem('pkce', verifier); sessionStorage.setItem('oauthState', state);
  const challenge = b64url(await crypto.subtle.digest('SHA-256', new TextEncoder().encode(verifier)));
  location.assign(`https://${CONFIG.host}/oauth2/authorize?` + new URLSearchParams({response_type: 'code', client_id: CONFIG.client, redirect_uri: CONFIG.returnTo,
    scope: 'openid email aws.cognito.signin.user.admin', state, code_challenge: challenge, code_challenge_method: 'S256'}));
  return new Promise(() => {});
}
async function signIn() {
  CONFIG = await (await fetch('/api/config', {cache: 'no-store'})).json();
  if (!CONFIG.signIn) return;
  const q = new URLSearchParams(location.search);
  if (q.get('code')) {
    const ok = q.get('state') && q.get('state') === sessionStorage.getItem('oauthState');
    const r = ok && await fetch(`https://${CONFIG.host}/oauth2/token`, {method: 'POST', headers: {'Content-Type': 'application/x-www-form-urlencoded'},
      body: new URLSearchParams({grant_type: 'authorization_code', client_id: CONFIG.client, code: q.get('code'), redirect_uri: CONFIG.returnTo, code_verifier: sessionStorage.getItem('pkce') || ''})});
    const t = r && r.ok ? await r.json() : null;
    sessionStorage.removeItem('pkce'); sessionStorage.removeItem('oauthState');
    if (t && t.access_token) sessionStorage.setItem('fleetToken', t.access_token);
    history.replaceState(null, '', location.pathname);
    if (!t) { $('#state').innerHTML = 'Sign-in did not complete.  <a href="/">Try again</a>'; return new Promise(() => {}); }
  } else if (q.get('error')) {
    $('#state').innerHTML = `Sign-in was refused:  ${esc(q.get('error_description') || q.get('error'))}.  <a href="/">Try again</a>`;
    return new Promise(() => {});
  }
  if (!token()) return goSignIn();
  const out = $('#signout'); out.hidden = false;
  out.onclick = () => { sessionStorage.removeItem('fleetToken'); location.assign(`https://${CONFIG.host}/logout?` + new URLSearchParams({client_id: CONFIG.client, logout_uri: CONFIG.returnTo})); };
}
async function fleet() {
  const r = await fetch('/api/fleet', {cache: 'no-store', headers: token() ? {'X-Fleet-Token': token()} : {}});
  if (r.status === 401 && CONFIG && CONFIG.signIn) { sessionStorage.removeItem('fleetToken'); await goSignIn(); }
  const body = await r.json().catch(() => ({error: 'The answer could not be read (' + r.status + ').'}));
  if (!r.ok) throw new Error(body.error || ('HTTP ' + r.status));
  return body;
}

// ---- drawing ------------------------------------------------------------------
const STATE = {running: 'running', standby: 'standby', elsewhere: 'elsewhere', 'not made': 'notmade', unknown: 'unknown'};
function bars(days) {
  if (!days || !days.length) return '';
  const top = Math.max(1, ...days.map((d) => d.requests));
  return '<span class="bars" title="Requests a day">' + days.map((d) => `<span style="height:${Math.max(1, Math.round(20 * d.requests / top))}px" title="${esc(d.day)}:  ${num(d.requests)}"></span>`).join('') + '</span>';
}
function alerts(l) {
  if (!l.alerts) return '<span class="pill none">unknown</span>';
  if (!l.alerts.length) return '<span class="pill ok">all ok</span>';
  return l.alerts.map((a) => `<div><span class="pill ${a.state === 'alert' ? 'bad' : 'warn'}">${esc(a.rule)}</span> <span class="small quiet">${esc(a.detail)}</span></div>`).join('');
}
function canary(c) {
  if (!c) return '<span class="pill none">none</span>';
  if (c.skipped) return `<span class="pill none">not run</span><div class="small quiet">${esc(c.skipped)}, ${esc(ago(+c.at))}</div>`;
  return `<span class="pill ${c.ok ? 'ok' : 'bad'}">${c.ok ? 'passing' : 'failing'}</span><div class="small quiet">${num(c.checks)} checks, ${esc(ago(+c.at))}${c.failed && c.failed.length ? ';  failed:  ' + esc(c.failed.join(', ')) : ''}</div>`;
}
function schedule(s) {
  if (!s) return '';
  if (!s.on) return 'off';
  const names = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'];
  const days = (s.days || []).map((d) => names[d] || '?').join(' ');
  return `${esc(days)} ${esc(s.start)} to ${esc(s.end)}`;
}
function draw(f) {
  const rows = f.instances.map((l) => `<tr>
    <td><b>${esc(l.instance)}</b><div class="small quiet">${esc(l.title)}</div>${l.problems && l.problems.length ? '<ul class="problems">' + l.problems.map((p) => `<li>${esc(p)}</li>`).join('') + '</ul>' : ''}</td>
    <td><span class="pill ${STATE[l.state] || 'unknown'}">${esc(l.state)}</span>${l.tasks ? `<div class="small quiet">${num(l.tasks.running)} of ${num(l.tasks.desired)} tasks</div>` : ''}<div class="small quiet">schedule:  ${schedule(l.schedule)}</div></td>
    <td><code>${esc(l.release || '')}</code></td>
    <td>${alerts(l)}</td>
    <td>${canary(l.canary)}</td>
    <td class="n">${l.data ? num(l.data.tables) + '<div class="small quiet">' + num(l.data.rows) + ' rows</div>' : l.state === 'elsewhere' || l.state === 'not made' ? '' : '<span class="small quiet">not known yet</span>'}</td>
    <td class="n">${l.requests == null ? '' : num(l.requests)}${bars(l.byDay)}</td>
    <td class="n">${l.hours == null ? '' : num(l.hours) + ' h'}</td>
    <td class="n">${l.cost ? money(l.cost.estimate) : ''}</td>
    <td>${link(l.service, 'service')}<br>${link(l.panel, 'panel')}</td></tr>`).join('');
  $('#fleet').innerHTML = `<h2>Instances (${f.instances.length})</h2>
    <table><tr><th>Instance</th><th>State</th><th>Release</th><th>Alerts</th><th>Canary</th><th class="n">Tables</th>
    <th class="n">Requests, ${f.days} days</th><th class="n">Running, ${f.days} days</th><th class="n">Cost, ${f.days} days (est.)</th><th>Pages</th></tr>${rows}</table>`;
  $('#releases').innerHTML = `<h2>Releases</h2><table><tr><th>Release</th><th>Built</th><th>Firefly</th><th>Run by</th></tr>` +
    f.releases.map((r) => `<tr><td><code>${esc(r.release)}</code></td><td>${esc((r.built || '').replace('T', ' ').slice(0, 16))} UTC</td><td>${esc(r.firefly || '')}</td><td>${esc(r.runBy.join(', '))}</td></tr>`).join('') + '</table>';
  const c = f.accountCost || {};
  $('#notes').innerHTML = `<p>Tables, alerts and canary are each instance's own panel's, as that panel last saw them (its tables are known once its Datasets tab has been opened).  Requests are its CloudFront distribution's;  running hours are hours in which its service had a task.  <b>Cost is an estimate:</b>  running hours times the task's price, and about $30 a month standing (load balancer, firewall and the rest).  ` +
    (c.total != null ? `The whole AWS account spent ${money(c.total)} from ${esc(c.from)} to ${esc(c.to)}, all instances and its other work together, by Cost Explorer.` : '') + `</p><p>As of ${esc(new Date(f.asOf * 1000).toLocaleString())}.</p>`;
  $('#state').textContent = '';
}
async function show() {
  $('#state').textContent = 'Loading…';
  try {
    const f = await fleet();
    if (f.user) $('#who').textContent = f.user;
    draw(f);
  } catch (e) { $('#state').textContent = 'The fleet could not be read:  ' + e.message; }
}
$('#refresh').onclick = show;
signIn().then(show);
