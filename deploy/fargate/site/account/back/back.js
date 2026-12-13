// The way back to a page of the service after signing in on the account page,
// which has a host of its own (security review of 12 December 2026, item 2).
// A new session is good at the door about a minute after it is made (CloudFront's
// copy of the store catches up), and until then the door would send the person
// back to sign in.  So wait here, on the service's host, until the page asked for
// is let in (a redirect back to sign in is seen as one), then go.
(function () {
  'use strict';
  const asked = new URLSearchParams(location.search).get('return') || '';
  // A path of this service only, never another site.
  const back = /^\/[A-Za-z0-9._~\/-]*$/.test(asked) && !asked.includes('//') && !asked.startsWith('/account') ? asked : '/';
  const say = document.getElementById('main');
  say.textContent = 'Taking you back to ' + back + ' as soon as the service knows your sign-in, usually within a minute.';
  (async function () {
    for (let i = 0; i < 24; i++) {
      const r = await fetch(back, {redirect: 'manual', cache: 'no-store', credentials: 'same-origin'}).catch(() => null);
      if (r && r.type !== 'opaqueredirect' && r.status !== 401) break;
      await new Promise((ok) => setTimeout(ok, 5000));
    }
    location.replace(back);
  })();
})();
