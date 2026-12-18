// "What do we have on your object?":  one question of every catalog at once (/TAP/search-all, TAP/everywhere.py).
// Everything from the service is written as text, never as markup.
(function () {
    var form = document.getElementById('find'), out = document.getElementById('found');
    if (!form) return;
    var target = form.elements.target, radius = form.elements.radius, go = form.querySelector('button');

    function el(name, text, kind) {
        var e = document.createElement(name);
        if (text) e.textContent = text;
        if (kind) e.className = kind;
        return e;
    }
    function far(deg) {
        return deg < 1 / 60 ? (deg * 3600).toPrecision(2) + '″' : deg < 1 ? (deg * 60).toPrecision(2) + '′' : deg < 10 ? deg.toFixed(1) + '°' : Math.round(deg) + '°';
    }
    function count(n, one, many) { return n.toLocaleString('en-US') + ' ' + (n === 1 ? one : many); }
    // Firefly with the rows counted:  its own address for a TAP search.  (It reaches the service from beside it.)
    function firefly(adql) {
        return '/firefly/?api=tap&service=' + encodeURIComponent('http://localhost/TAP') + '&adql=' + encodeURIComponent(adql) + '&execute=true';
    }
    // A spectrum at the place, in Firefly's spectrum viewer:  its server fetches it from the service beside it.
    function spectrum(table, ra, dec) {
        var source = 'http://localhost/spectrum?POS=' + encodeURIComponent(ra.toFixed(7) + ' ' + dec.toFixed(7)) + '&TABLE=' + encodeURIComponent(table);
        var request = {id: 'IpacTableFromSource', source: source, tbl_id: 'spectrum-' + table, META_INFO: {title: 'Spectrum:  ' + table}};
        return '/firefly/?__action=table.search&request=' + encodeURIComponent(JSON.stringify(request));
    }
    // The light curve at the place, in Firefly's viewer, drawn as the answer's own chart says:  its server
    // fetches it from the service beside it (TAP/timeseries.py).  (Not Firefly's Time Series Tool:  its
    // api=lc does not load an address in Firefly 2026.4.1, seen 17 December 2026.)
    function lightcurve(table, ra, dec) {
        var source = 'http://localhost/lightcurve?POS=' + encodeURIComponent(ra.toFixed(7) + ' ' + dec.toFixed(7)) +
            '&TABLE=' + encodeURIComponent(table) + '&RADIUS=2';
        var request = {id: 'IpacTableFromSource', source: source, tbl_id: 'lightcurve-' + table, META_INFO: {title: 'Light curve:  ' + table}};
        return '/firefly/?__action=table.search&request=' + encodeURIComponent(JSON.stringify(request));
    }
    function nothing(t) {
        if (t.n === null) return 'Could not be searched just now.  Try again shortly.';
        var what = t.kind === 'images' ? 'image' : 'source';
        if (t.nearest === null) return 'No data in this part of the sky:  nothing within 30°.';
        if (t.nearest > 10) return 'No data in this part of the sky:  the nearest ' + what + ' is ' + far(t.nearest) + ' away.';
        return (t.kind === 'images' ? 'No image or light curve covers it.  The nearest one\'s center is ' : 'None.  The nearest source is ') + far(t.nearest) + ' away.';
    }

    // The table's map of the sky (/TAP/coverage), with the place asked marked on it:  the same projection
    // as TAP/coverage.py draws (Mollweide, RA 0 in the middle and increasing to the left).
    // All the maps in one request (/TAP/coverage), asked once:  twelve pictures at once would pass the
    // service's limit of requests in progress for one client, and some would be refused.
    var maps = null;
    function allMaps() {
        if (!maps) maps = fetch('/TAP/coverage').then(function (r) { return r.ok ? r.json() : {tables: {}}; })
            .then(function (a) { return a.tables || {}; }, function () { maps = null; return {}; });
        return maps;
    }
    function map(table, ra, dec, all) {
        var m = all[table];
        if (!m || !/^[A-Za-z0-9+/=]+$/.test(m.png || '')) return document.createTextNode('');
        var box = el('a', '', 'sky'), img = el('img'), mark = el('span', '', 'mark');
        box.href = '/TAP/coverage/' + encodeURIComponent(table) + '.png'; box.target = '_blank'; box.rel = 'noopener';
        box.title = 'Where ' + table + ' has data;  the red cross is the place asked.  Click for a larger map.';
        img.src = 'data:image/png;base64,' + m.png; img.alt = 'Map of where ' + table + ' has data'; img.width = 96; img.height = 48;
        var lat = dec * Math.PI / 180, t = lat;
        for (var i = 0; i < 40; i++) t -= (2 * t + Math.sin(2 * t) - Math.PI * Math.sin(lat)) / Math.max(2 + 2 * Math.cos(2 * t), 1e-6);
        var x = -(((ra + 180) % 360 + 360) % 360 - 180) / 180 * Math.cos(t), y = Math.sin(t);
        mark.style.left = ((x + 1) / 2 * 100).toFixed(2) + '%'; mark.style.top = ((1 - y) / 2 * 100).toFixed(2) + '%';
        box.appendChild(img); box.appendChild(mark);
        return box;
    }

    function show(a, all) {
        out.textContent = '';
        var where = el('p', '', 'where');
        if (a.name) { where.appendChild(el('b', a.name)); where.appendChild(document.createTextNode(', from ' + a.by + ':  ')); }
        where.appendChild(document.createTextNode('RA ' + a.ra.toFixed(5) + ', Dec ' + a.dec.toFixed(5)));
        out.appendChild(where);
        var some = a.tables.filter(function (t) { return t.n; }), none = a.tables.filter(function (t) { return !t.n; });
        if (some.length) {
            var table = el('table'), body = el('tbody');
            some.forEach(function (t) {
                var tr = el('tr'), name = el('td'), says = el('td'), open = el('td', '', 'open'), link = el('a', 'Open in Firefly');
                name.appendChild(el('code', t.table));
                name.appendChild(map(t.table, a.ra, a.dec, all));
                says.textContent = t.kind === 'images' ? count(t.n, 'image covers it', 'images cover it') : count(t.n, 'source', 'sources');
                link.href = firefly(t.adql); link.target = '_blank'; link.rel = 'noopener';
                open.appendChild(link);
                if (t.spectra === true) {
                    var sp = el('a', 'Spectrum here');
                    sp.href = spectrum(t.table, a.ra, a.dec); sp.target = '_blank'; sp.rel = 'noopener';
                    sp.title = 'A spectrum at this place, from every image that covers it:  aperture photometry, one point an image.';
                    open.appendChild(el('br')); open.appendChild(sp);
                }
                if (t.lightcurve === true) {
                    var lc = el('a', 'Light curve here');
                    lc.href = lightcurve(t.table, a.ra, a.dec); lc.target = '_blank'; lc.rel = 'noopener';
                    lc.title = 'Every detection within 2 arcseconds, by band, in Firefly:  nothing cross-matched or averaged.';
                    open.appendChild(el('br')); open.appendChild(lc);
                }
                // Which of them is the object (/TAP/match, TAP/xmatch.py):  filled in when that answer comes.
                if (t.kind !== 'images') { var same = el('span', '', 'same'); same.setAttribute('data-table', t.table); says.appendChild(same); }
                if (typeof t.lightcurves === 'number' && t.lightcurves > 0) {
                    says.appendChild(el('br'));
                    says.appendChild(document.createTextNode(count(t.lightcurves, 'light curve', 'light curves') + ':  Firefly draws each'));
                }
                [name, says, open].forEach(function (c) { tr.appendChild(c); });
                body.appendChild(tr);
            });
            table.appendChild(body); out.appendChild(table);
        } else out.appendChild(el('p', 'No catalog here has anything within this radius.'));
        if (none.length) {
            var more = el('table', '', 'none'), rest = el('tbody');
            none.forEach(function (t) {
                var tr = el('tr'), name = el('td');
                name.appendChild(el('code', t.table));
                name.appendChild(map(t.table, a.ra, a.dec, all));
                tr.appendChild(name); tr.appendChild(el('td', nothing(t)));
                rest.appendChild(tr);
            });
            more.appendChild(rest); out.appendChild(more);
        }
    }

    // The object in each catalog (/TAP/match):  "the same object is likely <id>, 0.4″ away, P = 0.98".
    function sigmas(x) { return x < 10 ? x.toFixed(1) : Math.round(x); }
    function arcsec(x) { return x < 10 ? x.toFixed(2) + '″' : x.toFixed(1) + '″'; }
    function same(m) {
        var by = {};
        (m.tables || []).forEach(function (t) { by[t.table] = t; });
        out.querySelectorAll('span.same').forEach(function (span) {
            var t = by[span.getAttribute('data-table')];
            if (!t || t.error) return;
            span.textContent = '';
            span.appendChild(el('br'));
            var b = t.best;
            if (t.kind === 'detections') {
                // (A catalog with many rows an object:  detections, or light curves of one star by year.)
                if (t.detections) span.appendChild(document.createTextNode(count(t.detections, 'row', 'rows') + ' within ' + arcsec(t.radius) + ' of the object'));
                return;
            }
            if (!b) { span.appendChild(el('span', 'None of them is the object asked about.', 'note')); return; }
            var p = (100 * b.p).toFixed(b.p > 0.99 ? 1 : 0) + '%';
            if (b.verdict === 'uncertain') {
                span.appendChild(el('span', count(t.candidates, 'candidate', 'candidates') + ' near the object, none likely (best ' + p + ')', 'note'));
            } else {
                span.appendChild(document.createTextNode((b.verdict === 'match' ? 'The object:  ' : 'Likely the object:  ')));
                var row = el('a', b.id || 'its row');
                row.href = firefly(t.adql); row.target = '_blank'; row.rel = 'noopener';
                row.title = 'This row in Firefly';
                span.appendChild(row);
                span.appendChild(document.createTextNode(', ' + arcsec(b.sep) + ' away (' + sigmas(b.nsig) + 'σ), ' + p));
            }
            span.title = 'The chance that this row is the object asked about, by position alone:  the separation, the errors '
                + (t.described ? 'the catalog gives' : 'taken as 1″ (the catalog does not say)') + ', and how crowded it is here.'
                + (t.moved_by ? '  Moved ' + arcsec(t.moved_by) + ' by the object\'s motion to the catalog\'s epoch.' : '');
        });
    }

    var latest = 0;
    function search() {
        var mine = ++latest, t = target.value.trim();
        if (!t) { target.focus(); return; }
        go.disabled = true;
        out.textContent = ''; out.appendChild(el('p', 'Asking every catalog…'));
        fetch('/TAP/search-all?TARGET=' + encodeURIComponent(t) + '&RADIUS=' + encodeURIComponent(radius.value))
            .then(function (r) {
                return r.json().catch(function () {
                    throw new Error(r.status === 429 ? 'Too many requests at once.  Try again shortly.' : 'The service did not answer.  Try again shortly.');
                });
            })
            .then(function (a) {
                if (mine !== latest) return;
                if (a.error) throw new Error(a.error);
                return allMaps().then(function (all) {
                    if (mine !== latest) return;
                    show(a, all);
                    fetch('/TAP/match?TARGET=' + encodeURIComponent(t)).then(function (r) { return r.ok ? r.json() : null; })
                        .then(function (m) { if (m && mine === latest) same(m); }, function () {});
                });
            })
            .catch(function (e) {
                if (mine !== latest) return;
                out.textContent = ''; out.appendChild(el('p', e.message || 'The service did not answer.  Try again shortly.', 'wrong'));
            })
            .then(function () { if (mine === latest) go.disabled = false; });
        // The address says what was asked, so it can be kept or sent to someone.
        history.replaceState(null, '', '/?target=' + encodeURIComponent(t) + '&radius=' + encodeURIComponent(radius.value));
    }
    form.addEventListener('submit', function (e) { e.preventDefault(); search(); });

    var asked = new URLSearchParams(location.search);
    if (asked.get('target')) {
        target.value = asked.get('target').slice(0, 80);
        if (Array.prototype.some.call(radius.options, function (o) { return o.value === asked.get('radius'); })) radius.value = asked.get('radius');
        search();
    }
})();
