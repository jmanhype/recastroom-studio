/* SPDX-License-Identifier: MIT */
(() => {
  'use strict';
  const $ = (id) => document.getElementById(id);
  const state = {projectId: '', recipes: [], package: null, status: 'idle'};
  async function request(path, options = {}) {
    const response = await fetch(path, options);
    let payload = null;
    try { payload = await response.json(); } catch (_) { throw new Error(`Server response unreadable (${response.status}).`); }
    if (!response.ok) throw new Error(payload?.detail || `Request failed (${response.status}).`);
    return payload;
  }
  function selectedRecipe() {
    return state.recipes.find((item) => item.id === $('recipe-package-select').value) || null;
  }
  function controls() {
    const recipe = selectedRecipe();
    const approved = $('package-owner-approved').checked;
    const wording = [$('package-source').value.trim(), $('package-license').value.trim(), $('package-wording').value.trim()];
    $('recipe-package-export').disabled = !state.projectId || !recipe || !approved || wording.some((value) => !value);
    $('recipe-package-import').disabled = !$('recipe-package-file').files.length;
  }
  function render() {
    const select = $('recipe-package-select');
    select.replaceChildren(new Option(state.recipes.length ? 'Select a project recipe' : 'No imported recipe', ''));
    state.recipes.filter((item) => item.source === 'project').forEach((item) => {
      select.append(new Option(`${item.id} · ${item.version}`, item.id));
    });
    controls();
    $('recipe-package-note').textContent = !state.projectId
      ? 'Select a saved project.'
      : state.status === 'loading' ? 'Loading project recipes…'
      : state.status === 'error' ? 'Project recipes unavailable.'
      : state.status || 'Only explicit owner-approved project recipes can be exported.';
  }
  async function load(projectId) {
    state.projectId = projectId || '';
    state.recipes = [];
    state.status = projectId ? 'loading' : 'idle';
    render();
    if (!projectId) return;
    try {
      state.recipes = await request(`/api/recipes/v1?project_id=${encodeURIComponent(projectId)}`);
      state.status = '';
    } catch (_) {
      state.status = 'error';
    }
    render();
  }
  async function exportPackage() {
    const recipe = selectedRecipe();
    if (!recipe) return;
    const query = new URLSearchParams({
      owner_approved: 'true',
      source: $('package-source').value.trim(),
      license: $('package-license').value.trim(),
      wording: $('package-wording').value.trim(),
    });
    const packageId = `recipe-package-${await sha256Identity(recipe.id, recipe.version)}`;
    try {
      state.status = 'Exporting…';
      render();
      const payload = await request(`/api/projects/${encodeURIComponent(state.projectId)}/recipe-packages/${encodeURIComponent(packageId)}/export?${query}`);
      state.package = payload;
      $('recipe-package-json').value = payload.canonical_json;
      $('recipe-package-hashes').textContent = `Package bytes ${payload.hashes.exact_package_bytes_sha256} · manifest content ${payload.hashes.manifest_content_sha256}`;
      state.status = 'Private package exported. Import validates separately and never executes.';
    } catch (error) {
      state.package = null;
      $('recipe-package-json').value = '';
      $('recipe-package-hashes').textContent = 'No package exported.';
      state.status = `Export refused: ${error.message}`;
    }
    render();
  }
  async function sha256Identity(recipeId, version) {
    const bytes = new TextEncoder().encode(`${recipeId}\0${version}`);
    const digest = await crypto.subtle.digest('SHA-256', bytes);
    return Array.from(new Uint8Array(digest)).map((value) => value.toString(16).padStart(2, '0')).join('').slice(0, 32);
  }
  async function importPackage() {
    const file = $('recipe-package-file').files[0];
    if (!file) return;
    try {
      const text = await file.text();
      const result = await request(`/api/projects/${encodeURIComponent(state.projectId)}/recipe-packages`, {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: text,
      });
      state.status = `Import accepted: ${result.package.package_id}. Stored protected; no execution queued.`;
    } catch (error) {
      state.status = `Import refused: ${error.message}`;
    }
    render();
  }
  window.RecipePackagesUI = {
    getState() { return {...state}; },
    async render(projectId) { await load(projectId); },
  };
  ['recipe-package-select', 'package-source', 'package-license', 'package-wording', 'package-owner-approved']
    .forEach((id) => $(id).addEventListener('change', controls));
  $('recipe-package-export').addEventListener('click', exportPackage);
  $('recipe-package-file').addEventListener('change', controls);
  $('recipe-package-import').addEventListener('click', importPackage);
  document.addEventListener('projects:selection-change', (event) => {
    window.RecipePackagesUI.render(event.detail.projectId);
  });
})();
