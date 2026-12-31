'use strict';

const el = id => document.getElementById(id);
const ui = {
  list: el('sessions'), title: el('session-title'), model: el('model'),
  empty: el('empty'), turns: el('turns'), prompt: el('prompt'), send: el('send'),
  status: el('status'), onlyPrompt: el('only-prompt'), confirm: el('confirm')
};
let current = null;
let registry = {};
let busy = false;
let poll = null;
let pollEpoch = 0;
let pendingSend = null;
const drafts = new Map();

async function api(path, body) {
  const response = await fetch(path, body === undefined ? {} : {
    method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)
  });
  if (response.ok) return response.json();
  let details;
  try {
    details = await response.json();
  } catch {
    // A failed response can lose its body after the status has arrived.
  }
  const message = details?.error || `本地工作台返回 HTTP ${response.status}。`;
  throw Object.assign(new Error(message), {status: response.status, details: details || {}});
}

function status(message = '', error = false) {
  ui.status.textContent = message;
  ui.status.toggleAttribute('data-error', error);
}

function latest() {
  return current?.turns.at(-1);
}

function controls() {
  const blocked = ['pending', 'failed'].includes(latest()?.state);
  const ready = Object.keys(registry).length > 0;
  ui.model.disabled = busy || !ready;
  ui.prompt.disabled = !ready || busy || blocked;
  ui.onlyPrompt.disabled = ui.prompt.disabled;
  ui.send.disabled = ui.prompt.disabled;
  el('new').disabled = busy || !ready;
  el('simulate').disabled = busy || !ready;
  el('example').disabled = ui.prompt.disabled;
}

async function action(callback) {
  if (busy) return;
  busy = true;
  controls();
  status();
  try {
    await callback();
  } catch (error) {
    status(error.details ? error.message : '暂时无法连接本地工作台。请刷新后查看请求状态。', true);
  } finally {
    busy = false;
    controls();
  }
}

async function listSessions() {
  const sessions = await api('/api/sessions');
  ui.list.replaceChildren();
  for (const session of sessions) {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'session-link';
    button.textContent = session.title;
    if (session.id === current?.id) button.setAttribute('aria-current', 'true');
    button.addEventListener('click', () => action(async () => {
      await switchSession(session.id);
      highlight(session.id);
    }));
    button.dataset.id = session.id;
    ui.list.append(button);
  }
  return sessions;
}

function highlight(id) {
  for (const button of ui.list.children) {
    if (button.dataset.id === id) button.setAttribute('aria-current', 'true');
    else button.removeAttribute('aria-current');
  }
}

async function stopWaiting(sessionId, turn) {
  let stopError;
  try {
    await api(`/api/sessions/${sessionId}/turns/${turn.id}/stop`, {attempt: turn.attempt});
  } catch (error) {
    stopError = error;
  }
  await selectSession(sessionId);
  if (stopError) {
    const latestTurn = current.turns.find(item => item.id === turn.id);
    if (!latestTurn || (latestTurn.state === 'pending' && latestTurn.attempt === turn.attempt)) throw stopError;
  }
}

function paragraph(className, text) {
  const p = document.createElement('p');
  p.className = className;
  p.textContent = text;
  return p;
}

function render() {
  ui.title.textContent = current.title;
  ui.empty.hidden = current.turns.length > 0;
  ui.turns.replaceChildren();
  for (const turn of current.turns) {
    const article = document.createElement('article');
    article.append(paragraph('speaker', '你'), paragraph('words', turn.prompt));
    const model = registry[turn.model];
    const who = paragraph('speaker', model.provider);
    const label = document.createElement('span');
    label.textContent = model.name;
    who.append(label);
    article.append(who);
    if (turn.state === 'done') article.append(paragraph('words', turn.reply));
    if (turn.state !== 'done' && turn.reply) {
      article.append(paragraph('speaker', '已保存的部分回复'), paragraph('words', turn.reply));
    }
    if (turn.state === 'pending') article.append(paragraph('words', '正在等待回复…'));
    if (turn.state === 'skipped') article.append(paragraph('words', '已跳过。这条消息会留在本地记录中。'));
    if (turn.state === 'failed') {
      const recovery = document.createElement('div');
      recovery.className = 'recovery';
      recovery.append(paragraph('', turn.error));
      for (const [command, title] of [['retry', '重试'], ['skip', '跳过']]) {
        const button = document.createElement('button');
        button.type = 'button';
        button.textContent = title;
        button.addEventListener('click', () => action(() => recover(turn, command)));
        recovery.append(button);
      }
      article.append(recovery);
    }
    if (turn.state === 'pending') {
      const sessionId = current.id;
      const stop = document.createElement('button');
      stop.type = 'button';
      stop.textContent = '停止等待';
      stop.addEventListener('click', () => action(() => stopWaiting(sessionId, turn)));
      if (turn.model !== 'demo') article.append(paragraph('words', '停止等待后，模型服务可能继续处理并计费。'));
      article.append(stop);
    }
    if (turn.state === 'stopped') article.append(paragraph('words', '已停止等待。本轮不会加入后续对话。'));
    ui.turns.append(article);
  }
  controls();
}

async function selectSession(id) {
  ++pollEpoch;
  clearTimeout(poll);
  try {
    current = await api(`/api/sessions/${id}`);
  } catch (error) {
    if (latest()?.state === 'pending') schedulePoll();
    throw error;
  }
  try {
    localStorage.setItem('relay-session', id);
  } catch {
    // The session is already loaded even if its preference cannot be saved.
  }
  render();
  if (latest()?.state === 'pending') schedulePoll();
}

function schedulePoll(delay = 800) {
  const id = current.id;
  const epoch = pollEpoch;
  poll = setTimeout(() => pollSession(id, epoch), delay);
}

async function pollSession(id, epoch = pollEpoch) {
  const turn = latest();
  if (epoch !== pollEpoch || current?.id !== id || turn?.state !== 'pending') return;
  const path = `/api/sessions/${id}`;
  try {
    const last = await api(`${path}/status`);
    if (epoch !== pollEpoch) return;
    if (last?.id === turn.id && last.attempt === turn.attempt && last.state === 'pending') {
      schedulePoll();
      return;
    }
    const next = await api(path);
    if (epoch !== pollEpoch) return;
    current = next;
    render();
    status();
    if (latest()?.state === 'pending') schedulePoll();
    else if (latest()?.state === 'done') status('已收到回复。');
    else if (latest()?.state === 'failed') status('请处理未完成的请求。');
  } catch {
    if (epoch !== pollEpoch) return;
    status('暂时无法读取请求状态，稍后自动刷新。', true);
    schedulePoll(2000);
  }
}

async function switchSession(id, defaultModel = 'demo') {
  const previous = current;
  await selectSession(id);
  if (previous?.id === id) return;

  if (previous && ui.prompt.value) {
    drafts.set(previous.id, {text: ui.prompt.value, model: ui.model.value, onlyPrompt: ui.onlyPrompt.checked, pendingSend});
  }
  const draft = drafts.get(id);
  drafts.delete(id);
  pendingSend = draft?.pendingSend ?? null;
  ui.prompt.value = draft?.text ?? '';
  ui.onlyPrompt.checked = draft?.onlyPrompt ?? false;
  const lastModel = latest()?.model;
  ui.model.value = draft?.model ?? (registry[lastModel]?.available ? lastModel : defaultModel);
}

async function createSession({keepComposer = false} = {}) {
  const session = await api('/api/sessions', {});
  if (keepComposer) await selectSession(session.id);
  else await switchSession(session.id, ui.model.value);
  await listSessions();
}

function confirmAction(title, explanation, button, shareChoices = false) {
  el('confirm-title').textContent = title;
  el('confirm-copy').textContent = explanation;
  el('confirm-send').textContent = button;
  el('without-history').hidden = !shareChoices;
  ui.confirm.returnValue = 'cancel';
  ui.confirm.showModal();
  return new Promise(resolve => ui.confirm.addEventListener('close', () => resolve(ui.confirm.returnValue), {once: true}));
}

async function submit(simulate = false) {
  const prompt = ui.prompt.value.trim();
  if (!prompt) { status('请先输入问题。', true); return; }
  if (!current) await createSession({keepComposer: true});
  const session = current;
  const fingerprint = JSON.stringify([session.id, ui.model.value, prompt, simulate, ui.onlyPrompt.checked]);
  if (pendingSend?.fingerprint !== fingerprint) {
    pendingSend = {fingerprint, body: {
      request_id: crypto.randomUUID(), revision: session.revision, model: ui.model.value, prompt,
      context: ui.onlyPrompt.checked ? 'prompt' : 'recent', simulate_interruption: simulate
    }};
  }
  const {body} = pendingSend;
  try {
    await postTurn(session.id, body);
  } catch (error) {
    if (!error.details?.confirm_history_required) throw error;
    const model = registry[body.model];
    const answer = await confirmAction(
      `是否向 ${model.provider} 共享历史？`,
      `历史中有其他模型或本地演示生成的记录。选择共享后，最近 ${error.details.count} 轮完整问答和本条消息会发送给 ${model.provider}。`,
      '共享并发送', true
    );
    if (answer === 'cancel') {
      pendingSend = null;
      return;
    }
    body.context = answer === 'prompt' ? 'prompt' : 'recent';
    body.confirm_history = answer === 'confirm';
    await postTurn(session.id, body);
  }
  pendingSend = null;
  ui.prompt.value = '';
  await selectSession(session.id);
  await listSessions();
}

async function postTurn(sessionId, body) {
  try {
    await api(`/api/sessions/${sessionId}/turns`, body);
  } catch (error) {
    if (error.details && !error.details.confirm_history_required) {
      // A stale revision needs a fresh request. Keep the identity on a temporary failure.
      if (error.status === 409) pendingSend = null;
      await selectSession(sessionId);
    }
    throw error;
  }
}

async function recover(turn, command) {
  const session = current;
  if (command === 'retry' && turn.model !== 'demo') {
    const {provider} = registry[turn.model];
    const answer = await confirmAction('重新发送这条请求？', `Relay 会重新发送相同的内容给 ${provider}。上次请求可能已计费。`, '确认重试');
    if (answer !== 'confirm') return;
  }
  let recoveryError;
  try {
    await api(`/api/sessions/${session.id}/turns/${turn.id}/${command}`, {attempt: turn.attempt, confirm_retry: true});
  } catch (error) {
    if (error.status !== undefined && error.status !== 409) throw error;
    recoveryError = error;
  }
  await selectSession(session.id);
  if (recoveryError) {
    const updated = current.turns.find(item => item.id === turn.id);
    if (!updated || (updated.attempt === turn.attempt && updated.state === turn.state)) throw recoveryError;
    status('已同步这条请求的最新状态。');
  }
}

el('new').addEventListener('click', () => action(createSession));
el('example').addEventListener('click', () => {
  ui.prompt.value = '帮我把一次周末旅行拆成准备、出发、返程三个步骤。';
  ui.prompt.focus();
});
el('simulate').addEventListener('click', () => action(async () => {
  ui.model.value = 'demo';
  ui.prompt.value = '从这里继续我的计划。';
  await submit(true);
}));
el('composer').addEventListener('submit', event => {
  event.preventDefault();
  action(() => submit());
});

action(async () => {
  const {models} = await api('/api/models');
  registry = Object.fromEntries(models.map(model => [model.id, model]));
  for (const model of models) {
    const option = document.createElement('option');
    option.value = model.id;
    option.textContent = model.id === 'demo' ? model.provider : `${model.provider} · ${model.name}${model.available ? '' : '（缺少密钥）'}`;
    option.disabled = !model.available;
    ui.model.append(option);
  }
  const sessions = await listSessions();
  let previous;
  try {
    previous = localStorage.getItem('relay-session');
  } catch {
    // Storage may be disabled. Use the first session below.
  }
  const session = sessions.find(item => item.id === previous) || sessions[0];
  if (session) {
    await selectSession(session.id);
    highlight(session.id);
    if (latest() && registry[latest().model].available) ui.model.value = latest().model;
  }
});
