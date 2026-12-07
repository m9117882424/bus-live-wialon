// Exercise the installed worker against local storage and a failing network.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const origin = 'https://bus.example.test';
const listeners = {};
const saved = new Map();
const page = '/bus/scanner/';
const cache = {
  async addAll(requests) {
    for (const request of requests) saved.set(request.path, request.path);
  },
  match(key) { return saved.get(key); },
  put(key, result) { saved.set(key, result); }
};
let offline = true;
const worker = fs.readFileSync(path.join(__dirname, '../static/scanner-sw.js'), 'utf8');
vm.runInNewContext(worker, {
  self: {location: {origin}, addEventListener: (name, fn) => listeners[name] = fn,
    clients: {claim() {}}, skipWaiting() {}},
  URL, Request: class { constructor(path) { this.path = path; } },
  caches: {open: async () => cache, keys: async () => []},
  fetch: async () => {
    if (offline) throw new Error('offline');
    return {ok: true, clone: () => 'updated shell'};
  }
});
function dispatch(url, method = 'GET') {
  let response;
  listeners.fetch({request: {url, method}, respondWith: p => response = p});
  return response;
}
(async () => {
  let installed;
  listeners.install({waitUntil: p => installed = p});
  await installed;
  assert.equal(await dispatch(origin + page), page);
  assert.equal(await dispatch(origin + page + 'jsQR.js'), page + 'jsQR.js');
  for (const api of ['session', 'archive', 'verify', 'boardings', 'login', 'logout']) {
    for (const method of ['GET', 'POST']) {
      assert.equal(dispatch(origin + '/bus/api/scanner/' + api, method), undefined);
    }
  }
  assert.equal(dispatch(origin + page, 'POST'), undefined);
  assert.equal(dispatch(origin + page + '?private=value'), undefined);
  assert.equal(dispatch('https://other.example.test' + page), undefined);
  assert.equal(dispatch(origin + '/bus/check/any-signature'), undefined);
  offline = false;
  assert.equal((await dispatch(origin + page)).ok, true);
  offline = true;
  assert.equal(await dispatch(origin + page), 'updated shell');
  console.log('PASS: scanner shell offline, network refresh, boarding/session requests excluded');
})().catch(error => { console.error(error); process.exitCode = 1; });
