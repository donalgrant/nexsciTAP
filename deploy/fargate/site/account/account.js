// The account page (TAP/account.py is its server side).  The page signs a
// person in through the service's user pool (stack aiab-people), holds
// Cognito's access token in this page's memory only, and sends it in
// X-Account-Token.  Never in the browser's storage, where any script of this
// host, Firefly's among them, could read it (security review of 12 December
// 2026);  a reload of the page asks Cognito again, usually without a password.
// An authenticator app is added by asking Cognito directly, with that token.
(function () {
  'use strict';
  const $ = (s) => document.querySelector(s);
  const esc = (s) => String(s).replace(/[&<>"']/g, (c) => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));
  const b64url = (bytes) => btoa(String.fromCharCode(...new Uint8Array(bytes))).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
  const day = (t) => new Date(t * 1000).toISOString().slice(0, 10);
  const KEY = 'accountToken';
  const returnTo = location.origin + '/account/';
  let CONFIG = null;
  let held = '';
  const token = () => held;
  sessionStorage.removeItem(KEY);                  // where an earlier version of this page kept it
  const main = (html) => { $('#main').innerHTML = html; };
  // The page has a host of its own (config.json "account";  security review of 12 December
  // 2026, item 2), so that no script of the service's host, Firefly's among them, shares its
  // origin.  The browser's session is still the service's own cookie:  the page hands the
  // service a code good once (TAP/account.py, "handoff"), and the service sets the cookie.
  const apart = () => !!(CONFIG && CONFIG.account && location.hostname === CONFIG.account);
  // Whether every sign-in needs a code (the pool's SecondFactor, deploy/people/stack.yaml).  Then
  // whoever is signed in here has an app, whatever Cognito lists for them:  it lists none for a
  // person who added theirs while signing in (tried, 16 December 2026);  and there is no way to stop.
  const required = () => !!(CONFIG && CONFIG.secondFactor === 'required');
  const service = () => (apart() ? 'https://' + CONFIG.service : location.origin);
  // The SHA-256 of a request's body, in hex:  the page's two requests go from CloudFront to the
  // store keeper, signed by the distribution, and that signing needs the body's hash from the sender
  // (an origin access control does not hash a body).  Harmless where they go to the service instead.
  async function digest(text) {
    const h = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(text));
    return Array.from(new Uint8Array(h), (b) => b.toString(16).padStart(2, '0')).join('');
  }

  async function toService(asked) {
    const body = new URLSearchParams(asked).toString();
    const r = await fetch(service() + '/account/session', {method: 'POST', credentials: 'include', cache: 'no-store',
      headers: {'Content-Type': 'application/x-www-form-urlencoded', 'x-amz-content-sha256': await digest(body)}, body});
    const out = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(out.error || `HTTP ${r.status}`);
    return out;
  }

  async function goSignIn() {
    const verifier = b64url(crypto.getRandomValues(new Uint8Array(48)));
    const state = b64url(crypto.getRandomValues(new Uint8Array(16)));
    sessionStorage.setItem('pkce', verifier); sessionStorage.setItem('oauthState', state);
    const challenge = b64url(await crypto.subtle.digest('SHA-256', new TextEncoder().encode(verifier)));
    location.assign(`https://${CONFIG.host}/oauth2/authorize?` + new URLSearchParams({response_type: 'code', client_id: CONFIG.client,
      redirect_uri: returnTo, scope: 'openid email aws.cognito.signin.user.admin', state, code_challenge: challenge, code_challenge_method: 'S256'}));
  }

  async function signOut() {
    // The browser's session at the door ends too (its cookie goes, and its key in the store).
    const id = sessionStorage.getItem('sessionId');
    // If neither could be done the browser is still signed in to the service, until the
    // session's eight hours are up:  say so, and let the person try again, before the
    // sign-in here is ended and with it the means to end the session.
    let ended = !(id && token()), cleared = !apart();
    if (!ended) ended = await ask({action: 'endsession', id}).then(() => true, () => false);
    if (!cleared) cleared = await toService({end: '1'}).then(() => true, () => false);
    if (!ended && !cleared && !confirm('The service could not be told to end this browser\'s session, so it stays signed in ' +
        'to the service for up to eight hours.  Choose Cancel to stay here and try again, or OK to sign out of this page anyway.')) return;
    held = ''; sessionStorage.removeItem('sessionId'); sessionStorage.removeItem('sessionUntil');
    location.assign(`https://${CONFIG.host}/logout?` + new URLSearchParams({client_id: CONFIG.client, logout_uri: returnTo}));
  }

  // Back from Cognito with a code:  trade it for tokens.  Returns false if sign-in failed (and says so).
  // Sent here to sign in from another page of the service (the door does this outside Caltech):
  // back there once signed in.  A path of this service only, never another site.
  function keepReturn() {
    const back = new URLSearchParams(location.search).get('return') || '';
    if (/^\/[A-Za-z0-9._~\/-]*$/.test(back) && !back.includes('//') && !back.startsWith('/account')) {
      sessionStorage.setItem('returnTo', back);
    }
  }
  // A new session is good at the door about a minute after it is made (CloudFront's copy of the
  // store catches up), and until then the door would send the person back here.  So wait until
  // the page asked for is let in (a redirect back to sign in is seen as one), then go.
  async function goBack() {
    const back = sessionStorage.getItem('returnTo');
    sessionStorage.removeItem('returnTo');
    if (!back) return false;
    if (apart()) { location.assign(service() + '/account/back/?' + new URLSearchParams({return: back})); return true; }
    main(`<div class="notice">Signed in.  Taking you back to <code>${esc(back)}</code> as soon as the service knows your sign-in, usually within a minute.</div>`);
    for (let i = 0; i < 24; i++) {
      const r = await fetch(back, {redirect: 'manual', cache: 'no-store', credentials: 'same-origin'}).catch(() => null);
      if (r && r.type !== 'opaqueredirect' && r.status !== 401) break;
      await new Promise((ok) => setTimeout(ok, 5000));
    }
    location.assign(back);
    return true;
  }

  async function finishSignIn() {
    const q = new URLSearchParams(location.search);
    if (q.get('error')) {
      history.replaceState(null, '', '/account/');
      // Our own words, not the address's:  anyone can send a person a link to this page with text of
      // their choosing in error_description (security review of 12 December 2026, item 5).
      const code = /^[a-z_]{1,40}$/.test(q.get('error')) ? ` (${q.get('error')})` : '';
      main(`<div class="notice err">Sign-in did not finish${esc(code)}.  Try again;  if it goes on failing, write to the service's administrator.</div><p><button class="act main" id="in">Sign in</button></p>`);
      $('#in').onclick = goSignIn;
      return false;
    }
    if (!q.get('code')) return true;
    const ok = q.get('state') && q.get('state') === sessionStorage.getItem('oauthState');
    let t = null;
    if (ok) {
      const r = await fetch(`https://${CONFIG.host}/oauth2/token`, {method: 'POST', headers: {'Content-Type': 'application/x-www-form-urlencoded'},
        body: new URLSearchParams({grant_type: 'authorization_code', client_id: CONFIG.client, code: q.get('code'), redirect_uri: returnTo,
          code_verifier: sessionStorage.getItem('pkce') || ''})}).catch(() => null);
      t = r && r.ok ? await r.json() : null;
    }
    sessionStorage.removeItem('pkce'); sessionStorage.removeItem('oauthState');
    history.replaceState(null, '', '/account/');
    if (t && t.access_token) {
      held = t.access_token;
      // A session for this browser at the service's door:  the service sees the pages, Firefly and TAP
      // asked from this browser as this person's, not the address's.  Its token is a cookie no script reads.
      try {
        const o = apart() ? await toService({code: (await ask({action: 'handoff'})).code}) : await ask({action: 'session'});
        sessionStorage.setItem('sessionId', o.session); sessionStorage.setItem('sessionUntil', o.until);
        if (await goBack()) return false;
      } catch (e) { /* the page works without it */ }
      return true;
    }
    main('<div class="notice err">Sign-in did not complete.</div><p><button class="act main" id="in">Try again</button></p>');
    $('#in').onclick = goSignIn;
    return false;
  }

  async function ask(asked) {
    const body = JSON.stringify(asked);
    const r = await fetch('/account/api', {method: 'POST', cache: 'no-store',
      headers: {'Content-Type': 'application/json', 'X-Account-Token': token(), 'x-amz-content-sha256': await digest(body)}, body});
    if (r.status === 401) { held = ''; sessionStorage.removeItem('sessionId'); signedOut('Your sign-in has ended.'); throw new Error('signed out'); }
    const out = await r.json().catch(() => ({error: `The service could not answer (${r.status}).  If the service is paused, try again in its hours.`}));
    if (!r.ok) throw new Error(out.error || `HTTP ${r.status}`);
    return out;
  }

  // Cognito's own API, for the authenticator app;  the page's access token is the credential.
  async function cognito(action, body) {
    const region = CONFIG.pool.split('_')[0];
    const r = await fetch(`https://cognito-idp.${region}.amazonaws.com/`, {method: 'POST',
      headers: {'Content-Type': 'application/x-amz-json-1.1', 'X-Amz-Target': 'AWSCognitoIdentityProviderService.' + action},
      body: JSON.stringify(Object.assign({AccessToken: token()}, body))});
    const out = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(out.message || out.__type || `HTTP ${r.status}`);
    return out;
  }

  function signedOut(why) {
    main(`${why ? `<div class="notice">${esc(why)}</div>` : ''}
      <p>Sign in with the email address your invitation came to.  The first time, use the temporary password it gave, and choose your own.${required() ? '  Every sign-in also asks for a code from an authenticator app (Google Authenticator, Authy, 1Password and the like);  if you have not added one, the sign-in page has you do it.' : ''}</p>
      <p><button class="act main" id="in">Sign in</button></p>`);
    $('#in').onclick = goSignIn;
  }

  function tokensTable(list) {
    if (!list.length) return '<p>You have no access tokens.</p>';
    return `<table><thead><tr><th>Name</th><th>Made</th><th>Good until</th><th>Its hash begins</th><th></th></tr></thead><tbody>${
      list.map((t) => `<tr><td${t.expired ? ' class="gone"' : ''}>${esc(t.name)}</td><td class="when">${day(t.made)}</td>
        <td class="when${t.expired ? ' gone' : ''}">${t.expired ? 'expired ' : ''}${day(t.until)}</td><td><code>${esc(t.id)}</code></td>
        <td><button class="act" data-revoke="${esc(t.id)}">Revoke</button></td></tr>`).join('')}</tbody></table>`;
  }

  function fresh(tok) {
    return `<div class="fresh"><p><b>Your new token.</b>  Copy it now:  it is shown this once, and the service keeps only its hash.</p>
      <div class="addr"><code class="tok" id="tok">${esc(tok)}</code><button class="copy" type="button" id="copytok">Copy</button></div>
      <p>From Python (pyvo), with <code>TOKEN</code> the token:</p>
<pre>import pyvo, requests
session = requests.Session()
session.headers['Authorization'] = 'Bearer ' + TOKEN
tap = pyvo.dal.TAPService('${esc(service())}/TAP', session=session)</pre>
      <p>From curl:  <code>curl -H "Authorization: Bearer $TOKEN"</code> and the rest of the request as usual.  From TOPCAT:  its TAP window's Log In, any user name, the token as the password.</p></div>`;
  }

  async function show(state, made) {
    const n = state.tokens.filter((t) => !t.expired).length;
    const until = +sessionStorage.getItem('sessionUntil');
    const session = until > Date.now() / 1000
      ? `<p class="notice">This browser is signed in to the service until ${new Date(until * 1000).toLocaleTimeString([], {hour: '2-digit', minute: '2-digit'})}:  what you ask of it here, in <a href="${esc(service())}/firefly/">Firefly</a> and through TAP, is counted as yours, not your address's.  Signing out ends it.</p>`
      : '<p class="notice">This browser is not signed in to the service itself, only to this page.  Sign out and in again to have the service know you.</p>';
    const groups = (state.groups || []).length ? `;  groups ${state.groups.map((g) => `<b>${esc(g)}</b>`).join(', ')}` : '';
    main(`<div class="who"><span>Signed in as <b>${esc(state.user)}</b>${groups}</span><button class="act" id="out">Sign out</button></div>
      ${state.goodUntil ? `<p class="notice${state.ends * 1000 - Date.now() < 30 * 86400e3 ? ' err' : ''}">Your account is good until <b>${esc(state.goodUntil)}</b>.${state.ends * 1000 - Date.now() < 30 * 86400e3 ? '  Write to the service\'s administrator to have it renewed;  your tokens and sign-in stop with it.' : ''}</p>` : ''}
      ${session}
      <section><h2>Access tokens</h2>
        <p>A token stands for you:  whoever holds it can query the service as you, until it expires or you revoke it.  Keep it out of notebooks and code you share.</p>
        ${made ? fresh(made) : ''}
        <div id="err"></div>
        ${tokensTable(state.tokens)}
        <form class="row" id="make"><label>Name<input id="name" maxlength="60" placeholder="laptop, a notebook, a script" required></label>
          <label>Days it lasts<input id="days" type="number" min="1" max="${state.mostDays}" value="${state.days || 30}" style="width:6em"></label>
          <button class="act main" ${n >= state.most ? 'disabled' : ''}>Make a token</button></form>
        <p style="color:#666;font-size:.9em">At most ${state.most} tokens in force, each for at most ${state.mostDays} days, and none past the end of your account.  A new or revoked token takes effect within about a minute.</p>
      </section>
      <section><h2>Authenticator app</h2><div id="mfa">${required()
        ? '<p>Your sign-in asks for a code from your authenticator app, as everyone\'s does.  To move to a new phone or another app, do it here while you still have the old one.  If you have lost it, write to the service\'s administrator.</p><p><button class="act" id="mfaon">Change to another app</button></p>'
        : state.mfa
        ? '<p>Your sign-in asks for a code from your authenticator app.</p><p><button class="act" id="mfaoff">Stop asking for a code</button></p>'
        : '<p>Your sign-in asks for a password only.  You may add an authenticator app (Google Authenticator, Authy, 1Password and the like), so that it also asks for a code.</p><p><button class="act" id="mfaon">Add an authenticator app</button></p>'}</div></section>`);
    $('#out').onclick = signOut;
    if (made) $('#copytok').onclick = () => navigator.clipboard.writeText(made).then(() => { $('#copytok').textContent = 'Copied'; },
      () => { getSelection().selectAllChildren($('#tok')); $('#copytok').textContent = 'Selected'; });
    const err = (e) => { $('#err').innerHTML = `<div class="notice err">${esc(e.message)}</div>`; };
    $('#make').onsubmit = async (ev) => {
      ev.preventDefault();
      try {
        const out = await ask({action: 'make', name: $('#name').value, days: +$('#days').value});
        show(Object.assign(state, {tokens: out.tokens}), out.token);
      } catch (e) { if (e.message !== 'signed out') err(e); }
    };
    document.querySelectorAll('[data-revoke]').forEach((b) => { b.onclick = async () => {
      if (!confirm('Revoke this token?  Whatever uses it will be refused within about a minute.')) return;
      try { const out = await ask({action: 'revoke', id: b.dataset.revoke}); show(Object.assign(state, {tokens: out.tokens})); }
      catch (e) { if (e.message !== 'signed out') err(e); }
    }; });
    if ($('#mfaon')) $('#mfaon').onclick = () => addApp(state);
    if ($('#mfaoff')) $('#mfaoff').onclick = async () => {
      try { await cognito('SetUserMFAPreference', {SoftwareTokenMfaSettings: {Enabled: false, PreferredMfa: false}}); show(Object.assign(state, {mfa: false})); }
      catch (e) { $('#mfa').insertAdjacentHTML('beforeend', `<div class="notice err">${esc(e.message)}</div>`); }
    };
  }

  async function addApp(state) {
    const box = $('#mfa');
    try {
      const {SecretCode} = await cognito('AssociateSoftwareToken', {});
      const label = encodeURIComponent('Archive in a Box:' + state.user);
      const uri = `otpauth://totp/${label}?secret=${SecretCode}&issuer=${encodeURIComponent('Archive in a Box')}`;
      box.innerHTML = `<p>In your authenticator app, add an account and <b>scan this code</b> with your phone.${required() ? '  (The app you use now goes on working until the new one\'s code is checked, and then stops.)' : ''}</p>
        <p>${window.QR.svg(uri, 240)}</p>
        <p style="font-size:.9em">On this phone already?  <a href="${esc(uri)}">Open it in your authenticator app</a>.</p>
        <details style="font-size:.9em"><summary>Cannot scan it?</summary><p>Choose "enter a setup key" in the app, and give it this key:</p><p class="secret">${esc(SecretCode)}</p></details>
        <form class="row" id="verify"><label>The six-digit code the app now shows<input id="code" inputmode="numeric" pattern="[0-9]{6}" maxlength="6" required style="width:8em"></label>
        <button class="act main">Check it</button><button class="act" type="button" id="cancel">Cancel</button></form><div id="merr"></div>`;
      $('#cancel').onclick = () => show(state);
      $('#verify').onsubmit = async (ev) => {
        ev.preventDefault();
        try {
          const v = await cognito('VerifySoftwareToken', {UserCode: $('#code').value.trim(), FriendlyDeviceName: 'authenticator'});
          if (v.Status !== 'SUCCESS') throw new Error('That code was not right.  Try the next one the app shows.');
          await cognito('SetUserMFAPreference', {SoftwareTokenMfaSettings: {Enabled: true, PreferredMfa: true}});
          show(Object.assign(state, {mfa: true}));
        } catch (e) { $('#merr').innerHTML = `<div class="notice err">${esc(e.message)}</div>`; }
      };
    } catch (e) { box.insertAdjacentHTML('beforeend', `<div class="notice err">${esc(e.message)}</div>`); }
  }

  async function start() {
    CONFIG = await (await fetch('/account/config.json', {cache: 'no-store'})).json();
    keepReturn();
    if (!(await finishSignIn())) return;
    if (!token()) return signedOut('');
    try { show(await ask({action: 'list'})); } catch (e) { if (e.message !== 'signed out') main(`<div class="notice err">${esc(e.message)}</div>`); }
  }

  start().catch((e) => main(`<div class="notice err">The page could not start:  ${esc(e.message)}</div>`));
})();
