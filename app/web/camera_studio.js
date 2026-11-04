/* SPDX-License-Identifier: MIT */
(() => {
  'use strict';
  const $ = (id) => document.getElementById(id);
  const state = {
    projectId: '', scenes: [], facts: null, timeline: null, takes: [],
    candidateTakeId: '', reviewedTakeId: '', exportRecord: null,
    previewUrl: '', comparisonUrl: '', running: false,
  };
  async function request(path, options = {}) {
    const response = await fetch(path, options);
    let payload = null;
    try { payload = await response.json(); } catch (_) { payload = null; }
    if (!response.ok) throw new Error(payload?.detail || `Request failed (${response.status})`);
    return payload;
  }
  const scene = () => state.scenes.find((item) => item.id === $('camera-scene').value) || null;
  const shot = () => scene()?.shots?.find((item) => item.id === $('camera-shot').value) || null;
  const shotState = () => state.timeline?.shots?.find((item) => item.shot_id === $('camera-shot').value) || null;
  const currentTake = () => state.takes.find((item) => item.id === state.candidateTakeId) || null;
  function viewport() {
    return {
      x: Number($('camera-x').value), y: Number($('camera-y').value),
      width: Number($('camera-width').value), height: Number($('camera-height').value),
      output_width: Number($('camera-output-width').value),
      output_height: Number($('camera-output-height').value),
    };
  }
  function validGeometry() {
    const value = viewport(); const facts = state.facts;
    const integers = Object.values(value).every((item) => Number.isInteger(item) && item >= 0);
    return Boolean(facts) && integers && value.width % 2 === 0 && value.height % 2 === 0
      && value.output_width % 2 === 0 && value.output_height % 2 === 0
      && value.x + value.width <= facts.width && value.y + value.height <= facts.height;
  }
  function payload(extra = {}) {
    const current = scene(); return {
      source_asset_id: current.source.asset_id, source_sha256: current.source.sha256,
      scene_revision_id: current.id, shot_id: shot().id, viewport: viewport(),
      rights_attested: $('camera-rights').checked, ...extra,
    };
  }
  function rows(target, values) {
    target.replaceChildren(...values.map(([label, value]) => {
      const row = document.createElement('div'); const term = document.createElement('dt');
      const detail = document.createElement('dd'); term.textContent = label;
      detail.textContent = value; row.append(term, detail); return row;
    }));
  }
  function syncVideo(id, url) {
    $(id).hidden = !url;
    if (url && $(id).src !== url) $(id).src = url;
  }
  function cameraControls(take, selected, inScope) {
    const reviewed = Boolean(take && take.id === state.reviewedTakeId);
    $('camera-preview').disabled = !inScope || state.running;
    $('camera-submit').disabled = !inScope || !validGeometry()
      || !$('camera-rights').checked || state.running;
    $('camera-review').disabled = !inScope || !take || !$('camera-review-note').value.trim();
    $('camera-select').disabled = !inScope || !take || !reviewed;
    $('camera-export').disabled = !selected || Boolean(state.exportRecord);
    $('camera-download').hidden = !state.exportRecord;
    if (state.exportRecord) {
      $('camera-download').href = `/exports/${encodeURIComponent(state.exportRecord.id)}/artifact`;
    }
  }
  function factRows() {
    return [
      ['Runtime', 'native_camera_transform · local_ffmpeg · NOT 3D novel-view'],
      ['Measured source', state.facts ? `${state.facts.width}×${state.facts.height} · ${state.facts.frame_count} frames` : 'Not measured'],
      ['Selection', shotState()?.selected_take_id ? `${shotState().selected_take_id} (revision ${shotState().selection_revision})` : 'None'],
      ['Timeline state', shotState()?.state || 'Unavailable'],
    ];
  }
  function takeRows(take, selected, reviewed) {
    return [
      ['Candidate take', take?.id || 'None'],
      ['Output SHA-256', take?.output?.sha256 || 'Not created'],
      ['Keeper review', reviewed || selected === take?.id ? 'Explicit keeper' : 'Required'],
      ['Fixed export', state.exportRecord?.sha256 || 'Not created'],
    ];
  }
  function render() {
    const take = currentTake(); const selected = shotState()?.selected_take_id || '';
    const inScope = Boolean(scene() && shot() && state.facts);
    const reviewed = Boolean(take && take.id === state.reviewedTakeId);
    syncVideo('camera-preview-video', state.previewUrl);
    syncVideo('camera-comparison-video', state.comparisonUrl);
    cameraControls(take, selected, inScope);
    rows($('camera-facts'), factRows());
    rows($('camera-take-facts'), takeRows(take, selected, reviewed));
  }
  function note(message) { $('camera-status').textContent = message; render(); }
  async function loadScope() {
    const project = $('camera-project').value; const current = scene();
    state.projectId = project; state.facts = null; state.timeline = null;
    state.takes = []; state.candidateTakeId = ''; state.reviewedTakeId = '';
    state.comparisonUrl = ''; state.exportRecord = null;
    if (!project || !current || !shot()) { note('Camera scope is unavailable; edit/export/download refused.'); return; }
    const base = `/api/projects/${encodeURIComponent(project)}/scene-revisions/${encodeURIComponent(current.id)}`;
    try {
      [state.facts, state.timeline, state.takes] = await Promise.all([
        request(`${base}/shots/${encodeURIComponent(shot().id)}/native-camera`),
        request(`${base}/timeline`), request(`${base}/takes?shot_id=${encodeURIComponent(shot().id)}`),
      ]);
      state.candidateTakeId = state.takes.at(-1)?.id || '';
      if (state.candidateTakeId) state.comparisonUrl = `/api/projects/${encodeURIComponent(project)}/takes/${encodeURIComponent(state.candidateTakeId)}/comparison`;
      const selected = shotState()?.selected_take_id;
      state.reviewedTakeId = selected && state.takes.some((item) => item.id === selected) ? selected : '';
      note(state.candidateTakeId ? `Measured camera facts and comparison loaded for ${shot().id}.` : 'No camera take in this scope; selection/edit/export/download refused.');
    } catch (error) { note(`Camera facts refused: ${error.message}`); }
  }
  async function loadScenes() {
    try {
      state.scenes = await request(`/api/projects/${encodeURIComponent($('camera-project').value)}/scenes`);
      $('camera-scene').replaceChildren(...state.scenes.map((item) => new Option(`${item.id} · revision ${item.revision}`, item.id)));
      if (state.scenes.length) {
        $('camera-scene').value = state.scenes.at(-1).id;
        const shots = scene()?.shots || [];
        $('camera-shot').replaceChildren(...shots.map((item) => new Option(`${item.id} · ${item.kind}`, item.id)));
        $('camera-shot').value = shots.find((item) => item.kind === 'render')?.id || shots[0]?.id || '';
      }
      await loadScope();
    } catch (error) { state.scenes = []; note(`Scenes refused: ${error.message}`); render(); }
  }
  async function loadProjects(projectId = '') {
    try {
      const payload = await request('/api/projects');
      $('camera-project').replaceChildren(...payload.projects.map((item) => new Option(item.name, item.project_id)));
      $('camera-project').value = projectId || payload.projects.at(-1)?.project_id || '';
      await loadScenes();
    } catch (error) { note(`Projects refused: ${error.message}`); }
  }
  async function preview() {
    if (!state.facts) { note('Camera facts are unavailable; preview refused.'); return; }
    if (!$('camera-rights').checked) { note('Preview refused: explicit source permission is required.'); return; }
    if (!validGeometry()) { note('Preview refused: viewport geometry is invalid for the measured source.'); return; }
    state.running = true; note('Rendering local preview…'); render();
    try {
      const response = await fetch(`/api/projects/${encodeURIComponent(state.projectId)}/scene-revisions/${encodeURIComponent(scene().id)}/shots/${encodeURIComponent(shot().id)}/native-camera/preview`, {
        method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(payload()),
      });
      if (!response.ok) throw new Error(`Request failed (${response.status})`);
      if (state.previewUrl) URL.revokeObjectURL(state.previewUrl);
      state.previewUrl = URL.createObjectURL(await response.blob());
      note('Preview completed locally. Review it before submitting a durable transform.');
    } catch (error) { note(`Preview refused: ${error.message}`); }
    state.running = false; render();
  }
  async function submit() {
    if (!validGeometry() || !$('camera-rights').checked) { note('Transform refused: geometry or permission is invalid.'); return; }
    state.running = true; note('Submitting durable native camera transform…'); render();
    try {
      const result = await request(`/api/projects/${encodeURIComponent(state.projectId)}/native-cameras`, {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify(payload({client_request_id: `camera-${crypto.randomUUID()}`})),
      });
      state.candidateTakeId = result.take.id; state.reviewedTakeId = '';
      state.takes = [...state.takes, result.take];
      state.timeline = await request(`/api/projects/${encodeURIComponent(state.projectId)}/scene-revisions/${encodeURIComponent(scene().id)}/timeline`);
      state.comparisonUrl = `/api/projects/${encodeURIComponent(state.projectId)}/takes/${encodeURIComponent(result.take.id)}/comparison`;
      note(`Transform completed as ${result.take.id}. Compare, review, then explicitly select.`);
    } catch (error) { note(`Transform refused: ${error.message}`); }
    state.running = false; render();
  }
  async function review() {
    const take = currentTake(); if (!take) { note('Review refused: no camera take.'); return; }
    try {
      await request(`/takes/${encodeURIComponent(take.id)}/reviews`, {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({verdict: 'keeper', note: $('camera-review-note').value.trim()}),
      });
      state.reviewedTakeId = take.id; note(`Keeper review appended to ${take.id}.`);
    } catch (error) { note(`Review refused: ${error.message}`); }
    render();
  }
  async function select(takeId = state.candidateTakeId, expectedRevision = shotState()?.selection_revision ?? 0) {
    if (!takeId) { note('Selection refused: camera take is missing.'); return; }
    if (!state.facts || takeId !== state.candidateTakeId) { note('Selection refused: take scope does not match the active camera shot.'); return; }
    try {
      const record = await request(`/api/projects/${encodeURIComponent(state.projectId)}/scene-revisions/${encodeURIComponent(scene().id)}/shots/${encodeURIComponent(shot().id)}/selection`, {
        method: 'PUT', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({take_id: takeId, expected_revision: expectedRevision}),
      });
      state.timeline = await request(`/api/projects/${encodeURIComponent(state.projectId)}/scene-revisions/${encodeURIComponent(scene().id)}/timeline`);
      note(`Selected keeper ${takeId} explicitly at revision ${record.revision}.`);
    } catch (error) { note(`Selection refused: ${error.message}`); }
    render();
  }
  async function exportFixed() {
    const current = scene(); const active = shot(); const selected = shotState()?.selected_take_id;
    if (!current || !active || !selected) { note('Export refused: no explicitly selected camera keeper.'); return; }
    try {
      const revision = await request(`/api/projects/${encodeURIComponent(state.projectId)}/edit-revisions`, {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({scene_revision_id: current.id, audio: 'source_edit_map', items: [{
          shot_id: active.id, take_id: selected, source_range: active.source_range,
          decoder_keep: null, timeline_range: {start: 0, end: active.source_range.end - active.source_range.start},
        }]}),
      });
      state.exportRecord = await request(`/edit-revisions/${encodeURIComponent(revision.id)}/exports`, {method: 'POST'});
      note(`Fixed export ${state.exportRecord.id} completed · SHA-256 ${state.exportRecord.sha256}.`);
    } catch (error) { note(`Export refused: ${error.message}`); }
    render();
  }
  $('camera-project').addEventListener('change', loadScenes);
  $('camera-scene').addEventListener('change', async () => {
    const shots = scene()?.shots || [];
    $('camera-shot').replaceChildren(...shots.map((item) => new Option(`${item.id} · ${item.kind}`, item.id)));
    $('camera-shot').value = shots.find((item) => item.kind === 'render')?.id || shots[0]?.id || '';
    await loadScope();
  });
  $('camera-shot').addEventListener('change', loadScope);
  for (const id of ['camera-x', 'camera-y', 'camera-width', 'camera-height', 'camera-output-width', 'camera-output-height', 'camera-rights']) $(id).addEventListener('input', render);
  $('camera-review-note').addEventListener('input', render);
  $('camera-preview').addEventListener('click', preview);
  $('camera-submit').addEventListener('click', submit);
  $('camera-review').addEventListener('click', review);
  $('camera-select').addEventListener('click', () => select());
  $('camera-export').addEventListener('click', exportFixed);
  window.CameraStudio = Object.freeze({getState: () => ({...state}), load: loadProjects, select});
  void loadProjects();
})();
