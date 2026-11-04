/* SPDX-License-Identifier: MIT */
(() => {
  'use strict';
  const $ = (id) => document.getElementById(id);
  const state = {projectId: '', items: [], status: 'idle'};
  const safePath = (project, attempt, action) => `/api/projects/${encodeURIComponent(project)}/queue/${encodeURIComponent(attempt)}/${action}`;
  async function request(path, options = {}) {
    const response = await fetch(path, options);
    let payload = null;
    try { payload = await response.json(); } catch (_) { throw new Error(`Server response unreadable (${response.status}).`); }
    if (!response.ok) throw new Error(payload?.detail || `Request failed (${response.status}).`);
    return payload;
  }
  function actionButton(item, action) {
    const button = document.createElement('button');
    button.type = 'button';
    button.textContent = action.label;
    button.disabled = !action.enabled;
    button.title = action.reason;
    button.setAttribute('aria-describedby', `queue-${item.attempt_id}-${action.kind}-reason`);
    if (action.enabled) button.addEventListener('click', async () => {
      state.status = 'recording intent';
      render();
      try {
        await request(safePath(state.projectId, item.attempt_id, `${action.kind}-request`), {method: 'POST'});
        state.status = `${action.label}: durable intent recorded. No provider submission was made.`;
      } catch (error) {
        state.status = error.message;
      }
      await render(state.projectId);
    });
    return button;
  }
  function renderItem(item) {
    const card = document.createElement('article');
    card.className = `workflow-card queue-item queue-${item.state}`;
    card.dataset.attemptId = item.attempt_id;
    const heading = document.createElement('strong');
    heading.textContent = `${item.recipe_id} ${item.recipe_version} · ${item.shot_id}`;
    const stateLine = document.createElement('span');
    stateLine.textContent = `${item.state.toUpperCase()} · durable ${item.durable_state}`;
    const mode = document.createElement('small');
    mode.textContent = item.execution_class === 'non_inference'
      ? `${item.mode} · NON-INFERENCE · targets ${item.target_count}`
      : `${item.mode} · targets ${item.target_count} · estimate: ${item.cost_basis}`;
    const readiness = document.createElement('small');
    readiness.textContent = `${item.runtime_ready ? 'Runtime ready' : `Runtime unavailable: ${item.readiness_reason}`} · uncertainty: ${item.cost_uncertainty}`;
    const last = document.createElement('small');
    last.textContent = `Last durable event: ${item.last_event || 'authorized'} · no live progress is invented`;
    const next = document.createElement('small');
    next.className = 'workflow-availability';
    next.textContent = item.next_action;
    const controls = document.createElement('div');
    controls.className = 'workflow-card-actions';
    item.actions.forEach((action) => {
      const reason = document.createElement('small');
      reason.id = `queue-${item.attempt_id}-${action.kind}-reason`;
      reason.textContent = action.reason;
      controls.append(actionButton(item, action), reason);
    });
    card.append(heading, stateLine, mode, readiness, last, next, controls);
    return card;
  }
  function render() {
    const list = $('queue-list'), note = $('queue-note');
    if (!list || !note) return;
    list.replaceChildren(...state.items.map(renderItem));
    note.textContent = !state.projectId
      ? 'Select a saved project to inspect its durable queue.'
      : state.status === 'loading' ? 'Loading durable queue…'
      : state.status === 'error' ? 'Durable queue unavailable. Recorded work is preserved.'
      : state.status || `${state.items.length} durable item(s). Refresh survives app restart.`;
  }
  async function load(projectId) {
    state.projectId = projectId || '';
    state.items = [];
    state.status = projectId ? 'loading' : 'idle';
    render();
    if (!projectId) return;
    try {
      state.items = await request(`/api/projects/${encodeURIComponent(projectId)}/queue`);
      state.status = '';
    } catch (_) {
      state.status = 'error';
    }
    render();
  }
  window.QueueUI = {
    render(projectId) { load(projectId); },
    getState() { return {projectId: state.projectId, items: state.items, status: state.status}; },
  };
  document.addEventListener('projects:selection-change', (event) => {
    window.QueueUI.render(event.detail.projectId);
  });
})();
