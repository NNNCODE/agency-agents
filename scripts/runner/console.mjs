#!/usr/bin/env node
// One browser page that follows the agents: the running task or, when there is none, the tasks done before.
//
//   node console.mjs [CONNECTION.json] [--no-browser]
//
// To follow another machine, name a connection file, or put connection.json next to this file:
//   {"ssh": ["-i", "KEY FILE", "user@machine"], "watch": "python3 agency-agents/scripts/runner/watch.py --follow"}
// Without it, this machine is followed. "before" is a command (a list) to run first, such as sending your newest code there.
// The page is served on 127.0.0.1 only, and only to the browser opened from here.
import { spawn, spawnSync } from 'node:child_process';
import { randomBytes } from 'node:crypto';
import { existsSync, readFileSync } from 'node:fs';
import { createInterface } from 'node:readline';
import { fileURLToPath } from 'node:url';
import http from 'node:http';
import net from 'node:net';
import path from 'node:path';

const here = path.dirname(fileURLToPath(import.meta.url));
const file = process.argv.slice(2).find(a => a.endsWith('.json')) ?? path.join(here, 'connection.json');
const { ssh, watch, before, port: PORT = 4096 } = existsSync(file) ? JSON.parse(readFileSync(file, 'utf8')) : {};
const SSH = ['-o', 'BatchMode=yes', '-o', 'ConnectTimeout=15', '-o', 'ServerAliveInterval=20', ...ssh ?? []];
const HOST = `127.0.0.1:${PORT}`, ORIGIN = `http://${HOST}`, KEY = randomBytes(24).toString('base64url');
const COOKIE = `console-${PORT}=${KEY}`; // browsers send a cookie to every port, so each console needs a name of its own
const say = text => console.log(`  ${new Date().toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit' })}  ${text}`);
const wait = ms => new Promise(done => setTimeout(done, ms));
let current = { version: Date.now() }, tunnel; // a tab left from an earlier start has another version, and moves on too
let lost = false; // the stage that was shown has ended, and the next one is not there yet

// In the page: move on when there is something else to see, and say in the tab's name what this one shows.
const FOLLOW = `const { searchParams } = new URL(document.currentScript.src);
setInterval(async () => {
  const now = await fetch('/console/current').then(r => r.ok ? r.json() : null).catch(() => null);
  if (now && String(now.version) !== searchParams.get('version')) return location.replace('/console/start');
  const title = (!now ? '已断开' : ({ true: '🔴 直播', chat: '💬 聊天' })[searchParams.get('live')] ?? '以前的任务') + ' · OpenCode';
  if (document.title !== title) document.title = title;
}, 1500);`;
const WAITING = `<!doctype html><meta charset="utf-8"><meta http-equiv="refresh" content="2;url=/console/start"><title>OpenCode</title>
<body style="font:18px system-ui;display:grid;place-items:center;height:90vh;color:#888">正在连接，请稍等……`;

function page(res, status, text, headers = {}) {
  res.writeHead(status, { 'content-type': 'text/html; charset=utf-8', 'cache-control': 'no-store', ...headers }).end(text);
}

async function answer(req, res) {
  const url = new URL(req.url, ORIGIN), { origin, cookie = '' } = req.headers;
  // Other pages in the browser must not be able to command the agent.
  if (req.headers.host !== HOST || (origin && origin !== ORIGIN)) return page(res, 403, 'Forbidden');
  if (url.pathname === '/console/open' && url.searchParams.get('key') === KEY)
    return page(res, 302, '', { 'set-cookie': `${COOKIE}; HttpOnly; SameSite=Strict; Path=/`, location: '/console/start' });
  if (!cookie.split('; ').includes(COOKIE))
    return page(res, 403, '<!doctype html><meta charset="utf-8"><p style="font:18px system-ui;padding:3em">这个网页已经断开，可以关掉了。请用最新打开的那个，或者重新启动一次。');
  if (url.pathname === '/console/start') {
    if (lost && await answers(current.port)) lost = false;
    return current.port && !lost ? page(res, 302, '', { location: current.session ? `/?session=${encodeURIComponent(current.session)}` : '/' }) : page(res, 200, WAITING);
  }
  if (url.pathname === '/console/current')
    return res.writeHead(200, { 'content-type': 'application/json', 'cache-control': 'no-store' }).end(JSON.stringify({ version: current.version }));
  if (url.pathname === '/console/follow.js') return res.writeHead(200, { 'content-type': 'text/javascript; charset=utf-8', 'cache-control': 'no-store' }).end(FOLLOW);
  if (!current.port) return page(res, 503, WAITING);

  const asked = current;
  const upstream = http.request({ host: '127.0.0.1', port: current.port, method: req.method, path: req.url, headers: forwarded(req) }, from => {
    const headers = { ...from.headers };
    if (!/^text\/html/.test(headers['content-type'] ?? '')) return res.writeHead(from.statusCode, headers) && from.pipe(res);
    const parts = [];
    from.on('data', part => parts.push(part)).on('end', () => {
      delete headers['content-length']; delete headers['transfer-encoding']; delete headers.etag;
      res.writeHead(from.statusCode, { ...headers, 'cache-control': 'no-store' }).end(Buffer.concat([...parts, Buffer.from(`<script src="/console/follow.js?version=${asked.version}&live=${asked.live}"></script>`)]));
    });
  });
  upstream.on('error', async () => {
    if (res.destroyed) return; // the browser went away, not the server
    res.headersSent ? res.destroy() : page(res, 503, WAITING);
    if (!lost && !await answers(asked.port) && current === asked) {
      lost = true;
      current = { ...current, version: current.version + 1 };
    }
  });
  res.on('close', () => upstream.destroy());
  req.pipe(upstream);
}

function forwarded(req) {
  const headers = { ...req.headers, host: `127.0.0.1:${current.port}`, authorization: 'Basic ' + Buffer.from(`opencode:${current.password}`).toString('base64') };
  if (headers.origin) headers.origin = `http://${headers.host}`;
  if (/text\/html/.test(headers.accept ?? '')) { delete headers['accept-encoding']; delete headers['if-none-match']; }
  delete headers.cookie;
  return headers;
}

const freePort = () => new Promise(done => { const s = net.createServer().listen(0, '127.0.0.1', () => { const { port } = s.address(); s.close(() => done(port)); }); });
const answers = port => new Promise(done => http.get({ host: '127.0.0.1', port, path: '/', timeout: 3000 }, r => { r.resume(); done(true); })
  .on('error', () => done(false)).on('timeout', function () { this.destroy(); }));

let remote; // the port on the other machine that the tunnel leads to
async function show({ live, port, password, session }) {
  let local = current.port;
  if (port !== remote) {
    tunnel?.kill();
    local = port;
    if (ssh) {
      local = await freePort();
      tunnel = spawn('ssh', ['-q', '-N', '-o', 'ExitOnForwardFailure=yes', '-L', `127.0.0.1:${local}:127.0.0.1:${port}`, ...SSH], { stdio: 'ignore', windowsHide: true });
    }
    for (let i = 0; i < 40 && !await answers(local); i++) await wait(250);
    remote = port;
  }
  if (live !== current.live) say(live === 'chat' ? '可以聊天了。' : live ? '正在直播：agent 在干活。' : '现在没有任务，显示的是以前做过的任务。');
  lost = false;
  current = { version: current.version + 1, live, session, password, port: local };
}

function browse(url) {
  const [program, ...args] = { win32: ['rundll32', 'url.dll,FileProtocolHandler'], darwin: ['open'] }[process.platform] ?? ['xdg-open'];
  spawn(program, [...args, url], { stdio: 'ignore' }).on('error', () => say(`请在浏览器里打开：${url}`));
}

process.title = 'OpenCode (Claude API)';
console.log('\n  OpenCode（Claude API）\n  浏览器会自动打开，网页会自己跟着任务走。看的时候不要关这个窗口。\n');
const server = http.createServer(answer);
server.on('error', async () => { say('已经开着一个了，请用原来那个窗口打开的网页。'); await wait(8000); process.exit(1); });
server.listen(PORT, '127.0.0.1', () => {
  if (before && spawnSync(before[0], before.slice(1), { stdio: 'ignore', windowsHide: true, timeout: 60000 }).status !== 0)
    say('没能把这台电脑上最新的代码送过去，agent 看到的是上一次的。');
  const start = `${ORIGIN}/console/open?key=${KEY}`;
  if (process.argv.includes('--no-browser')) console.log(start); else browse(start);
  const watcher = ssh ? spawn('ssh', [...SSH, watch], { stdio: ['pipe', 'pipe', 'inherit'] })
    : watch ? spawn(watch, { shell: true, stdio: ['pipe', 'pipe', 'inherit'] })
    : spawn('python3', [path.join(here, 'watch.py'), '--follow'], { stdio: ['pipe', 'pipe', 'inherit'] });
  let queue = Promise.resolve();
  createInterface({ input: watcher.stdout }).on('line', line => { queue = queue.then(() => show(JSON.parse(line))).catch(error => say(`出错了：${error.message}`)); });
  watcher.on('error', error => say(`没能启动：${error.message}`));
  watcher.on('exit', async () => { tunnel?.kill(); say('和服务器断开了。请关掉这个窗口，再重新打开一次。'); await wait(process.argv.includes('--no-browser') ? 0 : 60000); process.exit(1); });
  process.on('exit', () => { tunnel?.kill(); watcher.kill(); });
  for (const signal of ['SIGINT', 'SIGTERM', 'SIGHUP']) process.on(signal, () => process.exit());
});
