export function conversations(tasks) {
  const groups = new Map();
  for (const task of tasks) {
    const key = task.conversation_id;
    if (!groups.has(key)) groups.set(key, {last: task, ids: new Set()});
    const group = groups.get(key);
    group.first = task;
    group.ids.add(task.id);
  }
  return [...groups.values()];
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
