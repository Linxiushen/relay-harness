const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {join} = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const source = readFileSync(join(__dirname, 'web', 'relay.js'), 'utf8');

function element() {
  return {
    children: [], textContent: '', listeners: new Map(),
    append(...nodes) { this.children.push(...nodes); },
    replaceChildren() { this.children = []; },
    addEventListener(type, listener) { this.listeners.set(type, listener); },
    toggleAttribute() {}
  };
}

function setup() {
  const nodes = new Map();
  const dom = {
    createElement: element,
    getElementById(id) {
      if (!nodes.has(id)) nodes.set(id, element());
      return nodes.get(id);
    }
  };
  const calls = [];
  const replies = [];
  const context = vm.createContext({
    document: dom, localStorage: {setItem() {}}, clearTimeout() {}, setTimeout() {},
    fetch: async (path, options) => {
      // These tests drive the controller after the initial selection.
      if (path === '/api/models') return new Promise(() => {});
      calls.push([path, options.body && JSON.parse(options.body)]);
      return replies.shift()();
    }
  });
  const run = code => vm.runInContext(code, context);
  run(source);
  const turn = {id: 17, attempt: 2, state: 'pending', model: 'kimi', prompt: 'Question'};
  function snapshot(fields) {
    return {id: 'session', title: 'Test', revision: 17, turns: [{...turn, ...fields}]};
  }
  context.selected = snapshot({});
  run("registry = {kimi: {provider: 'Kimi', name: 'Kimi', available: true}}; current = selected; busy = false; render()");
  const response = (data, ok = true) => ({ok, json: async () => data});
  const rendered = () => nodes.get('turns').children[0].children;
  const stop = () => rendered().find(node => node.textContent === '停止等待');
  return {run, calls, replies, snapshot, response, stop, rendered, nodes};
}

test('stop sends the displayed attempt and reopens the composer', async () => {
  const f = setup();
  assert.equal(f.nodes.get('send').disabled, true);
  assert.ok(f.rendered().some(node => node.textContent.includes('计费')));
  f.replies.push(() => f.response({id: 17}), () => f.response(f.snapshot({state: 'stopped'})));
  await f.stop().listeners.get('click')();
  assert.deepEqual(f.calls, [['/api/sessions/session/turns/17/stop', {attempt: 2}], ['/api/sessions/session', undefined]]);
  assert.equal(f.stop(), undefined);
  assert.ok(f.rendered().some(node => node.textContent.includes('已停止等待')));
  assert.equal(f.nodes.get('send').disabled, false);
});

test('a poll started before stopping cannot restore pending controls', async () => {
  const f = setup();
  let finish;
  f.replies.push(() => new Promise(resolve => { finish = resolve; }));
  const poll = f.run("pollSession('session')");
  f.replies.push(() => f.response({id: 17}), () => f.response(f.snapshot({state: 'stopped'})));
  await f.stop().listeners.get('click')();
  finish(f.response(f.snapshot({})));
  await poll;
  assert.equal(f.run('latest().state'), 'stopped');
  assert.equal(f.nodes.get('prompt').disabled, false);
});

test('a completed reply wins a race with stopping', async () => {
  const f = setup();
  f.replies.push(
    () => f.response({error: 'state changed'}, false),
    () => f.response(f.snapshot({state: 'done', reply: 'Finished reply'}))
  );
  await f.stop().listeners.get('click')();
  assert.ok(f.rendered().some(node => node.textContent === 'Finished reply'));
  assert.equal(f.nodes.get('send').disabled, false);
  assert.equal(f.stop(), undefined);
});
