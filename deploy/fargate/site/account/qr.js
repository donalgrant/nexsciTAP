// A QR code (ISO/IEC 18004) of a short text, as a square of true (dark) and false, and as SVG.
// The account page shows one so that a phone's authenticator app can be given its key by the
// camera.  It is made here, in the page:  what it holds is the person's secret key, which goes
// to no other host and through no library of someone else's.
//
// Bytes only, error correction level M (15 percent), versions 1 to 15 (at most 412 bytes).
(function (root) {
  'use strict';
  // Level M, by version:  error-correction bytes in each block, and the number of blocks.
  const ECC = [0, 10, 16, 26, 18, 24, 16, 18, 22, 22, 26, 30, 22, 22, 24, 24];
  const BLOCKS = [0, 1, 1, 1, 2, 2, 4, 4, 4, 5, 5, 5, 8, 9, 9, 10];
  const MOST = 15;

  // Modules left for data and error correction once the fixed patterns are drawn.
  function rawModules(v) {
    let n = (16 * v + 128) * v + 64;
    if (v >= 2) { const a = Math.floor(v / 7) + 2; n -= (25 * a - 10) * a - 55; if (v >= 7) n -= 36; }
    return n;
  }
  const dataBytes = (v) => Math.floor(rawModules(v) / 8) - ECC[v] * BLOCKS[v];

  // Reed and Solomon's code over the field of 256 elements (polynomial 0x11D).
  function times(x, y) {
    let z = 0;
    for (let i = 7; i >= 0; i--) { z = (z << 1) ^ ((z >>> 7) * 0x11D); z ^= ((y >>> i) & 1) * x; }
    return z;
  }
  function divisor(degree) {
    const out = new Array(degree).fill(0); out[degree - 1] = 1;
    let r = 1;
    for (let i = 0; i < degree; i++) {
      for (let j = 0; j < degree; j++) { out[j] = times(out[j], r); if (j + 1 < degree) out[j] ^= out[j + 1]; }
      r = times(r, 2);
    }
    return out;
  }
  function remainder(data, div) {
    const out = new Array(div.length).fill(0);
    for (const b of data) { const f = b ^ out.shift(); out.push(0); div.forEach((c, i) => { out[i] ^= times(c, f); }); }
    return out;
  }

  function codewords(bytes, v) {
    const bits = [], put = (value, n) => { for (let i = n - 1; i >= 0; i--) bits.push((value >>> i) & 1); };
    const room = dataBytes(v) * 8;
    put(4, 4); put(bytes.length, v < 10 ? 8 : 16); bytes.forEach((b) => put(b, 8));
    put(0, Math.min(4, room - bits.length)); put(0, (8 - bits.length % 8) % 8);
    for (let pad = 0xEC; bits.length < room; pad ^= 0xEC ^ 0x11) put(pad, 8);
    const data = [];
    for (let i = 0; i < bits.length; i += 8) data.push(parseInt(bits.slice(i, i + 8).join(''), 2));
    // In blocks, the first ones a byte shorter, each with its own correction;  then interleaved.
    const n = BLOCKS[v], raw = Math.floor(rawModules(v) / 8), short = n - raw % n, size = Math.floor(raw / n) - ECC[v];
    const div = divisor(ECC[v]), parts = [];
    for (let i = 0, at = 0; i < n; i++) { const d = data.slice(at, at += size + (i < short ? 0 : 1)); parts.push([d, remainder(d, div)]); }
    const out = [];
    for (let i = 0; i <= size; i++) parts.forEach(([d]) => { if (i < d.length) out.push(d[i]); });
    for (let i = 0; i < ECC[v]; i++) parts.forEach(([, e]) => out.push(e[i]));
    return out;
  }

  const MASKS = [(x, y) => (x + y) % 2, (x, y) => y % 2, (x) => x % 3, (x, y) => (x + y) % 3,
    (x, y) => (Math.floor(x / 3) + Math.floor(y / 2)) % 2, (x, y) => x * y % 2 + x * y % 3,
    (x, y) => (x * y % 2 + x * y % 3) % 2, (x, y) => ((x + y) % 2 + x * y % 3) % 2];

  function draw(words, v, mask) {
    const n = 17 + 4 * v, dark = [], fixed = [];
    for (let i = 0; i < n; i++) { dark.push(new Array(n).fill(false)); fixed.push(new Array(n).fill(false)); }
    const set = (x, y, on) => { if (x >= 0 && y >= 0 && x < n && y < n) { dark[y][x] = !!on; fixed[y][x] = true; } };
    for (let i = 0; i < n; i++) { set(6, i, i % 2 === 0); set(i, 6, i % 2 === 0); }                 // timing
    for (const [cx, cy] of [[3, 3], [n - 4, 3], [3, n - 4]]) {                                       // the three corners
      for (let dy = -4; dy <= 4; dy++) for (let dx = -4; dx <= 4; dx++) { const d = Math.max(Math.abs(dx), Math.abs(dy)); set(cx + dx, cy + dy, d !== 2 && d !== 4); }
    }
    if (v >= 2) {                                                                                    // alignment
      const a = Math.floor(v / 7) + 2, step = Math.ceil((v * 4 + 4) / (a * 2 - 2)) * 2, at = [6];
      for (let p = n - 7; at.length < a; p -= step) at.splice(1, 0, p);
      at.forEach((cx, i) => at.forEach((cy, j) => {
        if ((i === 0 && j === 0) || (i === 0 && j === a - 1) || (i === a - 1 && j === 0)) return;
        for (let dy = -2; dy <= 2; dy++) for (let dx = -2; dx <= 2; dx++) set(cx + dx, cy + dy, Math.max(Math.abs(dx), Math.abs(dy)) !== 1);
      }));
    }
    let r = mask;                                                                                    // format:  level M is 00
    for (let i = 0; i < 10; i++) r = (r << 1) ^ ((r >>> 9) * 0x537);
    const f = (mask << 10 | r) ^ 0x5412, fb = (i) => (f >>> i) & 1;
    for (let i = 0; i <= 5; i++) set(8, i, fb(i));
    set(8, 7, fb(6)); set(8, 8, fb(7)); set(7, 8, fb(8));
    for (let i = 9; i < 15; i++) set(14 - i, 8, fb(i));
    for (let i = 0; i < 8; i++) set(n - 1 - i, 8, fb(i));
    for (let i = 8; i < 15; i++) set(8, n - 15 + i, fb(i));
    set(8, n - 8, true);
    if (v >= 7) {                                                                                    // version
      let q = v;
      for (let i = 0; i < 12; i++) q = (q << 1) ^ ((q >>> 11) * 0x1F25);
      const bits = v << 12 | q;
      for (let i = 0; i < 18; i++) { const a = n - 11 + i % 3, b = Math.floor(i / 3), on = (bits >>> i) & 1; set(a, b, on); set(b, a, on); }
    }
    let i = 0;                                                                                       // the words, in a zigzag
    for (let right = n - 1; right >= 1; right -= 2) {
      if (right === 6) right = 5;
      for (let k = 0; k < n; k++) for (let j = 0; j < 2; j++) {
        const x = right - j, y = ((right + 1) & 2) === 0 ? n - 1 - k : k;
        if (fixed[y][x]) continue;
        const on = i < words.length * 8 ? (words[i >>> 3] >>> (7 - (i & 7))) & 1 : 0; i++;
        dark[y][x] = !!on !== (MASKS[mask](x, y) === 0);
      }
    }
    return dark;
  }

  // How hard a pattern is to read, by the standard's four rules;  the least is used.
  function penalty(d) {
    const n = d.length; let sum = 0, black = 0;
    const lines = d.map((row) => row.map((c) => (c ? 1 : 0)).join('')).concat(d.map((_, x) => d.map((row) => (row[x] ? 1 : 0)).join('')));
    for (const s of lines) {
      for (const run of s.match(/0{5,}|1{5,}/g) || []) sum += run.length - 2;
      for (let i = 0; i + 11 <= n; i++) { const w = s.substr(i, 11); if (w === '10111010000' || w === '00001011101') sum += 40; }
    }
    for (let y = 0; y < n; y++) for (let x = 0; x < n; x++) {
      black += d[y][x] ? 1 : 0;
      if (x + 1 < n && y + 1 < n && d[y][x] === d[y][x + 1] && d[y][x] === d[y + 1][x] && d[y][x] === d[y + 1][x + 1]) sum += 3;
    }
    return sum + 10 * Math.floor(Math.abs(black * 20 - n * n * 10) / (n * n));
  }

  function modules(text) {
    const bytes = Array.from(new TextEncoder().encode(text));
    let v = 1;
    while (v <= MOST && 4 + (v < 10 ? 8 : 16) + bytes.length * 8 > dataBytes(v) * 8) v++;
    if (v > MOST) throw new Error('Too long for a QR code here.');
    const words = codewords(bytes, v);
    let best = null, least = Infinity;
    for (let m = 0; m < 8; m++) { const d = draw(words, v, m), p = penalty(d); if (p < least) { least = p; best = d; } }
    return best;
  }

  // Black on white whatever the page's colors, with the four clear modules around it that readers want.
  function svg(text, size) {
    const d = modules(text), n = d.length + 8;
    let path = '';
    d.forEach((row, y) => row.forEach((on, x) => { if (on) path += `M${x + 4} ${y + 4}h1v1h-1z`; }));
    return `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 ${n} ${n}" width="${size}" height="${size}" role="img" aria-label="QR code for your authenticator app" shape-rendering="crispEdges"><rect width="${n}" height="${n}" fill="#fff"/><path d="${path}" fill="#000"/></svg>`;
  }

  const QR = {modules, svg};
  if (typeof module !== 'undefined' && module.exports) module.exports = QR; else root.QR = QR;
})(this);
