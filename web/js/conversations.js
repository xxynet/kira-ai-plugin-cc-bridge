// A new conversation starts with the first attempt, even if the CLI fails.
export function conversations(tasks) {
  const latest = new Map();
  const groups = [];
  for (const task of [...tasks].reverse()) {
    const key = JSON.stringify([task.sid, task.agent, task.workspace]);
    let group = latest.get(key);
    if (!group || task.new_session) {
      group = {first: task, ids: new Set(), key};
      groups.push(group);
      latest.set(key, group);
    }
    group.ids.add(task.id);
    group.last = task;
  }
  for (const group of groups) group.archived = latest.get(group.key) !== group;
  return groups.sort((a, b) => b.last.created - a.last.created);
}

export function failureText(turn, t) {
  return t(turn.failure) +
    (Number.isInteger(turn.exit_code) ? ' (' + t('exitCode') + ' ' + turn.exit_code + ')' : '');
}

export function renderTurns(container, turns, t, formatDate) {
  container.replaceChildren(...turns.map(turn => {
    const row = document.createElement('div');
    const question = document.createElement('p');
    question.className = 'bubble user';
    question.dir = 'auto';
    question.textContent = turn.instruction;
    const label = document.createElement('div');
    label.className = 'turn-label';
    label.textContent = [t('output'), formatDate(turn.created), t(turn.status)].join('  ·  ');
    const answer = document.createElement('p');
    answer.className = 'bubble assistant';
    answer.dir = 'auto';
    answer.textContent = turn.reply ? turn.reply + (turn.clipped ? '…' : '') : t(turn.status);
    const parts = [question, label];
    if (turn.status === 'failed' && turn.failure) {
      const error = document.createElement('p');
      error.className = 'turn-error';
      error.textContent = failureText(turn, t);
      parts.push(error);
    }
    if (turn.reply || parts.length === 2) parts.push(answer);
    row.replaceChildren(...parts);
    return row;
  }));
}
