// Who a request to Firefly is for, as a statement the TAP server can check.
//
// The proxy tells Firefly its viewer's name and groups, and Firefly's adapter
// sends them on with whatever Firefly asks the TAP server for that person.
// Until 15 December 2026 the TAP server took them on Firefly's word, so whoever
// controlled Firefly's container could have named anyone.  Now the proxy signs
// them, with a key that the proxy and the TAP server have and Firefly has not,
// and the TAP server believes the signed ones alone (TAP/statement.py):
//
//     v1;<name>;<groups>;<until>;<HMAC-SHA256 of all before this semicolon, in hex>
//
// No name or group may hold a semicolon, so it can be read in one way only.
//
// This is njs, nginx's own JavaScript, and not Node:  an old and plain style is
// kept to on purpose.  tests/test_viewer_statement.py runs it in Node, and
// check.sh, beside this, in nginx itself while the image is built.
import crypto from 'crypto';

var HOUR = 3600;

// The end of the statement's life:  a whole hour, between two and three hours off.
// It changes once an hour, because Firefly keeps some of what it fetches by the
// address and the headers sent, and a new header for each request would end that.
function until(now) {
    return (Math.floor(now / HOUR) + 3) * HOUR;
}

// The statement, or '' (no header is then sent, and the request is nobody's).
// `where` must say "outside":  a program inside the task may ask this proxy for
// /firefly/ with any name it likes, and must not be given that name signed.
// The tests are for a character that may not be there, since "$" at the end of
// a pattern is not read alike everywhere.
function statement(key, where, name, groups, now) {
    if (!key || where !== 'outside' || !name) { return ''; }
    groups = groups || '';
    if (name.length > 64 || /[^A-Za-z0-9.@_+-]/.test(name)) { return ''; }
    if (groups.length > 1000 || /[^A-Za-z0-9_,-]/.test(groups)) { return ''; }
    var said = 'v1;' + name + ';' + groups + ';' + until(now);
    return said + ';' + crypto.createHmac('sha256', key).update(said).digest('hex');
}

// For js_set (nginx.conf.template).
function make(r) {
    var v = r.variables;
    return statement(v.statement_key, v.from_inside, v.portal_user, v.portal_groups, Date.now() / 1000);
}

export default { make: make, statement: statement };
