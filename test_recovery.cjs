const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {join} = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const controller = readFileSync(join(__dirname, 'web/relay.js'), 'utf8');
const failed = {id: 7, model: 'demo', state: 'failed', attempt: 1, prompt: 'question'};

function workbench(post, storedTurn) {
  const requests = [];
  const timers = [];
  const elements = new Map();
  const element = () => ({
    addEventListener() {}, setAttribute() {}, toggleAttribute() {}, replaceChildren() {}, append() {}
  });
  const get = id => {
    if (!elements.has(id)) elements.set(id, element());
    return elements.get(id);
  };
  const ctx = vm.createContext({
    document: {getElementById: get, createElement: element},
    localStorage: {setItem() {}}, clearTimeout() {}, setTimeout: fn => timers.push(fn),
    fetch: async (path, options) => {
      // Boot's model lookup stays pending; this fixture starts at a displayed failed turn.
      if (path === '/api/models') return new Promise(() => {});
      requests.push([options.method || 'GET', path]);
      if (options.method === 'POST') return post();
      return {ok: true, json: () => ({id: 'a', title: 'A', turns: [storedTurn]})};
    },
    session: {id: 'a', title: 'A', turns: [{...failed}]}
  });
  const run = code => vm.runInContext(code, ctx);
  run(controller);
  run("current = session; registry = {demo: {provider: 'demo', name: 'demo'}}; busy = false; render()");
  return {run, requests, timers, get};
}

const rejectWith = status => () => ({ok: false, status, json: () => ({error: 'server error'})});
const lostResponse = () => { throw new Error('response lost'); };

test('a stale action or missing acknowledgement reloads the outcome without resending', async () => {
  for (const [command, post, state, attempt] of [
    ['retry', rejectWith(409), 'skipped', 1],
    ['skip', rejectWith(409), 'done', 2],
    ['retry', lostResponse, 'pending', 2],
    ['retry', lostResponse, 'failed', 2],
  ]) {
    const w = workbench(post, {...failed, state, attempt});
    await w.run(`recover(latest(), '${command}')`);
    assert.deepEqual(w.requests, [['POST', '/api/sessions/a/turns/7/' + command], ['GET', '/api/sessions/a']]);
    assert.equal(w.run('latest().state'), state);
    assert.equal(w.run('latest().attempt'), attempt);
    assert.equal(w.get('send').disabled, ['failed', 'pending'].includes(state));
    assert.equal(w.timers.length, state === 'pending' ? 1 : 0);
  }
});

test('a rejection or a lost response with no state change leaves the error visible', async () => {
  for (const [post, message, reads] of [
    [rejectWith(503), /server error/, 0],
    [rejectWith(409), /server error/, 1],
    [lostResponse, /response lost/, 1],
  ]) {
    const w = workbench(post, {...failed});
    await assert.rejects(w.run("recover(latest(), 'retry')"), message);
    assert.equal(w.requests.length, 1 + reads);
    assert.equal(w.get('send').disabled, true);
  }
});

test('an unreadable error response keeps its HTTP status when another client recovered the turn', async () => {
  const post = () => ({ok: false, status: 503, json() { throw new SyntaxError('truncated JSON'); }});
  const w = workbench(post, {...failed, state: 'done', attempt: 2});
  await assert.rejects(w.run("recover(latest(), 'retry')"), /HTTP 503/);
  assert.deepEqual(w.requests, [['POST', '/api/sessions/a/turns/7/retry']]);
});

test('an unreadable successful acknowledgement checks the persisted turn', async () => {
  const post = () => ({ok: true, status: 202, json() { throw new SyntaxError('truncated JSON'); }});
  const w = workbench(post, {...failed, state: 'done', attempt: 2});
  await w.run("recover(latest(), 'retry')");
  assert.equal(w.run('latest().state'), 'done');
  assert.equal(w.requests.length, 2);
});
