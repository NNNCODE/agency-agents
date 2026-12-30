#!/usr/bin/env node
// One start page for several consoles: each button opens a console.mjs of its own.
//
//   node home.mjs [--no-browser]
//
// It needs pages.json next to it, with a connection file (see console.mjs) for each button, every one on its own port:
//   [{"name": "My app", "note": "Talk about the code", "connection": "my-app.json"}, ...]
import { spawn } from 'node:child_process';
import { randomBytes } from 'node:crypto';
import { readFileSync } from 'node:fs';
import { createInterface } from 'node:readline';
import { fileURLToPath } from 'node:url';
import http from 'node:http';
import path from 'node:path';

const here = path.dirname(fileURLToPath(import.meta.url)), read = name => JSON.parse(readFileSync(path.join(here, name), 'utf8'));
const pages = read('pages.json'), PORT = Number(process.env.HOME_PORT || 4095);
const HOST = `127.0.0.1:${PORT}`, ORIGIN = `http://${HOST}`, KEY = randomBytes(24).toString('base64url'), COOKIE = `home-${PORT}=${KEY}`;
const safe = text => String(text ?? '').replace(/[&<>"]/g, c => `&#${c.charCodeAt()};`);
const shell = body => `<!doctype html><html lang="zh"><meta charset="utf-8"><meta name="viewport" content="width=device-width"><title>OpenCode</title><style>
:root{color-scheme:light dark}body{font:17px/1.5 system-ui;max-width:34rem;margin:12vh auto;padding:0 1.5rem}h1{font-size:1.4rem;font-weight:600}
a{display:block;padding:1rem 1.2rem;margin:.8rem 0;border:1px solid #8885;border-radius:12px;color:inherit;text-decoration:none}a:hover,a:focus-visible{border-color:#888;background:#8881}
small{display:block;opacity:.7}</style>${body}`;

const running = new Map(); // button -> the link that its console printed
function open(page) {
  const { before } = read(page.connection);
  if (running.has(page)) // already there: only send the newest code again
    return Promise.all([running.get(page), before && new Promise(done => spawn(before[0], before.slice(1), { stdio: 'ignore', windowsHide: true, timeout: 60000 }).on('error', done).on('exit', done))]).then(([url]) => url);
  const child = spawn(process.execPath, [path.join(here, 'console.mjs'), path.join(here, page.connection), '--no-browser'], { stdio: ['ignore', 'pipe', 'inherit'] });
  process.on('exit', () => child.kill());
  const url = new Promise((found, failed) => {
    createInterface({ input: child.stdout }).on('line', line => line.startsWith('http') ? found(line.trim()) : / \d\d:\d\d /.test(line) && console.log(`  ${page.name}：${line.trim()}`));
    child.on('exit', () => { running.delete(page); failed(new Error('没打开。可能它已经在另一个小窗口里开着，关掉那个窗口再试。')); });
  });
  running.set(page, url);
  return url;
}

const server = http.createServer(async (req, res) => {
  const send = (status, text, headers = {}) => res.writeHead(status, { 'content-type': 'text/html; charset=utf-8', 'cache-control': 'no-store', ...headers }).end(text);
  const url = new URL(req.url, ORIGIN), { host, origin, cookie = '' } = req.headers;
  if (host !== HOST || (origin && origin !== ORIGIN)) return send(403, 'Forbidden');
  if (url.pathname === '/open' && url.searchParams.get('key') === KEY) return send(302, '', { 'set-cookie': `${COOKIE}; HttpOnly; SameSite=Strict; Path=/`, location: '/' });
  if (!cookie.split('; ').includes(COOKIE)) return send(403, shell('<p>这个网页已经断开，可以关掉了。请重新双击桌面图标。'));
  const page = pages[url.pathname.match(/^\/go\/(\d+)$/)?.[1]];
  if (page) return open(page).then(link => send(302, '', { location: link }), error => send(503, shell(`<p>${safe(error.message)}`)));
  send(200, shell(`<h1>OpenCode</h1>${pages.map((p, i) => `<a href="/go/${i}" target="_blank">${safe(p.name)}<small>${safe(p.note)}</small></a>`).join('')}`));
});
process.title = 'OpenCode (Claude API)';
console.log('\n  OpenCode（Claude API）\n  浏览器会自动打开。用的时候不要关这个窗口，关掉就断开。\n');
server.on('error', () => { console.log('  已经开着一个了，请用原来那个窗口。'); setTimeout(() => process.exit(1), 8000); });
server.listen(PORT, '127.0.0.1', () => {
  const start = `${ORIGIN}/open?key=${KEY}`;
  if (process.argv.includes('--no-browser')) return console.log(start);
  const [program, ...args] = { win32: ['rundll32', 'url.dll,FileProtocolHandler'], darwin: ['open'] }[process.platform] ?? ['xdg-open'];
  spawn(program, [...args, start], { stdio: 'ignore' }).on('error', () => console.log(`  请在浏览器里打开：${start}`));
});
for (const signal of ['SIGINT', 'SIGTERM', 'SIGHUP']) process.on(signal, () => process.exit());
