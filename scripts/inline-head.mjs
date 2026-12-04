// Part of scripts/build-web.sh: puts the stylesheet and perf-mode.js straight into the published
// pages, so the first paint of a first visit does not wait for two more downloads after the page.
// (Return visits lose nothing: the page is re-checked and comes back "not modified".)
// script-src stays 'self' plus the hash of exactly this one inline script, so the
// Content-Security-Policy in publish/_headers still refuses any other inline script.
import { createHash } from 'node:crypto';
import { readFileSync, writeFileSync } from 'node:fs';

const PAGES = ['publish/index.html', 'publish/privacy/index.html'];
const STYLE = /<link rel="stylesheet" href="\/(static\/style\.[0-9a-f]+\.css)">/;
const PERF = /<script src="\/(static\/perf-mode\.[0-9a-f]+\.js)"><\/script>/;
const fail = message => { console.error('inline-head: ' + message); process.exit(1); };

const hashes = new Set();
for (const page of PAGES) {
    let html = readFileSync(page, 'utf8');
    if (!STYLE.test(html) || !PERF.test(html)) fail(`${page} has no fingerprinted stylesheet or perf-mode.js`);
    html = html.replace(STYLE, (_, file) => {
        const css = readFileSync('publish/' + file, 'utf8').trim();
        if (/<\/style/i.test(css)) fail(`${file} contains "</style"`);
        return `<style>${css}</style>`;
    }).replace(PERF, (_, file) => {
        const js = readFileSync('publish/' + file, 'utf8').trim();
        if (/<\/script/i.test(js)) fail(`${file} contains "</script"`);
        hashes.add(`'sha256-${createHash('sha256').update(js).digest('base64')}'`);
        return `<script>${js}</script>`;
    });
    writeFileSync(page, html);
}

const headers = readFileSync('publish/_headers', 'utf8');
if (headers.split("script-src 'self';").length !== 2) fail(`_headers needs exactly one "script-src 'self';"`);
writeFileSync('publish/_headers', headers.replace("script-src 'self';", `script-src 'self' ${[...hashes].join(' ')};`));
console.log(`Inlined the stylesheet and perf-mode.js into ${PAGES.length} pages (CSP: ${[...hashes].join(' ')})`);
