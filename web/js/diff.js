// Render unified diffs as selectable plain text, never HTML from the workspace.
export function renderDiff(element, diff, placeholder) {
  let added = 0, removed = 0;
  element.dataset.empty = String(!diff);
  if (!diff) {
    element.textContent = placeholder;
    return {added, removed};
  }

  const lines = diff.split('\n');
  if (lines.at(-1) === '') lines.pop();
  const rows = [];
  let oldLine = 0, newLine = 0;
  for (const [i, text] of lines.entries()) {
    let kind = 'context', left = '', right = '';
    let label = text;
    const hunk = /^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@/.exec(text);
    if (text.startsWith('--- a/') && lines[i + 1]?.startsWith('+++ b/') && lines[i + 2]?.startsWith('@@ ')) {
      kind = 'file';
      const before = text.slice(6), after = lines[i + 1].slice(6);
      label = before === after ? before : before + ' → ' + after;
    } else if (rows.at(-1)?.className === 'file' && text.startsWith('+++ b/')) {
      continue;
    } else if (hunk) {
      kind = 'hunk';
      oldLine = Number(hunk[1]);
      newLine = Number(hunk[2]);
    } else if (text.startsWith('+')) {
      kind = 'addition';
      added++;
      right = newLine++;
    } else if (text.startsWith('-')) {
      kind = 'deletion';
      removed++;
      left = oldLine++;
    } else if (text.startsWith(' ')) {
      left = oldLine++;
      right = newLine++;
    }
    const row = document.createElement('div');
    row.className = kind;
    row.dataset.lines = String(left).padStart(5) + '  ' + String(right).padStart(5);
    row.textContent = label;
    rows.push(row);
  }
  element.replaceChildren(...rows);
  return {added, removed};
}
