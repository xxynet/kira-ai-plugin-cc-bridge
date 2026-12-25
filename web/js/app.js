import {api} from './api.js';
import {messages} from './i18n.js';
const $ = id => document.getElementById(id);
let lang = navigator.language.startsWith('zh') ? 'zh' : 'en';
let selected = null, detail = null, output = '', cursor = 0, generation = 0, busy = false;
const t = key => messages[lang][key] || key;
function translate() {
  document.documentElement.lang = lang;
  document.querySelectorAll('[data-i18n]').forEach(el => {el.textContent = t(el.dataset.i18n);});
  if (!detail) $('status').textContent = t('empty');
}
$('language').value = lang;
$('language').onchange = () => {lang = $('language').value; translate();};
async function select(id) {
  generation++; selected = id; detail = null; output = ''; cursor = 0;
  $('output').textContent = ''; $('diff').textContent = ''; $('instruction').textContent = '';
  await refresh();
}
async function refresh() {
  const token = generation;
  try {
    const data = await api('/tasks');
    if (token !== generation) return;
    $('session-list').replaceChildren(...data.sessions.map(sid => {const b = document.createElement('button'); b.textContent = sid; b.onclick = () => changeSession(sid); return b;}));
    $('sessions').replaceChildren(...data.sessions.map(sid => {const el = document.createElement('option'); el.value = sid; return el;}));
    $('history').replaceChildren(...data.tasks.filter(r => !$('session').value || r.sid === $('session').value).map(r => {
      const b = document.createElement('button'); b.textContent = `${r.agent} · ${t(r.status)} · ${new Date(r.created * 1000).toLocaleString()}\n${r.instruction.slice(0,80)}`; b.setAttribute('aria-pressed',String(r.id === selected));
      b.onclick = () => {$('session').value = r.sid; $('agent').value = r.agent; select(r.id).catch(showError);}; return b;
    }));
    if (selected) {
      const requested = cursor;
      const r = await api(`/tasks/${encodeURIComponent(selected)}?offset=${requested}`);
      if (token !== generation) return;
      if (requested !== cursor) return;
      detail = r; output += r.output; cursor = r.offset;
      $('output').textContent = output;
      $('instruction').textContent = r.instruction;
      $('diff').textContent = r.diff;
      $('status').textContent = `${r.id} · ${t(r.status)}${r.truncated ? ' · ' + t('truncated') : ''}`;
    }
    $('cancel').disabled = !detail || !['queued','running'].includes(detail.status);
    $('error').textContent = '';
  } catch (e) {if (token === generation) showError(e);}
}
function showError() {$('error').textContent = t('error');}
function changeSession(sid) {
  $('session').value = sid;
  generation++; selected = null; detail = null; output = ''; cursor = 0;
  $('output').textContent = ''; $('diff').textContent = ''; $('instruction').textContent = '';
  $('status').textContent = t('empty'); $('cancel').disabled = true; refresh();
}
$('session').oninput = () => changeSession($('session').value);
$('compose').onsubmit = async e => {
  e.preventDefault(); if (busy) return;
  busy = true; $('submit').disabled = true;
  const submittedGeneration = generation;
  try {
    const r = await api('/tasks',{sid:$('session').value.trim(),agent:$('agent').value,instruction:$('prompt').value,queue:true});
    if (submittedGeneration === generation) {$('prompt').value = ''; await select(r.id);} else {await refresh();}
  } catch (e) {showError(e);} finally {busy = false; $('submit').disabled = false;}
};
$('cancel').onclick = async () => {
  if (!detail || detail.sid !== $('session').value) {$('error').textContent = t('changed'); return;}
  if (!confirm(t('confirm'))) return;
  try {await api(`/tasks/${encodeURIComponent(detail.id)}/cancel`,{}); await refresh();} catch (e) {showError(e);}
};
translate();
async function poll() {await refresh(); setTimeout(poll,1000);}
poll();
