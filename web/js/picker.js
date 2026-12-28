export function picker(trigger, menu, entries, showLabel = true) {
  function set(value) {
    trigger.value = value;
    for (const item of menu.children) {
      const selected = item.value === value;
      item.setAttribute('aria-selected', String(selected));
      if (selected && showLabel) trigger.textContent = item.textContent;
    }
  }

  function options(rows) {
    menu.replaceChildren(...rows.map(([value, label]) => {
      const item = document.createElement('button');
      item.type = 'button';
      item.tabIndex = -1;
      item.value = value;
      item.textContent = label;
      item.setAttribute('role', 'option');
      item.onclick = () => {
        set(value);
        menu.hidePopover();
        trigger.focus();
        trigger.onchange?.();
      };
      return item;
    }));
  }

  function open() {
    const anchor = trigger.closest('.session-field') || trigger;
    const rect = anchor.getBoundingClientRect();
    const above = rect.top > innerHeight - rect.bottom;
    const space = above ? rect.top : innerHeight - rect.bottom;
    Object.assign(menu.style, {
      minWidth: rect.width + 'px',
      maxHeight: Math.min(320, space - 16) + 'px',
      top: above ? 'auto' : rect.bottom + 6 + 'px',
      bottom: above ? innerHeight - rect.top + 6 + 'px' : 'auto',
      left: '8px',
    });
    menu.showPopover();
    menu.style.left = Math.max(8, Math.min(rect.left, innerWidth - menu.offsetWidth - 8)) + 'px';
    trigger.setAttribute('aria-expanded', 'true');
    const items = [...menu.children];
    (items.find(item => item.value === trigger.value) || items[0])?.focus();
  }

  trigger.popoverTargetElement = menu;
  trigger.onclick = event => {
    event.preventDefault();
    if (menu.matches(':popover-open')) menu.hidePopover();
    else open();
  };
  trigger.onkeydown = event => {
    if (['ArrowDown', 'ArrowUp'].includes(event.key)) {
      event.preventDefault();
      open();
    }
  };
  menu.ontoggle = event => trigger.setAttribute('aria-expanded', String(event.newState === 'open'));
  menu.onkeydown = event => {
    if (event.key === 'Escape' || event.key === 'Tab') {
      menu.hidePopover();
      trigger.focus();
      return;
    }
    const items = [...menu.children];
    const index = items.indexOf(event.target);
    const next = {ArrowDown: index + 1, ArrowUp: index - 1, Home: 0, End: items.length - 1}[event.key];
    if (next !== undefined) {
      event.preventDefault();
      items[(next + items.length) % items.length].focus();
    }
  };
  options(entries);
  if (entries.length) set(entries[0][0]);
  return {set, options, open};
}
