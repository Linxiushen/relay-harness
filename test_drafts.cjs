const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {join} = require('node:path');
const {test} = require('node:test');
const vm = require('node:vm');

function element() {
  return {
    value: '', checked: false, children: [],
    addEventListener(name, listener) { this[name] = listener; },
    setAttribute() {}, removeAttribute() {}, toggleAttribute() {},
    replaceChildren() { this.children = []; },
    append(...items) { this.children.push(...items); }, dataset: {}
  };
}

async function workspace(ids = ['a', 'b']) {
  const elements = new Map();
  const get = id => {
    if (!elements.has(id)) elements.set(id, element());
    return elements.get(id);
  };
  const models = ['demo', 'deepseek', 'kimi', 'minimax'].map(id => ({id, name: id, provider: id, available: true}));
  const turns = Object.fromEntries(ids.map(id => [id, []]));
  let next = 0;
  const sent = [];
  const fail = new Set();
  const fetch = async (path, opts) => {
    let result;
    if (fail.has(path)) throw new Error('offline');
    if (path === '/api/models') result = {models};
    else if (path === '/api/sessions' && opts.method === 'POST') {
      const id = 'new' + ++next;
      turns[id] = [];
      result = {id};
    } else if (path === '/api/sessions') result = Object.keys(turns).map(id => ({id, title: id}));
    else {
      const [, , , id, command] = path.split('/');
      assert.ok(id in turns);
      if (command === 'turns') {
        const body = JSON.parse(opts.body);
        sent.push({id, body});
        turns[id].push({id: 1, model: body.model, prompt: body.prompt, state: 'done', reply: 'ok'});
      }
      result = {id, title: id, turns: turns[id], revision: turns[id].length};
    }
    return {ok: true, json: async () => result};
  };
  const settle = () => new Promise(resolve => setImmediate(resolve));
  vm.runInNewContext(readFileSync(join(__dirname, 'web', 'relay.js'), 'utf8'), {
    document: {getElementById: get, createElement: element}, fetch, crypto: require('node:crypto'),
    localStorage: {getItem() {}, setItem() {}}, clearTimeout() {}, setTimeout() {}
  });
  await settle();
  return {get, sent, fail, select: id => get('sessions').children.find(b => b.dataset.id === id).click(),
    async send() { get('composer').submit({preventDefault() {}}); await settle(); }};
}

test('opening another conversation restores its own text, model and context choice', async () => {
  const w = await workspace();
  w.get('prompt').value = 'First draft';
  w.get('model').value = 'kimi';
  w.get('only-prompt').checked = true;
  await w.select('b');
  assert.equal(w.get('prompt').value, '');
  assert.equal(w.get('only-prompt').checked, false);

  w.get('prompt').value = 'Second draft';
  w.get('model').value = 'minimax';
  await w.select('a');
  assert.equal(w.get('prompt').value, 'First draft');
  assert.equal(w.get('model').value, 'kimi');
  assert.equal(w.get('only-prompt').checked, true);
  await w.select('b');
  await w.send();
  assert.equal(w.sent.length, 1);
  assert.equal(w.sent[0].id, 'b');
  assert.equal(w.sent[0].body.prompt, 'Second draft');
  assert.equal(w.sent[0].body.model, 'minimax');
  assert.equal(w.sent[0].body.context, 'recent');
  await w.select('a');
  await w.select('b');
  assert.equal(w.get('prompt').value, '');
});

test('creating a conversation leaves the old draft available on return', async () => {
  const w = await workspace();
  w.get('prompt').value = 'Unfinished';
  w.get('model').value = 'deepseek';
  await w.get('new').click();
  assert.equal(w.get('prompt').value, '');
  assert.equal(w.get('model').value, 'deepseek');
  await w.select('a');
  assert.equal(w.get('prompt').value, 'Unfinished');
});

test('a failed switch or reopening the current conversation preserves the composer', async () => {
  const w = await workspace();
  w.get('prompt').value = 'Still editing';
  w.get('model').value = 'kimi';
  w.get('only-prompt').checked = true;
  w.fail.add('/api/sessions/b');
  await w.select('b');
  await w.select('a');
  assert.equal(w.get('prompt').value, 'Still editing');
  assert.equal(w.get('model').value, 'kimi');
  assert.equal(w.get('only-prompt').checked, true);
  assert.equal(w.sent.length, 0);
});

test('sending the first prompt keeps the model and context chosen before session creation', async () => {
  const w = await workspace([]);
  w.get('prompt').value = 'First message';
  w.get('model').value = 'minimax';
  w.get('only-prompt').checked = true;
  await w.send();
  assert.equal(w.sent.length, 1);
  assert.equal(w.sent[0].body.model, 'minimax');
  assert.equal(w.sent[0].body.context, 'prompt');
});
