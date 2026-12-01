const {test}=require('node:test'),assert=require('node:assert/strict'),vm=require('node:vm'),fs=require('node:fs');
/** Run the real shared script with a replaceable /health endpoint and inspect rendered fields. */
function harness(mode, protocol = 'https:', host = 'estimator.example', executionMode = 'local') {
 const elements = new Map(), requests = [], timers = new Map();
 const local = [{ hidden: false }, { hidden: false }], server = [{ hidden: true }, { hidden: true }];
 /** Return a stable stub for each DOM id so tests can inspect lifecycle changes. */
 function el(id) {
  if (!elements.has(id)) elements.set(id, { value: id === 'engine' ? 'http://127.0.0.1:8765' : '',
    style: {}, disabled: false, textContent: '', innerHTML: '', hidden: false, dataset: {},
    addEventListener() {}, classList: { contains() { return false; } }, querySelectorAll() { return []; } });
  return elements.get(id);
 }
 const c = vm.createContext({
  window: { POS: { showSearch: true }, KAC_RUNTIME: mode ? {
   mode, executionMode, apiBase: mode === 'server' ? '' : 'http://127.0.0.1:8765',
  } : undefined },
  document: {
   getElementById: el,
   /** Expose each deployment-only mode's independent visibility elements. */
   querySelectorAll(selector) {
    return selector === '[data-local-only]' ? local : selector === '[data-server-only]' ? server : [];
   },
   addEventListener() {},
  },
  location: { origin: `${protocol}//${host}`, protocol, host },
  AbortController, URL, Date, console, alert() {},
  /** Register real callbacks while tests control elapsed time. */
  setTimeout(callback, delay) {
   const timer = Symbol();
   timers.set(timer, { callback, delay });
   return timer;
  },
  /** Mirror timer cleanup after success, failure and supersession. */
  clearTimeout(timer) { timers.delete(timer); },
  /** Record actual requests; a test can return, reject or defer the response. */
  async fetch(url, opts) {
   requests.push({ url, opts });
   if (typeof c.reply === 'function') return c.reply(opts);
   return c.reply || healthReply({ llm_provider: 'cloudru', llm_key: mode === 'server' });
  },
 });
 // One window hosts the platform globals in a real browser.
 Object.assign(c, c.window);
 c.window = c;
 /** Evaluate delivered code and the test trigger in the same VM context. */
 const run = script => vm.runInContext(script, c);
 run(fs.readFileSync(__dirname + '/runtime-config.js', 'utf8'));
 run(fs.readFileSync(__dirname + '/common.js', 'utf8'));
 return { c, run, el, local, server, requests, timers };
}

/** A structurally valid health report; individual tests can vary HTTP and body state. */
function healthReply(fields = {}, status = 200) {
 return { ok: status >= 200 && status < 300, status,
  async json() { return { ok: true, min_sources: 12, vat_rate: 22, ...fields }; } };
}

test('server uses same origin regardless editable local value; hides installation/provider hints and preserves service status',async()=>{
 const h=harness('server');await h.run('checkEngine()');assert.equal(h.run('engineUrl()'),'https://estimator.example');h.el('engine').value='https://foreign.example';assert.equal(h.run('engineUrl()'),'https://estimator.example');assert(h.el('engine').disabled);assert(h.local.every(e=>e.hidden));assert(h.server.every(e=>!e.hidden));assert.equal(h.el('serverStatus').textContent,'Сервис на связи');assert.equal(h.el('reqHint').textContent,'');assert(!h.el('serverStatus').innerHTML.includes('ключ'));assert(h.requests.every(r=>r.url==='https://estimator.example/health'));
});
test('static Pages/local fallback retains local engine setup and local HTTP same-origin convenience',async()=>{
 const h=harness(undefined);await h.run('checkEngine()');assert.equal(h.run('engineUrl()'),'http://127.0.0.1:8765');assert(!h.el('engine').disabled);assert(h.local.every(e=>!e.hidden));assert(h.server.every(e=>e.hidden));assert.match(h.el('reqHint').textContent,/нужен ключ CLOUDRU_API_KEY/);assert(!h.el('reqHint').hidden);h.el('engine').value='http://127.0.0.1:9000/';assert.equal(h.run('engineUrl()'),'http://127.0.0.1:9000');const localhost=harness('local','http:','localhost:8765');assert.equal(localhost.run('engineUrl()'),'http://localhost:8765');
});
test('remote CONTROL HTTP 200 confirms service reachability without a provider key', async () => {
 const h = harness('server', 'https:', 'estimator.example', 'remote');
 h.c.reply = healthReply({ llm_key: false, anthropic_key: false });
 await h.run('checkEngine()');
 assert.equal(h.el('serverStatus').textContent, 'Сервис на связи');
 assert.equal(h.el('serverStatus').style.color, 'var(--ok)');
 assert(h.el('reqHint').hidden);
 assert.equal(h.run('window._engineHealth.llm_key'), false);
 assert(h.requests.at(-1).opts.signal instanceof AbortSignal);
});

test('remote CONTROL fails visibly on refused access, HTTP errors or an invalid response', async () => {
 const h = harness('server', 'https:', 'estimator.example', 'remote');
 for (const [reply, expected] of [
  [healthReply({}, 401), /Доступ к сервису не подтверждён/],
  [healthReply({}, 403), /Доступ к сервису не подтверждён/],
  [healthReply({}, 503), /временно недоступен/],
  [healthReply({ ok: false }), /временно недоступен/],
  [{ ok: true, async json() { return []; } }, /временно недоступен/],
  [{ ok: true, async json() { throw new Error('not JSON'); } }, /временно недоступен/],
  [async function failedFetch() { throw new Error('transport failed'); }, /временно недоступен/],
 ]) {
  h.c.reply = reply;
  await h.run('checkEngine()');
  assert.match(h.el('serverStatus').textContent, expected);
  assert.equal(h.el('serverStatus').style.color, 'var(--service-status-error)');
  assert(!h.el('serverStatus').textContent.includes('start.command'));
  assert.equal(h.run('window._engineHealth'), null);
  assert(h.el('reqHint').hidden);
 }
});

test('a failed local check clears an obsolete key hint', async () => {
 const h = harness(undefined);
 await h.run('checkEngine()');
 assert(!h.el('reqHint').hidden);
 h.c.reply = healthReply({}, 503);
 await h.run('checkEngine()');
 assert(h.el('reqHint').hidden);
 assert.equal(h.el('reqHint').textContent, '');
 assert.match(h.el('engineStatus').textContent, /движок недоступен/);
 assert.equal(h.el('engineStatus').style.color, 'var(--err)');
 assert.equal(h.run('window._engineHealth'), null);
});

test('a stalled health request is aborted and releases its timer', async () => {
 const h = harness('server', 'https:', 'estimator.example', 'remote');
 await h.run('checkEngine()');
 /** Block the transport until the browser's abort signal reaches the request. */
 h.c.reply = ({ signal }) => new Promise((_resolve, reject) => {
  /** Native fetch rejects on cancellation. */
  const cancelled = () => reject(new Error('aborted'));
  signal.addEventListener('abort', cancelled, { once: true });
 });
 const pending = h.run('checkEngine()');
 const [timer] = h.timers.values();
 assert.equal(timer.delay, 8000);
 timer.callback();
 await pending;
 assert.equal(h.timers.size, 0);
 assert.match(h.el('serverStatus').textContent, /временно недоступен/);
});

test('a late response cannot overwrite the latest connection check', async () => {
 const h = harness(undefined);
 let resolveOlder;
 h.c.reply = new Promise(resolve => { resolveOlder = resolve; });
 const pending = h.run('checkEngine()');
 h.c.reply = healthReply({ llm_key: true });
 await h.run('checkEngine()');
 resolveOlder(healthReply({ llm_key: false }));
 await pending;
 assert.equal(h.run('window._engineHealth.llm_key'), true);
 assert.equal(h.el('reqHint').textContent, '');
 assert(h.el('reqHint').hidden);
});

// Both entry points keep deployment-mode controls and hide request hints until needed.
test('both pages load runtime before common and contain distinct local/server sections', () => {
  for (const file of ['index.html', 'base.html']) {
    const html = fs.readFileSync(__dirname + '/' + file, 'utf8');
    assert(html.indexOf('src="runtime-config.js"') < html.indexOf('src="common.js"'));
    assert.match(html, /<div[^>]*\bdata-local-only\b[^>]*>\s*<label(?:\s+for="engine")?>Адрес локального движка/);
    assert.match(html, /id="serverStatus" role="status" data-server-only hidden/);
    assert.match(html, /<[^>]*\bid="reqHint"[^>]*\bhidden\b[^>]*>/);
  }
});
test('375 bound approval survives server normalization without client boolean grant or new site fetch',()=>{
 const h=harness('server');h.c.seed={number:23,name:'Tray',unit:'м',qty:14,offers:[{price_with_vat:30,price_unit:'уп',estimator_approval_ref:{approval_id:'a',revision:2},estimator_approval:{status:'approved',original_observed_at:123}}]};h.run('positions=[normalizePos(seed)]');assert.equal(h.run('positions[0].offers[0].estimator_approval_ref.revision'),2);assert.match(h.run('estimatorBadgeHtml(positions[0].offers[0],0,0)'),/Подтверждено сметчиком/);assert(h.requests.every(r=>r.url.endsWith('/health')));
});

test('server preserves meaningful processing-unavailable status without revealing key/provider setup',async()=>{
 const h=harness('server');h.c.reply=healthReply({llm_key:false});await h.run('checkEngine()');assert.match(h.el('serverStatus').textContent,/распознавание и поиск временно недоступны/i);assert(!h.el('serverStatus').textContent.includes('ключ'));assert.equal(h.el('reqHint').textContent,'');
});


/** Require durable observations and retain the configured supplier boundary in legacy restore. */
test('quote requests render only for a current article observation on the configured supplier', function checkQuoteRequests() {
 const h = harness('server');
 h.c.check = {status: 'review', code: 'price_on_request', host: 'supplier.test',
  diagnostics: [{code: 'price_on_request', url: 'https://region.supplier.test/card?variant=one'}]};
 assert.equal(h.run('quoteRequestCards({_sourceChecks: [check]})'), '');
 Object.assign(h.c.check, {product_presence: 'observed', observation_id: 'a'.repeat(32), observed_at: 1700000000});
 assert.equal(h.run('quoteRequestCards({_sourceChecks: [check]})'), '');
 Object.assign(h.c.check.diagnostics[0], {observation_id: 'b'.repeat(32), observed_at: 1700000000});
 assert.equal(h.run('quoteRequestCards({_sourceChecks: [check]})'), '');
 h.c.check.diagnostics[0].observation_id = h.c.check.observation_id;
 const observed = h.run('quoteRequestCards({_sourceChecks: [check]})');
 assert.match(observed, /Цена по запросу/);
 assert.match(observed, /https:\/\/region\.supplier\.test\/card\?variant=one/);
 h.c.check.diagnostics[0].url = 'https://not-supplier.test/card';
 assert.equal(h.run('quoteRequestCards({_sourceChecks: [check]})'), '');
});
