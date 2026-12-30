const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {join} = require('node:path');
const {test} = require('node:test');
const vm = require('node:vm');

function element() {
  return {
    value: '', checked: false, children: [],
    addEventListener(name, listener) { this[name] = listener; },
    setAttribute() {}, removeAttribute() {}, toggleAttribute() {}, showModal() {},
    replaceChildren() { this.children = []; },
    append(...items) { this.children.push(...items); }, dataset: {}
  };
}

async function workspace(ids = ['a', 'b'], getStorage = () => ({getItem() {}, setItem() {}})) {
  const elements = new Map();
  const get = id => {
    if (!elements.has(id)) elements.set(id, element());
    return elements.get(id);
  };
  const models = ['demo', 'deepseek', 'kimi', 'minimax'].map(id => ({id, name: id, provider: id, available: true}));
  const turns = Object.fromEntries(ids.map(id => [id, []]));
  let next = 0;
  const sent = [];
  const lostAck = new Set();
  const replies = [];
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
        const rejected = replies.shift();
        if (rejected) return {ok: false, status: rejected.status, json: async () => rejected};
        if (!turns[id].some(t => t.request_id === body.request_id)) {
          turns[id].push({id: turns[id].length + 1, request_id: body.request_id,
            model: body.model, prompt: body.prompt, state: 'done', reply: 'ok'});
        }
        if (lostAck.delete(id)) throw new Error('response lost');
      }
      result = {id, title: id, turns: turns[id], revision: turns[id].length};
    }
    return {ok: true, json: async () => result};
  };
  const settle = () => new Promise(resolve => setImmediate(resolve));
  vm.runInNewContext(readFileSync(join(__dirname, 'web', 'relay.js'), 'utf8'), {
    document: {getElementById: get, createElement: element}, fetch, crypto: require('node:crypto'),
    get localStorage() { return getStorage(); }, clearTimeout() {}, setTimeout() {}
  });
  await settle();
  return {get, sent, fail, lostAck, replies, select: id => get('sessions').children.find(b => b.dataset.id === id).click(),
    async choose(answer) { const dialog = get('confirm'); dialog.returnValue = answer; dialog.close(); await settle(); },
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

test('remembers a successful switch when storage is available', async () => {
  let saved = 'b';
  const w = await workspace(['a', 'b'], () => ({
    getItem() { return saved; },
    setItem(key, value) { saved = value; }
  }));
  assert.equal(w.get('session-title').textContent, 'b');
  await w.select('a');
  assert.equal(saved, 'a');
});

for (const [failure, expected] of [['access', 'a'], ['read', 'a'], ['write', 'b']]) {
  test(`a storage ${failure} error still allows switching and sending`, async () => {
    const w = await workspace(['a', 'b'], () => {
      if (failure === 'access') throw new Error('storage disabled');
      return {
        getItem() {
          if (failure === 'read') throw new Error('storage unavailable');
          return 'b';
        },
        setItem() {
          if (failure === 'write') throw new Error('quota exceeded');
        }
      };
    });
    assert.equal(w.get('session-title').textContent, expected);
    const target = expected === 'a' ? 'b' : 'a';
    await w.select(target);
    assert.equal(w.get('session-title').textContent, target);
    w.get('prompt').value = 'Continue here';
    w.get('model').value = 'demo';
    await w.send();
    assert.deepEqual(w.sent.map(s => [s.id, s.body.prompt]), [[target, 'Continue here']]);
    assert.equal(w.get('status').textContent, '');
  });
}

test('a lost history-choice acknowledgement can be retried after the server was busy', async () => {
  const w = await workspace();
  w.get('prompt').value = 'Use this message only';
  w.get('model').value = 'kimi';
  w.replies.push({status: 409, confirm_history_required: true, count: 1});
  await w.send();
  w.lostAck.add('a');
  await w.choose('prompt');
  const accepted = w.sent[1].body;
  assert.equal(accepted.context, 'prompt');
  assert.equal(accepted.confirm_history, false);
  await w.select('b');
  await w.select('a');
  w.replies.push({status: 503, error: 'busy'});
  await w.send();
  await w.send();
  assert.deepEqual(w.sent.slice(2).map(s => s.body), [accepted, accepted]);
  assert.equal(w.get('prompt').value, '');
});

test('a stale revision after history confirmation allows a fresh send', async () => {
  const w = await workspace();
  w.get('prompt').value = 'Retry after reviewing history';
  w.get('model').value = 'kimi';
  w.replies.push({status: 409, confirm_history_required: true, count: 1}, {status: 409, error: 'stale revision'});
  await w.send();
  await w.choose('confirm');
  assert.equal(w.get('prompt').value, 'Retry after reviewing history');
  await w.send();
  assert.notEqual(w.sent[2].body.request_id, w.sent[1].body.request_id);
  assert.equal(w.sent[2].body.confirm_history, undefined);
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
  assert.equal(w.get('session-title').textContent, 'a');
  assert.match(w.get('status').textContent, /暂时无法连接/);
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

test('a draft with a lost acknowledgement replays its original request after switching conversations', async () => {
  const w = await workspace();
  w.get('prompt').value = 'Check my order';
  w.get('model').value = 'kimi';
  w.lostAck.add('a');
  await w.send();
  await w.select('b');
  w.get('prompt').value = 'Different question';
  await w.send();
  await w.select('a');
  await w.send();
  assert.deepEqual(w.sent.map(s => s.id), ['a', 'b', 'a']);
  assert.deepEqual(w.sent[2].body, w.sent[0].body);
  assert.equal(w.get('prompt').value, '');
});
