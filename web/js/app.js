import {api, watchTasks} from './api.js';
import {messages} from './i18n.js';

const $ = id => document.getElementById(id);
const bridge = globalThis.PluginPageContext;
let lang = navigator.language.startsWith('zh') ? 'zh' : 'en';
let selected = null, detail = null, generation = 0;
let busy = false, connected = null, tasks = [], sessions = [];
let historyKey, sessionKey;
const drafts = new Map();
let draftSession = '';
const t = key => messages[lang][key] || key;
const active = task => task.status === 'queued' || task.status === 'running';
const agentName = agent => agent === 'claude' ? 'Claude Code' : 'Codex';

function formatDate(epoch, full = false) {
  return new Date(epoch * 1000).toLocaleString(lang === 'zh' ? 'zh-CN' : 'en-GB', {
    ...(full && {year: 'numeric'}), month: '2-digit', day: '2-digit',
    hour: '2-digit', minute: '2-digit', hour12: false,
  });
}

function translate() {
  document.documentElement.lang = lang;
  $('language').value = lang;
  document.querySelectorAll('[data-i18n]').forEach(el => {el.textContent = t(el.dataset.i18n);});
  for (const id of ['language', 'session', 'sessions', 'prompt', 'agent', 'history', 'workspace']) {
    $(id).setAttribute('aria-label', t(id));
  }
  $('session').placeholder = t('session');
  $('workspace').placeholder = t('workspace');
  $('prompt').placeholder = t('prompt');
  renderList();
  renderDetail();
}

function renderList() {
  $('connection').textContent = connected === null ? '' : t(connected ? 'online' : 'offline');
  $('connection').dataset.state = connected ? 'online' : 'offline';
  const sid = $('session').value.trim();
  const visible = tasks.filter(r => !sid || r.sid === sid);
  $('submit-label').textContent = t(sid && visible.some(r => active(r) && [r.requested_workspace || '', r.workspace].includes($('workspace').value.trim())) ? 'queue' : 'submit');
  const options = [...new Set([...sessions, ...tasks.map(r => r.sid)])].sort();
  const optionsKey = JSON.stringify([lang, options]);
  if (optionsKey !== sessionKey) {
    sessionKey = optionsKey;
    $('sessions').replaceChildren(...['', ...options].map(value => {
      const option = document.createElement('option');
      option.value = value;
      option.textContent = value || t('allSessions');
      return option;
    }));
  }
  $('sessions').value = sid;

  // Keep keyboard focus and scroll position stable during updates.
  const key = JSON.stringify([lang, sid, selected, visible.map(r => [r.id, r.status])]);
  if (key === historyKey) return;
  historyKey = key;
  $('count').textContent = visible.length;
  $('no-history').hidden = visible.length > 0;
  $('history').replaceChildren(...visible.map(r => {
    const button = document.createElement('button');
    button.type = 'button';
    button.setAttribute('aria-pressed', String(r.id === selected));
    if (r.id === selected) button.id = 'selected-task';
    const status = document.createElement('span');
    status.className = 'state';
    status.dataset.status = r.status;
    status.textContent = t(r.status);
    const time = document.createElement('time');
    time.textContent = formatDate(r.created);
    const title = document.createElement('strong');
    title.textContent = r.instruction;
    const source = document.createElement('small');
    source.textContent = agentName(r.agent) + (sid ? '' : '  ·  ' + r.sid);
    if (r.workspace) {
      source.textContent += '  ·  ' + r.workspace;
      source.title = r.workspace;
    }
    button.replaceChildren(status, time, title, source);
    button.onclick = () => {
      switchSession(r.sid, r.id, r);
    };
    return button;
  }));
}

function renderDetail() {
  $('detail').hidden = !detail;
  $('welcome').hidden = !!detail;
  $('cancel').disabled = $('cancel').hidden = !detail || !active(detail);
  if (!detail) {
    $('task-workspace').textContent = $('instruction').textContent = $('output').textContent = '';
    $('welcome-title').textContent = t(selected ? 'loading' : 'welcome');
    return;
  }
  const r = detail;
  $('status').dataset.status = r.status;
  $('status').textContent = t(r.status);
  $('task-workspace').textContent = r.workspace || '';
  $('task-agent').textContent = agentName(r.agent);
  $('task-id').textContent = '#' + r.id.slice(0, 8);
  $('task-id').title = r.id;
  $('task-time').textContent = formatDate(r.created, true);
  $('failure').hidden = !(r.status === 'failed' && r.failure);
  if (!$('failure').hidden) {
    $('failure').textContent = t(r.failure) +
      (Number.isInteger(r.exit_code) ? ' (' + t('exitCode') + ' ' + r.exit_code + ')' : '');
  }
  if ($('instruction').textContent !== r.instruction) $('instruction').textContent = r.instruction;
  if (!r.lastSeq) $('output').textContent = t(active(r) ? 'waiting' : 'noOutput');
}

function appendOutput(firstSeq, messages) {
  const output = $('output');
  // Each message occupies one text node, including its leading newline.
  if (firstSeq > 1) $('truncated').hidden = false;
  if (detail.lastSeq && firstSeq > detail.first_seq) {
    while (output.firstChild && detail.first_seq < firstSeq) {
      output.firstChild.remove();
      detail.first_seq++;
    }
    if (output.firstChild) output.firstChild.deleteData(0, 1);
    else detail.lastSeq = 0;
  }
  detail.first_seq = firstSeq;
  for (const message of messages) {
    if (message.seq <= detail.lastSeq) continue;
    if (!detail.lastSeq) output.replaceChildren();
    output.append((detail.lastSeq ? '\n' : '') + message.content + (message.clipped ? '…' : ''));
    if (message.clipped) $('truncated').hidden = false;
    detail.lastSeq = message.seq;
  }
}

function draft() {
  return {instruction: $('prompt').value, agent: $('agent').value || 'codex',
    workspace: $('workspace').hidden ? '' : $('workspace').value.trim(), new_session: !!$('new-session').checked};
}

function switchSession(value, id = null, task = null) {
  const sid = value.trim();
  if (sid !== draftSession) {
    const previous = draft();
    if (previous.instruction) drafts.set(draftSession, previous);
    else drafts.delete(draftSession);
    draftSession = sid;
    const saved = drafts.get(sid);
    $('prompt').value = saved?.instruction || '';
    $('agent').value = saved?.agent || 'codex';
    $('workspace').value = saved?.workspace || '';
    $('new-session').checked = !!saved?.new_session;
  }
  if (task && !$('prompt').value) {
    $('agent').value = task.agent;
    $('workspace').value = $('workspace').hidden ? '' : (task.requested_workspace || '');
    $('new-session').checked = false;
  }
  $('session').value = value;
  select(id);
}

function resetSelection(id) {
  generation++;
  selected = id;
  detail = null;
  $('reader').scrollTop = 0;
  renderList();
  renderDetail();
  if (id) $('selected-task')?.scrollIntoView?.({block: 'nearest', inline: 'nearest'});
}

function select(id) {
  resetSelection(id);
  if (connected) subscribe(id);
}

function update(data) {
  switch (data.type) {
    case 'snapshot':
      tasks = data.tasks;
      sessions = data.sessions;
      $('workspace').hidden = !data.allow_custom_workspace;
      if (connected === false) $('error').textContent = '';
      connected = true;
      if (selected && !tasks.some(r => r.id === selected)) resetSelection(null);
      if (selected) subscribe(selected);
      break;
    case 'task': {
      const task = data.task;
      const index = tasks.findIndex(r => r.id === task.id);
      if (index < 0) tasks.unshift(task);
      else tasks[index] = task;
      if (detail?.id === task.id) {
        Object.assign(detail, task, {instruction: detail.instruction});
        renderDetail();
      }
      break;
    }
    case 'removed':
      tasks = tasks.filter(r => r.id !== data.id);
      if (selected === data.id) select(null);
      break;
    case 'missing':
      if (selected === data.id) select(null);
      return;
    case 'detail': {
      if (data.detail.id !== selected) return;
      const {messages, ...task} = data.detail;
      detail = {...task, lastSeq: 0};
      $('truncated').hidden = true;
      appendOutput(task.first_seq, messages);
      renderDetail();
      return;
    }
    case 'messages':
      if (detail?.id === data.id) appendOutput(data.first_seq, data.messages);
      return;
    default:
      return;
  }
  renderList();
}

function showError() { $('error').textContent = t('error'); }

$('session').oninput = () => switchSession($('session').value);
$('sessions').onchange = () => switchSession($('sessions').value);
$('workspace').oninput = renderList;
$('workspace').onkeydown = $('session').onkeydown = e => {
  if (e.key === 'Enter' && !e.isComposing) e.preventDefault();
};
$('language').onchange = () => { lang = $('language').value; translate(); };
$('prompt').onkeydown = e => {
  if (!e.isComposing && e.key === 'Enter' && (e.ctrlKey || e.metaKey)) {
    e.preventDefault();
    $('compose').requestSubmit();
  }
};
$('compose').onsubmit = async e => {
  e.preventDefault();
  if (busy) return;
  $('error').textContent = '';
  const submittedGeneration = generation;
  const sid = $('session').value.trim();
  if (sid !== draftSession) {
    switchSession($('session').value);
    return;
  }
  const submitted = draft();
  busy = $('submit').disabled = true;
  try {
    const r = await api('/tasks', {sid, ...submitted, queue: true});
    if (draftSession === sid && JSON.stringify(draft()) === JSON.stringify(submitted)) {
      $('prompt').value = '';
      $('new-session').checked = false;
    }
    if (JSON.stringify(drafts.get(sid)) === JSON.stringify(submitted)) drafts.delete(sid);
    if (submittedGeneration === generation) {
      select(r.id);
    }
  } catch (err) {
    $('error').textContent = t(err.status === 400 ? 'invalidTask' : 'error');
  } finally {
    busy = $('submit').disabled = false;
  }
};
const interrupt = $('interrupt');
let pendingCancel = null;
$('cancel').onclick = () => {
  if (!detail || detail.sid !== $('session').value.trim()) {
    $('error').textContent = t('changed');
    return;
  }
  pendingCancel = {id: detail.id, sid: detail.sid, generation};
  interrupt.returnValue = '';
  interrupt.showModal();
};
interrupt.onclose = async () => {
  const target = pendingCancel;
  pendingCancel = null;
  if (!target || interrupt.returnValue !== 'interrupt') return;
  if (target.generation !== generation || target.sid !== $('session').value.trim() || target.id !== detail?.id) {
    $('error').textContent = t('changed');
    return;
  }
  try {
    await api(`/tasks/${encodeURIComponent(target.id)}/cancel`, {});
  } catch {
    showError();
  }
};
function applyContext(context) {
  if (context?.locale) lang = context.locale.startsWith('zh') ? 'zh' : 'en';
  translate();
}
bridge?.onContext?.(applyContext);
applyContext(bridge?.getContext?.());
const subscribe = watchTasks(update, authFailed => {
  connected = false;
  if (authFailed) {
    $('error').dataset.i18n = 'authFailed';
    $('error').textContent = t('authFailed');
  }
  renderList();
});
