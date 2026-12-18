// The instance's look (INSTANCES-DESIGN.md, 18 December 2026).  brand.py copies what the instance's
// administrators set to /workspace/brand/;  this fills the page from it:  the title, its words, its
// logos, its colors.  Every field is written as text, never as markup, and pictures come only from that
// folder.  With no brand the page keeps what it says itself (the pilot's look).
//
// Loaded in the page's head, so the page is held back (at most WAIT ms) until the brand is known,
// instead of showing one look and then another.
(function () {
    var WAIT = 1500, root = document.documentElement, done = false;
    root.classList.add('brand-wait');
    function show() { if (!done) { done = true; root.classList.remove('brand-wait'); } }
    setTimeout(show, WAIT);

    function each(sel, f) { Array.prototype.forEach.call(document.querySelectorAll(sel), f); }
    function picture(g, cls) {
        var img = document.createElement('img');
        img.src = '/workspace/brand/' + encodeURIComponent(g.file);
        img.alt = g.alt || '';
        if (cls) img.className = cls;
        if (!g.href) return img;
        var a = document.createElement('a');
        a.href = g.href; a.rel = 'noopener';
        a.appendChild(img);
        return a;
    }

    function apply(b) {
        var title = b.title;
        if (title) {
            document.title = document.title.replace(/^Archive in a Box( pilot)?/, title);
            each('[data-brand="title"]', function (e) { e.textContent = title; });
        }
        ['tagline', 'status', 'credit', 'contact', 'homeName', 'about'].forEach(function (k) {
            if (b[k]) each('[data-brand="' + k + '"]', function (e) { e.textContent = b[k]; });
        });
        // The examples ask a table of this instance's own;  what is said of the pilot's AllWISE goes.
        if (b.exampleTable) {
            each('[data-brand-table]', function (e) { e.textContent = b.exampleTable; });
            each('[data-brand-pilot]', function (e) { e.hidden = true; });
            each('[data-brand-cols]', function (e) { e.textContent = e.getAttribute('data-brand-as') || '*'; });
        }
        // Logos:  the header's first two places, and the footer's row.
        if (b.header) {
            ['left', 'right'].forEach(function (side, i) {
                each('[data-brand-logo="' + side + '"]', function (e) {
                    var g = b.header[i];
                    if (!g) { e.remove(); return; }
                    e.replaceWith(picture(g, g.size === 'small' ? 'caltech' : ''));
                });
            });
        }
        if (b.footer) {
            each('[data-brand-logos="footer"]', function (e) {
                e.textContent = '';
                b.footer.forEach(function (g) { e.appendChild(picture(g, g.size === 'large' ? 'tall' : g.size === 'small' ? 'caltech' : '')); });
            });
        }
        if (b.links && b.links.length) {
            each('[data-brand-links]', function (e) {
                e.textContent = '';
                b.links.forEach(function (l, i) {
                    var a = document.createElement('a');
                    a.href = l.href; a.textContent = l.text; a.rel = 'noopener';
                    if (i) e.appendChild(document.createTextNode('  ·  '));
                    e.appendChild(a);
                });
                e.hidden = false;
            });
        }
        var vars = {dark: '--navy', accent: '--orange', link: '--blue', background: '--bg'};
        Object.keys(b.colors || {}).forEach(function (k) {
            if (vars[k] && /^#[0-9a-fA-F]{6}$/.test(b.colors[k])) root.style.setProperty(vars[k], b.colors[k]);
        });
    }

    // The examples name the pilot's address:  on any other host, the page's own.
    function addresses() {
        if (location.hostname === 'aiab.ipac.caltech.edu') return;
        var here = location.protocol + '//' + location.host;
        each('pre, code', function (e) {
            if (e.children.length === 0 && e.textContent.indexOf('https://aiab.ipac.caltech.edu') >= 0) {
                e.textContent = e.textContent.split('https://aiab.ipac.caltech.edu').join(here);
            }
        });
        each('pre', function (e) {
            Array.prototype.forEach.call(e.childNodes, function (n) {
                if (n.nodeType === 3 && n.nodeValue.indexOf('https://aiab.ipac.caltech.edu') >= 0) {
                    n.nodeValue = n.nodeValue.split('https://aiab.ipac.caltech.edu').join(here);
                }
            });
        });
    }

    fetch('/workspace/brand/brand.json', {cache: 'no-store'})
        .then(function (r) { return r.ok ? r.json() : null; })
        .catch(function () { return null; })
        .then(function (b) {
            function go() {
                try { if (b && typeof b === 'object') apply(b); addresses(); } finally { show(); }
            }
            if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', go); else go();
        });
})();
