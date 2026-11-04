/* SPDX-License-Identifier: MIT */
(() => {
  'use strict';
  const $ = (id) => document.getElementById(id);
  const state = {projectId: '', entries: [], offset: 0, pageSize: 9, status: 'loading'};
  async function request(path, options = {}) {
    const response = await fetch(path, options);
    let payload = null;
    try { payload = await response.json(); } catch (_) { throw new Error(`Server response unreadable (${response.status}).`); }
    if (!response.ok) throw new Error(payload?.detail || `Request failed (${response.status}).`);
    return payload;
  }
  function card(entry) {
    const item = document.createElement('article');
    item.className = `workflow-card gallery-entry gallery-${entry.availability}`;
    item.tabIndex = 0;
    item.setAttribute('aria-label', `${entry.name} recipe package`);
    const heading = document.createElement('strong');
    heading.textContent = `${entry.name} · ${entry.recipe_id} ${entry.recipe_version}`;
    const status = document.createElement('span');
    status.textContent = `${entry.availability} · ${entry.category}`;
    const provenance = document.createElement('details');
    const summary = document.createElement('summary');
    summary.textContent = 'Inspect provenance and roles';
    const facts = document.createElement('div');
    facts.textContent = [
      `Package ${entry.exact_package_bytes_sha256}`,
      `Manifest ${entry.manifest_content_sha256}`,
      `Source ${entry.provenance.source}`,
      `License ${entry.provenance.license}`,
      entry.provenance.wording,
      `Runtime ${entry.runtime.role} · readiness ${entry.runtime.readiness_code}`,
      `Models ${entry.models.map((model) => model.role).join(', ') || 'none'}`,
      `Cost ${entry.cost.state}: ${entry.cost.basis} ${entry.cost.uncertainty}`,
    ].join(' · ');
    provenance.append(summary, facts);
    const availability = document.createElement('small');
    availability.className = 'workflow-availability';
    availability.textContent = entry.availability_reason;
    const controls = document.createElement('div');
    controls.className = 'links';
    const input = document.createElement('button');
    input.type = 'button';
    input.textContent = 'Import to selected project';
    input.disabled = !state.projectId;
    input.title = state.projectId ? 'Validates first; never queues execution.' : 'Select a saved project first.';
    input.addEventListener('click', async () => {
      await importPayload(entry.canonical_json, input);
    });
    controls.append(input);
    item.append(heading, status, provenance, availability, controls);
    return item;
  }
  function render() {
    $('recipe-gallery-grid').replaceChildren(...state.entries.map(card));
    $('gallery-previous').disabled = state.offset === 0;
    $('gallery-next').disabled = state.entries.length < state.pageSize;
    $('gallery-import').disabled = !$('gallery-import-file').files.length || !state.projectId;
    $('gallery-note').textContent = state.status === 'loading' ? 'Loading local gallery…'
      : state.status === 'error' ? 'Local gallery unavailable. Existing packages remain protected.'
      : state.status || `${state.entries.length} package(s) shown from local offset ${state.offset}. Import never executes.`;
  }
  async function load() {
    state.status = 'loading'; render();
    try {
      const query = new URLSearchParams({limit: String(state.pageSize), offset: String(state.offset)});
      state.entries = await request(`/api/recipes/v1/gallery?${query}`);
      state.status = '';
    } catch (_) { state.status = 'error'; }
    render();
  }
  async function importPayload(text, button = undefined) {
    const target = button || $('gallery-import');
    target.disabled = true;
    try {
      const result = await request(`/api/projects/${encodeURIComponent(state.projectId)}/recipe-packages`, {
        method: 'POST', headers: {'Content-Type': 'application/json'}, body: text,
      });
      state.status = `Import accepted: ${result.package.package_id}. Protected storage only; no execution queued.`;
    } catch (error) {
      state.status = `Import refused: ${error.message}`;
    }
    render();
  }
  window.RecipeGallery = {
    render() { load(); },
    getState() { return JSON.parse(JSON.stringify(state)); },
    setProject(projectId) {
      state.projectId = projectId || '';
      render();
    },
  };
  $('gallery-previous').addEventListener('click', () => {
    state.offset = Math.max(0, state.offset - state.pageSize); load();
  });
  $('gallery-next').addEventListener('click', () => {
    if (state.entries.length === state.pageSize) {
      state.offset += state.pageSize; load();
    }
  });
  $('gallery-import-file').addEventListener('change', render);
  $('gallery-import').addEventListener('click', async () => {
    const file = $('gallery-import-file').files[0];
    if (file) await importPayload(await file.text());
  });
  document.addEventListener('projects:selection-change', (event) => {
    window.RecipeGallery.setProject(event.detail.projectId);
  });
  window.RecipeGallery.render();
})();
