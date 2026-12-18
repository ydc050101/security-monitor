'use strict';
(() => {
  const tabs = [...document.querySelectorAll('[data-workspace]')];
  const panels = { monitor: document.getElementById('monitorView'), agent: document.getElementById('agentView'), reid: document.getElementById('reidView'), evidence: document.getElementById('evidenceView'), learning: document.getElementById('learningView'), operations: document.getElementById('operationsView') };
  function select(name, focus = false) {
    if (!panels[name]) return;
    for (const tab of tabs) {
      const active = tab.dataset.workspace === name;
      tab.setAttribute('aria-selected', String(active));
      tab.tabIndex = active ? 0 : -1;
      if (active && focus) tab.focus();
    }
    for (const [key, panel] of Object.entries(panels)) panel.hidden = key !== name;
    document.body.dataset.workspace = name;
    document.querySelectorAll('[data-open-workspace]').forEach((button) => {
      const active = button.dataset.openWorkspace === name;
      button.classList.toggle('selected', active);
      if (active) button.setAttribute('aria-current', 'page'); else button.removeAttribute('aria-current');
    });
    if (name !== 'evidence') document.querySelectorAll('#evidenceMedia video').forEach((video) => video.pause());
    window.dispatchEvent(new CustomEvent('monitor-workspace-change', { detail: name }));
    window.dispatchEvent(new Event('resize'));
  }
  tabs.forEach((tab, index) => {
    tab.addEventListener('click', () => select(tab.dataset.workspace));
    tab.addEventListener('keydown', (event) => {
      let next;
      if (event.key === 'ArrowRight') next = (index + 1) % tabs.length;
      if (event.key === 'ArrowLeft') next = (index + tabs.length - 1) % tabs.length;
      if (event.key === 'Home') next = 0;
      if (event.key === 'End') next = tabs.length - 1;
      if (next !== undefined) { event.preventDefault(); select(tabs[next].dataset.workspace, true); }
    });
  });
  window.selectMonitorWorkspace = select;
  document.querySelectorAll('[data-open-workspace]').forEach((button) => button.addEventListener('click', (event) => { event.preventDefault(); select(button.dataset.openWorkspace); }));
  select('monitor');
})();
