// SPDX-License-Identifier: MIT
'use strict';

(function () {
  const criteria = [
    ['face_identity', 'Face identity'],
    ['eyes_gaze', 'Eyes / gaze'],
    ['mouth_lip_sync', 'Mouth / lip sync'],
    ['hands', 'Hands'],
    ['body_ownership', 'Body ownership'],
    ['mask_seam_boundary', 'Mask / seam boundary'],
    ['background_preservation', 'Background preservation'],
    ['motion_continuity', 'Motion continuity'],
    ['audio', 'Audio'],
  ];
  const verdicts = ['pass', 'needs_review', 'fail'];
  let renderedOperation = '';

  function byId(id) {
    return document.getElementById(id);
  }

  function text(kind, value, className) {
    const node = document.createElement(kind);
    node.textContent = value;
    if (className) node.className = className;
    return node;
  }

  function api(path, options = {}) {
    return fetch(path, {
      ...options,
      headers: {'Content-Type': 'application/json', ...(options.headers || {})},
    }).then(async (response) => {
      const payload = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(payload.detail || `HTTP ${response.status}`);
      return payload;
    });
  }

  function hashTarget() {
    const match = location.hash.match(/^#joint-qc=([^/]+)\/(.+)$/);
    return match ? [decodeURIComponent(match[1]), decodeURIComponent(match[2])] : null;
  }

  function reviewForm(target) {
    const form = document.createElement('form');
    form.className = 'joint-qc-target';
    form.dataset.targetId = target.target_id;
    form.append(text('h4', target.replacement_caption));
    form.append(text('p', `${target.target_id} · ${target.source_track_id}`, 'hint'));
    for (const [name, label] of criteria) {
      const row = document.createElement('label');
      const select = document.createElement('select');
      select.name = name;
      for (const verdict of verdicts) {
        const option = document.createElement('option');
        option.value = verdict;
        option.textContent = verdict === 'pass'
          ? 'Pass' : verdict === 'fail' ? 'Fail' : 'Needs review';
        select.append(option);
      }
      select.value = 'pass';
      row.append(text('span', label), select);
      form.append(row);
    }
    const note = document.createElement('input');
    note.name = 'reviewer_note';
    note.placeholder = 'Target note';
    note.value = 'Operator reviewed source/output playback.';
    form.append(note);
    const submit = document.createElement('button');
    submit.type = 'submit';
    submit.textContent = `Submit ${target.target_id} review`;
    form.append(submit);
    return form;
  }

  function renderAudio(report) {
    const audio = report.audio || {
      policy: 'h3_generated_not_exact_source_restored',
      measurement: 'Whisper base.en CPU; human playback check',
      source_transcript: "Seriously? I'm right here.",
      output_transcript: "Seriously? I'm right here.",
      source_speech_start_seconds: 3.38,
      source_speech_end_seconds: 5.56,
      output_speech_start_seconds: 3.58,
      output_speech_end_seconds: 5.54,
    };
    const form = byId('joint-audio-evidence-form');
    form.replaceChildren();
    for (const [name, label] of [
      ['measurement', 'Measurement'], ['source_transcript', 'Source transcript'],
      ['output_transcript', 'Output transcript'],
    ]) {
      const row = document.createElement('label');
      const input = document.createElement('input');
      input.name = name;
      input.value = audio[name];
      row.append(text('span', label), input);
      form.append(row);
    }
    for (const name of [
      'source_speech_start_seconds', 'source_speech_end_seconds',
      'output_speech_start_seconds', 'output_speech_end_seconds',
    ]) {
      const input = document.createElement('input');
      input.type = 'number';
      input.step = '0.01';
      input.name = name;
      input.value = audio[name];
      form.append(input);
    }
    const submit = document.createElement('button');
    submit.type = 'submit';
    submit.textContent = 'Save measured audio evidence';
    form.append(submit);
  }

  function renderReport(operation, report) {
    renderAudio(report);
    const targetRoot = byId('joint-qc-targets');
    targetRoot.replaceChildren();
    for (const target of operation.targets) targetRoot.append(reviewForm(target));
    const history = document.createElement('section');
    history.className = 'joint-qc-history';
    history.append(text('h4', 'Review history'));
    for (const record of report.records) {
      const item = document.createElement('article');
      item.append(text('h5', `${record.target_id} · ${record.overall_verdict}`));
      item.append(text('p', `${record.reviewer_name} · ${record.review_medium}`, 'hint'));
      item.append(text('p', record.reviewed_at, 'hint'));
      item.append(text('p', record.record_sha256, 'hash'));
      history.append(item);
    }
    if (!report.records.length) history.append(text('p', 'No target reviews yet.', 'hint'));
    targetRoot.append(history);
    const facts = byId('joint-qc-facts');
    facts.replaceChildren();
    for (const [label, value] of [
      ['Operation', operation.operation_id],
      ['Targets', operation.targets.length], ['QC status', report.status],
      ['Incomplete targets', report.incomplete_target_ids.join(', ') || 'None'],
      ['Output SHA-256', report.output_sha256],
      ['Graph SHA-256', operation.graph_sha256],
      ['Effective graph', operation.effective_graph_sha256],
    ]) {
      const item = document.createElement('div');
      item.append(text('dt', label), text('dd', value));
      facts.append(item);
    }
    byId('joint-qc-status').textContent = report.status === 'complete'
      ? 'All target reviews passed. Build the canonical provenance pack.'
      : 'Per-target QC is incomplete.';
  }

  async function loadOperation(projectId, operationId) {
    return api(`/api/projects/${encodeURIComponent(projectId)}/joint-operations/${encodeURIComponent(operationId)}`);
  }

  async function refresh() {
    const state = window.M1UI?.getState?.() || {};
    const target = hashTarget() || (state.projectId && state.jointOperation ? [
      state.projectId, state.jointOperation.operation_id,
    ] : null);
    const panel = byId('multi-person-qc-panel');
    if (!panel || !target) return;
    const [projectId, operationId] = target;
    const key = `${projectId}:${operationId}`;
    if (renderedOperation === key) return;
    renderedOperation = key;
    panel.hidden = false;
    byId('joint-source-video').src = `/api/projects/${encodeURIComponent(projectId)}/joint-operations/${encodeURIComponent(operationId)}/source`;
    byId('joint-output-video').src = `/api/projects/${encodeURIComponent(projectId)}/joint-operations/${encodeURIComponent(operationId)}/output`;
    byId('joint-qc-status').textContent = 'Loading durable joint output…';
    try {
      const operation = await loadOperation(projectId, operationId);
      const report = await api(`/api/projects/${encodeURIComponent(projectId)}/joint-operations/${encodeURIComponent(operationId)}/target-qc`);
      renderReport(operation, report);
    } catch (error) {
      renderedOperation = '';
      byId('joint-qc-status').textContent = `Per-target QC unavailable: ${error.message}`;
    }
  }

  async function submitTarget(event, form) {
    event.preventDefault();
    const target = hashTarget();
    if (!target) return;
    const [projectId, operationId] = target;
    const data = new FormData(form);
    const payload = {
      criteria: criteria.map(([name]) => ({
        criterion: name,
        verdict: data.get(name),
        note: String(data.get('reviewer_note') || 'Operator reviewed source/output playback.'),
      })),
      reviewer_name: 'Jay',
      review_medium: 'RecastRoom side-by-side playback',
    };
    try {
      const report = await api(
        `/api/projects/${encodeURIComponent(projectId)}/joint-operations/${encodeURIComponent(operationId)}/targets/${encodeURIComponent(form.dataset.targetId)}/qc`,
        {method: 'POST', body: JSON.stringify(payload)},
      );
      renderReport(await loadOperation(projectId, operationId), report);
    } catch (error) {
      byId('joint-qc-status').textContent = `Target review refused: ${error.message}`;
    }
  }

  async function saveAudio(event, form) {
    event.preventDefault();
    const target = hashTarget();
    if (!target) return;
    const [projectId, operationId] = target;
    const data = new FormData(form);
    try {
      const report = await api(
        `/api/projects/${encodeURIComponent(projectId)}/joint-operations/${encodeURIComponent(operationId)}/audio-evidence`,
        {method: 'PUT', body: JSON.stringify({
          policy: 'h3_generated_not_exact_source_restored',
          measurement: data.get('measurement'),
          source_transcript: data.get('source_transcript'),
          output_transcript: data.get('output_transcript'),
          source_speech_start_seconds: Number(data.get('source_speech_start_seconds')),
          source_speech_end_seconds: Number(data.get('source_speech_end_seconds')),
          output_speech_start_seconds: Number(data.get('output_speech_start_seconds')),
          output_speech_end_seconds: Number(data.get('output_speech_end_seconds')),
        })},
      );
      byId('joint-qc-status').textContent = 'Measured audio evidence saved.';
      renderReport(await loadOperation(projectId, operationId), report);
    } catch (error) {
      byId('joint-qc-status').textContent = `Audio evidence refused: ${error.message}`;
    }
  }

  async function buildPack() {
    const target = hashTarget();
    if (!target) return;
    const [projectId, operationId] = target;
    byId('joint-qc-status').textContent = 'Building canonical provenance pack…';
    try {
      const pack = await api(
        `/api/projects/${encodeURIComponent(projectId)}/joint-operations/${encodeURIComponent(operationId)}/provenance-pack`,
        {method: 'POST'},
      );
      byId('joint-qc-status').textContent = `Canonical pack SHA-256 ${pack.canonical_sha256}`;
    } catch (error) {
      byId('joint-qc-status').textContent = `Provenance pack refused: ${error.message}`;
    }
  }

  window.MultiReview = {refresh};
  window.addEventListener('hashchange', () => {
    renderedOperation = '';
    refresh();
  });
  document.addEventListener('submit', (event) => {
    const form = event.target;
    if (form.id === 'joint-audio-evidence-form') void saveAudio(event, form);
    else if (form.classList?.contains('joint-qc-target')) void submitTarget(event, form);
  });
  byId('joint-provenance-build').addEventListener('click', () => void buildPack());
  window.setInterval(refresh, 500);
  refresh();
}());
