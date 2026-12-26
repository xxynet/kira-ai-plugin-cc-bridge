import {api} from './api.js';
import {messages} from './i18n.js';
import {renderDiff} from './diff.js';

const $ = id => document.getElementById(id);
const bridge = globalThis.PluginPageContext;
let lang = navigator.language.startsWith('zh') ? 'zh' : 'en';
let selected = null, detail = null, output = '', cursor = 0, generation = 0;
let busy = false, connected = null, tasks = [], sessions = [];
let historyKey, sessionKey, diffKey;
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
  for (const id of ['language', 'session', 'sessions', 'prompt', 'agent', 'history']) {
    $(id).setAttribute('aria-label', t(id));
  }
  $('session').placeholder = t('session');
  $('prompt').placeholder = t('prompt');
  renderList();
  renderDetail();
}

function renderList() {
  $('connection').textContent = connected === null ? '' : t(connected ? 'online' : 'offline');
  $('connection').dataset.state = connected ? 'online' : 'offline';
  const sid = $('session').value.trim();
  const visible = tasks.filter(r => !sid || r.sid === sid);
  $('submit-label').textContent = t(sid && visible.some(active) ? 'queue' : 'submit');
  const optionsKey = JSON.stringify([lang, sessions]);
  if (optionsKey !== sessionKey) {
    sessionKey = optionsKey;
    $('sessions').replaceChildren(...['', ...sessions].map(value => {
      const option = document.createElement('option');
      option.value = value;
      option.textContent = value || t('allSessions');
      return option;
    }));
  }
  $('sessions').value = sid;

  // Keep keyboard focus and scroll position stable between polls.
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
    title.textContent = r.instruction.slice(0, 160);
    const source = document.createElement('small');
    source.textContent = agentName(r.agent) + (sid ? '' : '  ·  ' + r.sid);
    button.replaceChildren(status, time, title, source);
    button.onclick = () => {
      $('agent').value = r.agent;
      switchSession(r.sid, r.id);
    };
    return button;
  }));
}

function renderDetail() {
  $('detail').hidden = !detail;
  $('welcome').hidden = !!detail;
  $('cancel').disabled = $('cancel').hidden = !detail || !active(detail);
  if (!detail) {
    $('instruction').textContent = $('output').textContent = $('diff').textContent = '';
    $('welcome-title').textContent = t(selected ? 'loading' : 'welcome');
    diffKey = null;
    return;
  }
  const r = detail;
  $('status').dataset.status = r.status;
  $('status').textContent = t(r.status);
  $('task-agent').textContent = agentName(r.agent);
  $('task-id').textContent = '#' + r.id.slice(0, 8);
  $('task-id').title = r.id;
  $('task-time').textContent = formatDate(r.created, true);
  $('failure').hidden = !(r.status === 'failed' && r.failure);
  if (!$('failure').hidden) {
    $('failure').textContent = t(r.failure) +
      (Number.isInteger(r.exit_code) ? ' (' + t('exitCode') + ' ' + r.exit_code + ')' : '');
  }
  $('truncated').hidden = !r.truncated;
  const text = output || t(active(r) ? 'waiting' : 'noOutput');
  if ($('instruction').textContent !== r.instruction) $('instruction').textContent = r.instruction;
  if ($('output').textContent !== text) $('output').textContent = text;
  const placeholder = t(r.diff_unavailable ? 'diffUnavailable' : active(r) ? 'pendingDiff' : 'noDiff');
  const key = r.diff || placeholder;
  if (diffKey !== key) {
    diffKey = key;
    const {added, removed} = renderDiff($('diff'), r.diff, placeholder);
    $('added').textContent = r.diff ? '+' + added : '';
    $('removed').textContent = r.diff ? '−' + removed : '';
  }
  $('diff-help').hidden = !r.diff;
}

function switchSession(value, id = null) {
  const sid = value.trim();
  if (sid !== draftSession) {
    if ($('prompt').value) drafts.set(draftSession, $('prompt').value);
    else drafts.delete(draftSession);
    draftSession = sid;
    $('prompt').value = drafts.get(sid) || '';
  }
  $('session').value = value;
  select(id);
}

function resetSelection(id) {
  generation++;
  selected = id;
  detail = null;
  output = '';
  cursor = 0;
  $('reader').scrollTop = 0;
  renderList();
  renderDetail();
  if (id) $('selected-task')?.scrollIntoView?.({block: 'nearest', inline: 'nearest'});
}

function select(id) {
  resetSelection(id);
  return refresh();
}

async function refresh() {
  const token = generation;
  try {
    const data = await api('/tasks');
    if (token !== generation) return;
    tasks = data.tasks;
    sessions = data.sessions;
    if (selected && !tasks.some(r => r.id === selected)) {
      resetSelection(null);
    } else if (selected) {
      const requested = cursor;
      let r;
      try {
        r = await api(`/tasks/${encodeURIComponent(selected)}?offset=${requested}`);
      } catch (error) {
        if (token !== generation) return;
        if (error.status !== 404) throw error;
        tasks = tasks.filter(task => task.id !== selected);
        resetSelection(null);
      }
      if (r) {
        if (token !== generation || requested !== cursor) return;
        detail = r;
        output += r.output;
        cursor = r.offset;
      }
    }
    if (connected === false) $('error').textContent = '';
    connected = true;
    renderList();
    renderDetail();
  } catch {
    if (token === generation) {
      connected = false;
      renderList();
      showError();
    }
  }
}

function showError() { $('error').textContent = t('error'); }

$('session').oninput = () => switchSession($('session').value);
$('sessions').onchange = () => switchSession($('sessions').value);
$('session').onkeydown = e => {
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
  const instruction = $('prompt').value;
  busy = $('submit').disabled = true;
  try {
    const r = await api('/tasks', {
      sid, agent: $('agent').value, instruction, queue: true,
    });
    if (draftSession === sid && $('prompt').value === instruction) $('prompt').value = '';
    if (drafts.get(sid) === instruction) drafts.delete(sid);
    if (submittedGeneration === generation) {
      await select(r.id);
    } else {
      await refresh();
    }
  } catch {
    showError();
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
    await refresh();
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
async function poll() {
  await refresh();
  setTimeout(poll, 1000);
}
poll();
