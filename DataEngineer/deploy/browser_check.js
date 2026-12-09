// 真实浏览器验收：用无头 Chrome 加载页面，记录全部网络请求和控制台错误，可选提一个问题并截图。
// 用法：node deploy/browser_check.js <页面地址> <profile目录> <截图文件路径> [问题]
//   - 页面地址需要基本认证时写成 http://用户名:密码@主机:端口/
//   - profile 目录必须显式指定（本机要求放 D 盘），脚本不会删除它，用完由调用方处理
//   - 默认屏蔽除本机以外的所有域名：页面若还依赖 CDN，这里会直接暴露出来
// 退出码：0 = 全部通过；1 = 有失败项
const { spawn } = require('child_process');
const http = require('http');
const fs = require('fs');
const path = require('path');

const URL_IN = process.argv[2] || 'http://127.0.0.1:18082/';
const PROFILE = process.argv[3];
const SHOT = process.argv[4];
const QUESTION = process.argv[5] || '';
const CHROME = process.env.CHROME_PATH || 'C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe';
const PORT = 9334;

if (!PROFILE || !SHOT) {
  console.error('用法: node browser_check.js <地址> <profile目录> <截图路径> [问题]');
  process.exit(2);
}
fs.mkdirSync(PROFILE, { recursive: true });
fs.mkdirSync(path.dirname(SHOT), { recursive: true });

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const results = [];
function check(name, ok, extra) { results.push({ name, ok: !!ok, extra: extra === undefined ? '' : String(extra) }); }
function getJSON(p) {
  return new Promise((resolve, reject) => {
    http.get({ host: '127.0.0.1', port: PORT, path: p }, (res) => {
      let s = ''; res.on('data', (d) => (s += d));
      res.on('end', () => { try { resolve(JSON.parse(s)); } catch (e) { reject(e); } });
    }).on('error', reject);
  });
}

const origin = new URL(URL_IN).origin;

async function main() {
  const chrome = spawn(CHROME, [
    '--headless=new', '--disable-gpu', '--no-first-run', '--no-default-browser-check',
    '--disable-extensions', '--disable-component-update', '--disable-background-networking',
    // 除 127.0.0.1 / localhost 外的域名一律解析失败 = 模拟"没有外网"
    '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1, EXCLUDE localhost',
    '--remote-debugging-port=' + PORT, '--user-data-dir=' + PROFILE, '--window-size=1440,900', 'about:blank',
  ], { stdio: 'ignore' });
  try {
    let page = null;
    for (let i = 0; i < 80 && !page; i++) {
      await sleep(250);
      try { page = (await getJSON('/json/list')).find((t) => t.type === 'page'); } catch (e) { page = null; }
    }
    if (!page) throw new Error('Chrome 调试端口没有就绪');
    const ws = new WebSocket(page.webSocketDebuggerUrl);
    await new Promise((res, rej) => { ws.onopen = res; ws.onerror = () => rej(new Error('CDP 连接失败')); });
    let id = 0; const pending = new Map(); const requests = []; const errors = []; const responses = [];
    ws.onmessage = (ev) => {
      const msg = JSON.parse(ev.data);
      if (msg.id && pending.has(msg.id)) {
        const p = pending.get(msg.id); pending.delete(msg.id);
        if (msg.error) p.rej(new Error(JSON.stringify(msg.error))); else p.res(msg.result);
      } else if (msg.method === 'Network.requestWillBeSent') {
        requests.push(msg.params.request.url);
      } else if (msg.method === 'Network.responseReceived') {
        responses.push({ url: msg.params.response.url, status: msg.params.response.status });
      } else if (msg.method === 'Network.loadingFailed') {
        errors.push('request failed: ' + msg.params.errorText);
      } else if (msg.method === 'Runtime.exceptionThrown') {
        errors.push('exception: ' + JSON.stringify(msg.params.exceptionDetails).slice(0, 300));
      } else if (msg.method === 'Runtime.consoleAPICalled' && msg.params.type === 'error') {
        errors.push('console.error ' + JSON.stringify(msg.params.args).slice(0, 300));
      }
    };
    const send = (method, params) => new Promise((res, rej) => { const i = ++id; pending.set(i, { res, rej }); ws.send(JSON.stringify({ id: i, method, params })); });
    const evalJs = async (expr) => (await send('Runtime.evaluate', { expression: expr, returnByValue: true, awaitPromise: true })).result.value;

    await send('Network.enable'); await send('Page.enable'); await send('Runtime.enable');
    const nav = await send('Page.navigate', { url: URL_IN });
    if (nav.errorText) throw new Error('导航失败: ' + nav.errorText);

    // 1) 等聊天组件挂载（#chatbot-root 出现子节点）
    let mounted = false;
    for (let i = 0; i < 120 && !mounted; i++) {
      await sleep(500);
      try { mounted = await evalJs("(document.querySelector('#chatbot-root')||{children:[]}).children.length > 0"); } catch (e) { /* 页面还没好 */ }
    }
    check('聊天组件已挂载', mounted, `等待 ${mounted ? '成功' : '超时'}`);
    await sleep(1500); // 让懒加载的请求都发出去再统计

    const doc = responses.find((r) => { try { const u = new URL(r.url); return u.origin === origin && u.pathname === '/'; } catch (e) { return false; } });
    check('页面本身 200', !!doc && doc.status === 200, doc ? ('HTTP ' + doc.status) : '未捕获到文档响应');
    const hosts = [...new Set(requests.map((u) => { try { return new URL(u).host; } catch (e) { return u; } }))];
    // 本站自己的域名/端口不算外部依赖（公网地址直接验收时，页面主机就是站点本身）
    const ownHost = new URL(URL_IN).host;
    const external = hosts.filter((h) => h && !/^(127\.0\.0\.1|localhost)(:\d+)?$/.test(h) && h !== ownHost);
    check('没有任何外部域名的请求（0 个 CDN 依赖）', external.length === 0, external.join(', ') || '请求主机: ' + hosts.join(', '));
    const bad = responses.filter((r) => r.status >= 400);
    check('没有 4xx/5xx 的响应', bad.length === 0, bad.map((r) => r.status + ' ' + r.url.replace(origin, '')).join('; '));
    check('没有脚本异常 / console.error', errors.length === 0, errors.slice(0, 5).join(' | '));
    const assets = ['/chatbot-assets/react.production.min.js', '/chatbot-assets/react-dom.production.min.js', '/chatbot-assets/datus-chatbot.css', '/chatbot-assets/datus-chatbot.umd.js'];
    const missing = assets.filter((a) => !responses.some((r) => r.url.replace(origin, '') === a && r.status === 200));
    check('4 个前端文件均由本站提供且 200', missing.length === 0, missing.join(', ') || '4/4');
    const hasInput = await evalJs("!!document.querySelector('#chatbot-root textarea')");
    check('输入框存在', hasInput);

    // 2) 可选：提一个问题
    if (QUESTION) {
      await evalJs(`(function(){var t=document.querySelector('#chatbot-root textarea');var set=Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype,'value').set;set.call(t, ${JSON.stringify(QUESTION)});t.dispatchEvent(new Event('input',{bubbles:true}));return true})()`);
      await sleep(500);
      await send('Input.dispatchKeyEvent', { type: 'keyDown', key: 'Enter', code: 'Enter', windowsVirtualKeyCode: 13, nativeVirtualKeyCode: 13 });
      await send('Input.dispatchKeyEvent', { type: 'keyUp', key: 'Enter', code: 'Enter', windowsVirtualKeyCode: 13, nativeVirtualKeyCode: 13 });
      // 轮询：回复文本连续 6 秒不变视为结束，最长等 150 秒
      let last = ''; let stable = 0; let text = ''; let asked = false;
      for (let i = 0; i < 150; i++) {
        await sleep(1000);
        try { text = await evalJs("(document.querySelector('#chatbot-root')||document.body).innerText"); } catch (e) { continue; }
        if (!asked && text.includes(QUESTION.slice(0, 10))) asked = true;
        if (text && text === last) stable++; else stable = 0;
        last = text;
        if (asked && stable >= 6 && text.length > QUESTION.length + 40) break;
      }
      check('问题已发出并出现在对话里', asked);
      const apiCalls = responses.filter((r) => r.url.includes('/api/v1/chat/stream'));
      check('聊天接口返回 200', apiCalls.length > 0 && apiCalls.every((r) => r.status === 200), apiCalls.map((r) => r.status).join(','));
      // 页面会恢复服务端保存的历史会话，只看本次问题之后的文本，旧会话里的旧报错不算数
      const body = (text || '').slice(Math.max(0, (text || '').lastIndexOf(QUESTION.slice(0, 12))));
      check('回复里出现结果（含 SQL 关键字或表格）', /\bselect\b|\bsql\b|SELECT|\|.*\|.*\|/i.test(body), body.slice(-300).replace(/\s+/g, ' '));
      // 结果页签把回复里的 SQL 原样再执行一遍；这里出现 error_code 说明执行环节出了问题
      check('结果区没有 SQL 执行错误', !/error_code=5\d+/.test(body), (body.match(/error_code=5\d+[^。\n]{0,120}/) || ['无'])[0]);
    }

    const shot = await send('Page.captureScreenshot', { format: 'png' });
    fs.writeFileSync(SHOT, Buffer.from(shot.data, 'base64'));
    console.log('截图: ' + SHOT);
    if (QUESTION) {
      // 回复结束后页面停在底部，再补一张回到顶部（问题和回复开头）的截图
      await evalJs('window.scrollTo(0, 0)');
      await sleep(600);
      const ext = path.extname(SHOT);
      const topShot = SHOT.slice(0, SHOT.length - ext.length) + '_顶部' + ext;
      const top = await send('Page.captureScreenshot', { format: 'png' });
      fs.writeFileSync(topShot, Buffer.from(top.data, 'base64'));
      console.log('截图: ' + topShot);
    }
    const failed = results.filter((r) => !r.ok);
    for (const r of results) console.log((r.ok ? 'PASS' : 'FAIL') + '  ' + r.name + (r.extra ? '  [' + r.extra + ']' : ''));
    process.exitCode = failed.length ? 1 : 0;
    try { ws.close(); } catch (e) { /* ignore */ }
  } finally {
    chrome.kill();
    await sleep(1500); // 给子进程一点时间跟着退出
  }
}
main().catch((e) => { console.error('ERROR: ' + e.message); process.exitCode = 1; });
