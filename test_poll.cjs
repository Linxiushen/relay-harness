const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {join} = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const source = readFileSync(join(__dirname, 'web', 'relay.js'), 'utf8');

function setup(read) {
  const paths = [];
  const timers = [];
  const element = () => ({
    textContent: '',
    addEventListener() {}, toggleAttribute() {}, replaceChildren() {}, append() {}
  });
  const context = vm.createContext({
    document: {getElementById: element, createElement: element},
    clearTimeout() {},
    localStorage: {setItem() {}},
    setTimeout: (callback, delay) => timers.push({callback, delay}),
    fetch: async path => {
      // Keep the startup model lookup separate from the selected conversation.
      if (path === '/api/models') return new Promise(() => {});
      paths.push(path);
      return {ok: true, json: () => read(path)};
    },
    session: {id: 'a', turns: [{id: 7, attempt: 1, model: 'demo', state: 'pending'}]}
  });
  const run = code => vm.runInContext(code, context);
  run(source);
  run("current = session; registry = {demo: {provider: 'demo', name: 'fixture'}}");
  return {paths, timers, run, poll: () => run("pollSession('a')")};
}

test('a pending poll reads just status, then refreshes the conversation on completion', async () => {
  let state = 'pending';
  const fixture = setup(path => path.endsWith('/status')
    ? {id: 7, state, attempt: 1}
    : {id: 'a', turns: [{id: 7, state, attempt: 1, model: 'demo', reply: 'result'}]});
  await fixture.poll();
  assert.deepEqual(fixture.paths, ['/api/sessions/a/status']);
  assert.equal(fixture.timers.length, 1);
  state = 'done';
  await fixture.timers[0].callback();
  assert.deepEqual(fixture.paths, ['/api/sessions/a/status', '/api/sessions/a/status', '/api/sessions/a']);
  assert.equal(fixture.run('latest().reply'), 'result');
  assert.equal(fixture.timers.length, 1);
});

function deferred() {
  let resolve, reject;
  const promise = new Promise((ok, fail) => { resolve = ok; reject = fail; });
  return {promise, resolve, reject};
}

test('selecting a session invalidates the previous poll before the new session loads', async () => {
  for (const fail of [false, true]) {
    const oldStatus = deferred();
    const newSession = deferred();
    const fixture = setup(path => {
      if (path.endsWith('/status')) return oldStatus.promise;
      if (path === '/api/sessions/b') return newSession.promise;
      throw new Error('Unexpected transcript lookup');
    });
    const polling = fixture.poll();
    const selection = fixture.run("selectSession('b')");
    if (fail) oldStatus.reject(new Error('temporary failure'));
    else oldStatus.resolve({id: 7, state: 'done', attempt: 1});
    await polling;
    newSession.resolve({id: 'b', turns: []});
    await selection;
    assert.equal(fixture.run('current.id'), 'b');
    assert.equal(fixture.run('ui.status.textContent'), '');
    assert.deepEqual(fixture.paths, ['/api/sessions/a/status', '/api/sessions/b']);
    assert.equal(fixture.timers.length, 0);
  }
});

test('a late transcript response cannot replace a newly opened session', async () => {
  const started = deferred();
  const transcript = deferred();
  const fixture = setup(path => {
    if (path.endsWith('/status')) return {id: 7, state: 'done', attempt: 1};
    if (path === '/api/sessions/b') return {id: 'b', turns: []};
    started.resolve();
    return transcript.promise;
  });
  const polling = fixture.poll();
  await started.promise;
  await fixture.run("selectSession('b')");
  transcript.resolve({id: 'a', turns: []});
  await polling;
  assert.equal(fixture.run('current.id'), 'b');
  assert.equal(fixture.timers.length, 0);
});

test('a failed switch restarts polling for the session still on screen', async () => {
  const fixture = setup(path => {
    if (path === '/api/sessions/b') throw new Error('could not switch');
    return {id: 7, state: 'pending', attempt: 1};
  });
  await assert.rejects(fixture.run("selectSession('b')"), /could not switch/);
  await fixture.timers[0].callback();
  assert.equal(fixture.run('current.id'), 'a');
  assert.deepEqual(fixture.paths, ['/api/sessions/b', '/api/sessions/a/status']);
});

test('a skipped turn clears the polling error and stops retrying', async () => {
  let offline = true;
  const turn = {id: 7, state: 'skipped', attempt: 1, model: 'demo'};
  const fixture = setup(path => {
    if (offline) throw new Error('offline');
    return path.endsWith('/status') ? turn : {id: 'a', turns: [turn]};
  });
  await fixture.poll();
  assert.equal(fixture.timers[0].delay, 2000);
  offline = false;
  await fixture.timers[0].callback();
  assert.equal(fixture.run('latest().state'), 'skipped');
  assert.equal(fixture.run('ui.status.textContent'), '');
  assert.equal(fixture.timers.length, 1);
});
