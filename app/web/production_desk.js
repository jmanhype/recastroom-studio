/* SPDX-License-Identifier: MIT */
(() => {
  'use strict';
  const $ = (id) => document.getElementById(id);
  const NATIVE_RECIPE_ID = 'native-whole-frame';
  const state = {
    projectId: '', recipes: [], scenes: [], characters: [], operation: null,
    recipe: null, readiness: null, queue: [], timeline: null, takes: [],
    selectedTakeId: null, candidateTakeId: null, exportRecord: null, status: 'idle',
    nativeReadiness: null, nativeFacts: null, nativeTake: null, comparisonUrl: '',
    reviewedTakeId: null, nativeRunning: false,
  };
  let requestEpoch = 0;
  async function request(path, options = {}) {
    const response = await fetch(path, options);
    let payload = null;
    try { payload = await response.json(); } catch (_) { throw new Error(`Server response unreadable (${response.status}).`); }
    if (!response.ok) throw new Error(payload?.detail || `Request failed (${response.status}).`);
    return payload;
  }
  function selectedScene() { return state.scenes.find((item) => item.id === $('desk-scene').value) || null; }
  function selectedShot() { return selectedScene()?.shots?.find((item) => item.id === $('desk-shot').value) || null; }
  function selectedShotState() {
    return state.timeline?.shots?.find((item) => item.shot_id === $('desk-shot').value) || null;
  }
  function selectedCharacter() {
    const value = $('desk-character').value;
    if (!value) return null;
    const [id, version] = value.split(':');
    return state.characters.find((item) => item.character.character_id === id
      && Number(item.character.version) === Number(version)) || null;
  }
  function selectedRecipe() { return state.recipes.find((item) => item.id === $('desk-recipe').value) || null; }
  function nativeSelected() { return selectedRecipe()?.id === NATIVE_RECIPE_ID; }
  function regionValue() {
    return {
      x: Number($('desk-region-x').value), y: Number($('desk-region-y').value),
      width: Number($('desk-region-width').value), height: Number($('desk-region-height').value),
    };
  }
  function nativeSelection() {
    const recipe = selectedRecipe(), scene = selectedScene();
    return recipe && scene ? {
      recipe: recipe.canonical_sha256, source: $('desk-source').value,
      scene: scene.id, shot: $('desk-shot').value, preset: $('desk-native-preset').value,
      region: regionValue(), rights: $('desk-rights').checked,
    } : null;
  }
  function nativeReady() {
    if (!state.nativeReadiness?.ready || !nativeSelected()) return false;
    const whenChecked = state.nativeReadiness.selection;
    const current = nativeSelection();
    return JSON.stringify(whenChecked) === JSON.stringify(current);
  }
  function recipeReadyForCheck() {
    const recipe = selectedRecipe(), region = regionValue();
    return Boolean(recipe?.canonical_sha256?.match?.(/^[0-9a-f]{64}$/))
      && Number.isFinite(region.x) && Number.isFinite(region.y)
      && Number.isFinite(region.width) && Number.isFinite(region.height)
      && region.x >= 0 && region.y >= 0 && region.width > 0 && region.height > 0;
  }
  function latestTake() { return state.takes.at(-1) || null; }
  function boundedRegionInput(input, maximum) {
    input.value = String(Math.max(Number(input.min), Math.min(Number(input.value), maximum)));
    input.max = String(maximum);
  }
  function updateRegionBounds() {
    if (!state.nativeFacts) return;
    boundedRegionInput($('desk-region-x'), state.nativeFacts.width - 1);
    boundedRegionInput($('desk-region-y'), state.nativeFacts.height - 1);
    boundedRegionInput($('desk-region-width'), state.nativeFacts.width - Number($('desk-region-x').value));
    boundedRegionInput($('desk-region-height'), state.nativeFacts.height - Number($('desk-region-y').value));
  }
  function fact(name, value) {
    const node = document.querySelector(`#desk-readiness [data-desk-fact="${name}"] dd`);
    if (node) node.textContent = value;
  }
  function controls() {
    const project = Boolean(state.projectId);
    const inputs = Boolean(selectedScene() && selectedShot() && selectedCharacter() && selectedRecipe());
    const native = nativeSelected();
    const nativeInputs = Boolean(selectedScene() && selectedShot() && $('desk-source').value
      && $('desk-native-preset').value && recipeReadyForCheck());
    $('desk-recast-inputs').hidden = native;
    $('desk-recast-actions').hidden = native;
    $('desk-bind').hidden = native;
    $('desk-native-controls').hidden = !native;
    $('desk-native-actions').hidden = !native;
    $('desk-native-review').hidden = !native;
    $('desk-native-check').hidden = !native;
    $('desk-native-check').disabled = !project || !nativeInputs;
    $('desk-native-run').disabled = !nativeReady() || state.nativeRunning;
    $('desk-region-full').disabled = !state.nativeFacts;
    $('desk-bind').disabled = native || !project || !inputs || !$('desk-rights').checked;
    const bound = Boolean(state.operation && state.readiness?.ready);
    $('desk-run').disabled = !bound || state.selectedTakeId;
    $('desk-rerender').disabled = !bound || !state.selectedTakeId;
    $('desk-review').disabled = !state.candidateTakeId || !$('desk-review-note').value.trim();
    const shotState = selectedShotState();
    $('desk-select').disabled = !state.candidateTakeId
      || state.candidateTakeId !== state.reviewedTakeId || !shotState;
    const candidate = latestTake();
    $('desk-select-candidate').disabled = !candidate || !shotState
      || (native && candidate.id !== state.reviewedTakeId);
    $('desk-export').disabled = !state.selectedTakeId || Boolean(state.exportRecord);
  }
  function renderQueue() {
    $('desk-queue').replaceChildren(...state.queue.map((item) => {
      const card = document.createElement('article');
      card.className = `workflow-card queue-${item.state}`;
      const title = document.createElement('strong');
      title.textContent = `${item.recipe_id} · ${item.state}`;
      const detail = document.createElement('small');
      detail.textContent = `${item.execution_class} · durable ${item.durable_state} · ${item.next_action}`;
      card.append(title, detail);
      return card;
    }));
  }
  function render() {
    const recipeSelect = $('desk-recipe'), sceneSelect = $('desk-scene'),
      shotSelect = $('desk-shot'), characterSelect = $('desk-character'),
      sourceSelect = $('desk-source');
    const selectedRecipeId = recipeSelect.value, selectedSceneId = sceneSelect.value;
    const selectedShotId = shotSelect.value, selectedCharacterId = characterSelect.value;
    const selectedSourceId = sourceSelect.value;
    recipeSelect.replaceChildren(new Option(state.recipes.length ? 'Select recipe' : 'No recipe', ''));
    state.recipes.filter((item) => (item.id === 'recast-room' && item.source === 'built_in')
      || (item.id === NATIVE_RECIPE_ID && item.source === 'project'))
      .forEach((item) => recipeSelect.append(new Option(`${item.name} · ${item.version}`, item.id)));
    sceneSelect.replaceChildren(new Option(state.scenes.length ? 'Select scene' : 'No scene', ''));
    state.scenes.forEach((item) => sceneSelect.append(new Option(`${item.id} · revision ${item.revision}`, item.id)));
    const scene = state.scenes.find((item) => item.id === selectedSceneId)
      || state.scenes.at(-1) || null;
    shotSelect.replaceChildren(new Option(scene ? 'Select shot' : 'No shot', ''));
    scene?.shots?.forEach((item) => shotSelect.append(new Option(`${item.id} · ${item.kind}`, item.id)));
    sourceSelect.replaceChildren(new Option(scene ? 'Select protected source' : 'No source', ''));
    if (scene) sourceSelect.append(new Option(
      `${scene.source.asset_id.slice(0, 12)} · ${scene.source.sha256.slice(0, 12)}`,
      scene.source.asset_id,
    ));
    characterSelect.replaceChildren(new Option(state.characters.length ? 'Select performer' : 'No performer', ''));
    state.characters.forEach((item) => characterSelect.append(new Option(
      `${item.character.name} · v${item.character.version}`,
      `${item.character.character_id}:${item.character.version}`,
    )));
    recipeSelect.value = state.recipes.some((item) => item.id === selectedRecipeId) ? selectedRecipeId : '';
    const currentScene = scene;
    sceneSelect.value = currentScene?.id || '';
    shotSelect.value = currentScene?.shots?.some((item) => item.id === selectedShotId) ? selectedShotId : '';
    sourceSelect.value = currentScene?.source?.asset_id === selectedSourceId
      ? selectedSourceId : (currentScene?.source?.asset_id || '');
    characterSelect.value = state.characters.some((item) =>
      `${item.character.character_id}:${item.character.version}` === selectedCharacterId) ? selectedCharacterId : '';
    if (state.nativeFacts) {
      updateRegionBounds();
    }
    renderQueue();
    const activeRecipe = selectedRecipe() || state.recipe;
    fact('recipe', activeRecipe ? `${activeRecipe.name} ${activeRecipe.version} · ${activeRecipe.canonical_sha256.slice(0, 12)}` : 'Not selected');
    renderReadinessFacts(activeRecipe);
    fact('selection', state.selectedTakeId ? `${state.selectedTakeId} (explicit)` : 'None');
    renderNativeTake();
    $('desk-download').hidden = !state.exportRecord;
    if (state.exportRecord) $('desk-download').href = `/exports/${encodeURIComponent(state.exportRecord.id)}/artifact`;
    $('desk-note').textContent = !state.projectId ? 'Select a saved project.'
      : state.status === 'loading' ? 'Loading production desk…'
      : state.status === 'error' ? 'Production desk data unavailable; advanced panels remain available.'
      : state.status || 'Choose recipe, scene, shot, performer, and permission.';
    controls();
  }
  function renderNativeTake() {
    const facts = $('desk-native-facts'), video = $('desk-comparison');
    if (!nativeSelected()) return;
    video.hidden = !state.comparisonUrl;
    if (state.comparisonUrl) {
      if (video.getAttribute('src') !== state.comparisonUrl) video.src = state.comparisonUrl;
    }
    facts.replaceChildren();
    const rows = state.nativeTake ? [
      ['Take', state.nativeTake.id], ['Output SHA-256', state.nativeTake.output.sha256],
      ['Frames', String(state.nativeTake.output.frame_count)],
      ['Runtime', 'Local FFmpeg worker'],
    ] : [['Take', 'Not created']];
    rows.forEach(([label, value]) => {
      const item = document.createElement('div');
      const term = document.createElement('dt'); term.textContent = label;
      const detail = document.createElement('dd'); detail.textContent = value;
      item.append(term, detail); facts.append(item);
    });
  }
  function renderReadinessFacts(activeRecipe) {
    if (!nativeSelected()) {
      fact('runtime', state.readiness ? `${state.readiness.ready ? 'Ready' : 'Blocked'} · dry-run · ${state.readiness.message || state.readiness.detail}` : 'Not checked');
      fact('source', 'Used by the recast operation preflight.');
      fact('cost', activeRecipe ? `${activeRecipe.cost.basis} ${activeRecipe.cost.uncertainty}` : 'Not checked');
      return;
    }
    const stale = Boolean(state.nativeReadiness && !nativeReady());
    fact('runtime', `${nativeReady() ? 'Ready' : stale ? 'Stale / refused' : 'Not checked'} · LOCAL FFMPEG · no model, provider, or GPU · ${state.nativeReadiness?.detail || 'Measured-source preflight required.'}`);
    const facts = state.nativeFacts;
    fact('source', facts ? `${facts.asset_id.slice(0, 12)} · ${facts.width}×${facts.height} · region ${regionValue().width}×${regionValue().height}` : 'Not measured');
    fact('cost', 'Local executable only · no external account or monetary charge.');
  }
  async function loadTimeline() {
    const scene = selectedScene();
    state.timeline = null; state.takes = [];
    if (!state.projectId || !scene || !$('desk-shot').value) { render(); return; }
    try {
      const base = `/api/projects/${encodeURIComponent(state.projectId)}/scene-revisions/${encodeURIComponent(scene.id)}`;
      state.timeline = await request(`${base}/timeline`);
      state.takes = await request(`${base}/takes?shot_id=${encodeURIComponent($('desk-shot').value)}`);
      state.selectedTakeId = selectedShotState()?.selected_take_id || null;
      state.candidateTakeId = latestTake()?.id || null;
      if (!state.nativeTake && state.candidateTakeId) {
        state.nativeTake = latestTake();
        state.comparisonUrl = `/api/projects/${encodeURIComponent(state.projectId)}/takes/`
          + `${encodeURIComponent(state.candidateTakeId)}/comparison`;
      }
    } catch (_) {
      state.status = 'Timeline unavailable; advanced panels remain available.';
    }
    render();
  }
  async function refreshQueue() {
    if (!state.projectId) return;
    try { state.queue = await request(`/api/projects/${encodeURIComponent(state.projectId)}/queue`); }
    catch (_) { state.queue = []; }
    render();
  }
  async function load(projectId) {
    const version = ++requestEpoch;
    if (state.projectId === projectId && state.scenes.length && state.status !== 'error') return;
    state.projectId = projectId || '';
    state.status = projectId ? 'loading' : 'idle';
    state.operation = null; state.recipe = null; state.readiness = null;
    state.queue = []; state.timeline = null; state.takes = [];
    state.selectedTakeId = null; state.candidateTakeId = null; state.exportRecord = null;
    state.nativeReadiness = null; state.nativeFacts = null; state.nativeTake = null;
    state.comparisonUrl = ''; state.reviewedTakeId = null; state.nativeRunning = false;
    render();
    if (!projectId) return;
    const base = `/api/projects/${encodeURIComponent(projectId)}`;
    const [recipes, scenes, characters, queue] = await Promise.all([
      request(`/api/recipes/v1?project_id=${encodeURIComponent(projectId)}`).catch(() => []),
      request(`${base}/scenes`).catch(() => []),
      request('/api/characters').catch(() => ({characters: []})),
      request(`${base}/queue`).catch(() => []),
    ]);
    if (version !== requestEpoch) return;
    state.recipes = recipes; state.scenes = scenes;
    state.characters = (characters.characters || []).filter((item) =>
      item.references?.some((reference) => reference.project_id === projectId));
    state.queue = queue;
    state.status = '';
    render();
    if (state.scenes.length) {
      $('desk-scene').value = state.scenes.at(-1).id;
      const shots = selectedScene()?.shots || [];
      if (shots.length) $('desk-shot').value = shots.find((item) => item.kind === 'render')?.id || shots[0].id;
      await loadTimeline();
    }
  }
  async function reload(projectId) {
    state.recipes = []; state.scenes = []; state.characters = []; state.queue = [];
    return load(projectId);
  }
  async function checkNativeReadiness() {
    const scene = selectedScene(), recipe = selectedRecipe();
    if (!scene || !recipe || !$('desk-shot').value) return;
    const region = regionValue();
    const query = new URLSearchParams({
      source_asset_id: $('desk-source').value,
      recipe_manifest_sha256: recipe.canonical_sha256,
      preset: $('desk-native-preset').value,
      x: String(region.x), y: String(region.y),
      width: String(region.width), height: String(region.height),
      rights_attested: String($('desk-rights').checked),
    });
    state.status = 'Checking measured local FFmpeg readiness…'; render();
    try {
      const payload = await request(
        `/api/projects/${encodeURIComponent(state.projectId)}/scene-revisions/`
        + `${encodeURIComponent(scene.id)}/shots/${encodeURIComponent($('desk-shot').value)}`
        + `/native-effect-readiness?${query}`,
      );
      state.nativeReadiness = {...payload, selection: nativeSelection()};
      if (payload.source_facts) state.nativeFacts = payload.source_facts;
      state.status = payload.ready
        ? `Ready: ${payload.detail} Region is bounded by measured ${payload.source_facts.width}×${payload.source_facts.height} geometry.`
        : `Readiness refused (${payload.code}): ${payload.detail}`;
    } catch (error) {
      state.nativeReadiness = null;
      state.status = `Readiness refused: ${error.message}`;
    }
    render();
  }
  function useMeasuredRegion() {
    const expected = state.nativeReadiness?.expected_region;
    if (!expected) return;
    $('desk-region-x').value = String(expected.x);
    $('desk-region-y').value = String(expected.y);
    $('desk-region-width').value = String(expected.width);
    $('desk-region-height').value = String(expected.height);
    state.status = 'Measured full-frame region selected. Run readiness again before execution.';
    render();
  }
  async function runNativeEffect() {
    if (!nativeReady()) return;
    const checked = state.nativeReadiness.selection, requestKey = `desk-native-${crypto.randomUUID()}`;
    state.nativeRunning = true;
    state.status = `Running local FFmpeg effect ${requestKey}…`; render();
    try {
      const payload = await request(`/api/projects/${encodeURIComponent(state.projectId)}/native-effects`, {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({
          source_asset_id: checked.source,
          source_sha256: state.nativeFacts.sha256,
          scene_revision_id: checked.scene,
          shot_id: checked.shot,
          preset: checked.preset,
          region: checked.region,
          manifest_sha256: checked.recipe,
          client_request_id: requestKey,
          rights_attested: checked.rights,
        }),
      });
      state.nativeTake = payload.take;
      state.candidateTakeId = payload.take.id;
      state.reviewedTakeId = null;
      state.comparisonUrl = `/api/projects/${encodeURIComponent(state.projectId)}/takes/`
        + `${encodeURIComponent(payload.take.id)}/comparison`;
      await loadTimeline();
      state.status = `Native FFmpeg effect completed as take ${payload.take.id}. Review the comparison before selection.`;
    } catch (error) {
      state.status = `Native effect refused: ${error.message}`;
    } finally {
      state.nativeRunning = false;
      render();
    }
  }
  async function bind() {
    const recipe = selectedRecipe(), scene = selectedScene(), character = selectedCharacter();
    if (!recipe || !scene || !character) return;
    state.status = 'Binding recipe operation…'; render();
    try {
      const payload = await request(`/api/projects/${encodeURIComponent(state.projectId)}/recipe-operations`, {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({
          recipe_id: recipe.recipe_id || recipe.id,
          recipe_version: recipe.version,
          recipe_manifest_sha256: recipe.canonical_sha256,
          scene_revision_id: scene.id,
          shot_id: $('desk-shot').value,
          character_version: [character.character.character_id, Number(character.character.version)],
          seed: Number($('desk-seed').value), rights_attested: true,
        }),
      });
      state.operation = payload.operation; state.recipe = payload.recipe;
      state.readiness = payload.readiness; state.queue = payload.queue;
      state.status = `Bound ${payload.recipe.name} ${payload.recipe.version} as ${payload.job_kind}.`;
    } catch (error) {
      state.operation = null; state.readiness = null; state.status = `Bind refused: ${error.message}`;
    }
    render();
  }
  async function waitForCandidate(attemptId) {
    const base = `/api/projects/${encodeURIComponent(state.projectId)}/scene-revisions/${encodeURIComponent(state.operation.scene_revision_id)}`;
    for (let index = 0; index < 160; index += 1) {
      await refreshQueue();
      state.takes = await request(`${base}/takes?shot_id=${encodeURIComponent(state.operation.shot_id)}`);
      const candidate = state.takes.find((item) => item.attempt_id === attemptId);
      if (candidate) {
        state.candidateTakeId = candidate.id;
        state.status = `Deterministic preview completed as take ${candidate.id}. No provider was contacted.`;
        render();
        return candidate;
      }
      await new Promise((resolve) => setTimeout(resolve, 250));
    }
    throw new Error('Deterministic preview did not finish in time.');
  }
  async function run(rerender = false) {
    if (!state.operation) return;
    const requestKey = `desk-${state.operation.fingerprint}-${crypto.randomUUID()}`;
    state.status = `Recording ${rerender ? 'fresh rerender' : 'deterministic preview'} ${requestKey}…`;
    state.candidateTakeId = null; render();
    try {
      const attempt = await request(`/api/projects/${encodeURIComponent(state.projectId)}/attempts`, {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({
          operation_id: state.operation.id, client_request_id: requestKey,
          mode: 'dry_run', challenger_of: null,
        }),
      });
      await waitForCandidate(attempt.id);
    } catch (error) {
      state.status = `Run refused: ${error.message}`;
      render();
    }
  }
  async function review() {
    const take = state.takes.find((item) => item.id === state.candidateTakeId);
    if (!take) return;
    try {
      await request(`/takes/${encodeURIComponent(take.id)}/reviews`, {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({verdict: 'keeper', note: $('desk-review-note').value.trim()}),
      });
      state.reviewedTakeId = take.id;
      state.status = `Keeper review appended to ${take.id}. Selection is still explicit.`;
    } catch (error) { state.status = `Review refused: ${error.message}`; }
    render();
  }
  async function select(takeId) {
    const scene = selectedScene(), shotState = selectedShotState();
    if (!takeId || !scene || !shotState) return;
    if (nativeSelected() && takeId !== state.reviewedTakeId) {
      state.status = 'Selection refused: append a keeper review for this native take first.';
      render();
      return;
    }
    try {
      await request(`/api/projects/${encodeURIComponent(state.projectId)}/scene-revisions/${encodeURIComponent(scene.id)}/shots/${encodeURIComponent($('desk-shot').value)}/selection`, {
        method: 'PUT', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({take_id: takeId, expected_revision: shotState.selection_revision}),
      });
      state.selectedTakeId = takeId;
      state.status = `Selected keeper ${takeId} explicitly.`;
      await loadTimeline();
    } catch (error) { state.status = `Selection refused: ${error.message}`; render(); }
  }
  async function exportFixed() {
    const scene = selectedScene(), shot = selectedShot(); const shotState = selectedShotState();
    if (!scene || !shot || !shotState?.selected_take_id) return;
    try {
      const revision = await request(`/api/projects/${encodeURIComponent(state.projectId)}/edit-revisions`, {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({
          scene_revision_id: scene.id,
          audio: 'source_edit_map',
          items: [{
            shot_id: shot.id, take_id: shotState.selected_take_id,
            source_range: shot.source_range, decoder_keep: null,
            timeline_range: {start: 0, end: shot.source_range.end - shot.source_range.start},
          }],
        }),
      });
      state.exportRecord = await request(`/edit-revisions/${encodeURIComponent(revision.id)}/exports`, {method: 'POST'});
      state.status = `Fixed export ${state.exportRecord.id} completed · SHA-256 ${state.exportRecord.sha256}.`;
    } catch (error) { state.status = `Export refused: ${error.message}`; }
    render();
  }
  window.ProductionDesk = {
    getState() { return {...state}; },
    render(projectId) { load(projectId); },
    reload(projectId) { return reload(projectId); },
  };
  document.addEventListener('change', async (event) => {
    const target = event.target;
    if (!target?.id) return;
    if (['desk-recipe', 'desk-scene', 'desk-shot', 'desk-source', 'desk-character',
      'desk-native-preset', 'desk-rights'].includes(target.id)) render();
    if (target.id === 'desk-scene') {
      const shots = selectedScene()?.shots || [];
      $('desk-shot').value = shots.find((item) => item.kind === 'render')?.id || shots[0]?.id || '';
      await loadTimeline();
    }
    if (target.id === 'desk-shot') await loadTimeline();
  });
  $('desk-seed').addEventListener('input', controls);
  for (const id of ['desk-region-x', 'desk-region-y', 'desk-region-width', 'desk-region-height']) {
    $(id).addEventListener('input', render);
  }
  $('desk-native-check').addEventListener('click', checkNativeReadiness);
  $('desk-region-full').addEventListener('click', useMeasuredRegion);
  $('desk-native-run').addEventListener('click', runNativeEffect);
  $('desk-bind').addEventListener('click', bind);
  $('desk-run').addEventListener('click', () => run(false));
  $('desk-rerender').addEventListener('click', () => run(true));
  $('desk-review-note').addEventListener('input', controls);
  $('desk-review').addEventListener('click', review);
  $('desk-select').addEventListener('click', () => select(state.candidateTakeId));
  $('desk-select-candidate').addEventListener('click', () => select(latestTake()?.id));
  $('desk-export').addEventListener('click', exportFixed);
  document.addEventListener('projects:selection-change', (event) => window.ProductionDesk.render(event.detail.projectId));
  const currentProject = window.ProjectsUI?.getState?.();
  if (currentProject?.projectId) window.ProductionDesk.render(currentProject.projectId);
})();
