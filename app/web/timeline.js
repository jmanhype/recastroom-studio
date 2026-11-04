/* SPDX-License-Identifier: MIT */
(() => {
  'use strict';

  const $ = (id) => document.getElementById(id);
  let snapshot = null;
  let requestEpoch = 0;
  let lastError = null;

  function selectedScene() {
    const state = window.M1UI?.getState?.() || {};
    const sceneId = $('m1-scene-select')?.value || '';
    return (state.scenes || []).find((scene) => scene.id === sceneId) || null;
  }

  function stateLabel(shot) {
    if (shot.kind === 'pass_through') return 'Pass-through';
    if (shot.state === 'needs_take') return 'Needs take';
    return shot.latest_review_verdict === 'keeper' ? 'Review ready' : 'Needs review';
  }

  function reviewState(shot) {
    if (shot.kind === 'pass_through') return 'pass_through';
    if (shot.state === 'needs_take') return 'needs_take';
    return shot.latest_review_verdict === 'keeper' ? 'review_ready' : 'needs_review';
  }

  function compactHash(value) {
    return value ? `${value.slice(0, 8)}…${value.slice(-6)}` : 'not selected';
  }

  function renderEmpty(message) {
    $('m1-timeline-facts').replaceChildren();
    $('m1-timeline-track').replaceChildren();
    $('m1-timeline-note').textContent = message;
  }

  function renderTimeline() {
    if (!snapshot) {
      renderEmpty(lastError || 'Select a confirmed scene to see every original shot.');
      return;
    }
    const facts = $('m1-timeline-facts');
    facts.replaceChildren();
    for (const [label, value] of [
      ['Source frames', String(snapshot.source_frame_count)],
      ['Timebase', `${snapshot.source_timebase.num}/${snapshot.source_timebase.den}`],
    ]) {
      const item = document.createElement('div');
      const term = document.createElement('dt');
      term.textContent = label;
      const detail = document.createElement('dd');
      detail.textContent = value;
      item.append(term, detail);
      facts.append(item);
    }

    const track = $('m1-timeline-track');
    track.replaceChildren();
    snapshot.shots.forEach((shot) => {
      const length = shot.source_range.end - shot.source_range.start;
      const item = document.createElement('article');
      item.className = 'timeline-shot';
      item.dataset.timelineShot = shot.shot_id;
      item.dataset.state = shot.state;
      item.dataset.reviewState = reviewState(shot);
      item.dataset.frameCount = String(length);
      item.style.flexGrow = String(length);
      item.style.flexBasis = '0px';
      item.setAttribute('role', 'listitem');
      item.setAttribute(
        'aria-label',
        `${shot.shot_id}, ${stateLabel(shot)}, frames ${shot.source_range.start} through `
        + `${shot.source_range.end}, ${shot.review_count} reviews`,
      );
      const heading = document.createElement('strong');
      heading.textContent = shot.shot_id;
      const state = document.createElement('span');
      state.textContent = stateLabel(shot);
      const detail = document.createElement('small');
      detail.textContent = `Frames ${shot.source_range.start}–${shot.source_range.end} · ${shot.candidate_count} candidates`
        + (shot.selected_take_id
          ? ` · latest review ${shot.latest_review_verdict || 'none'} · ${shot.review_count} reviews`
          : ' · no selected provenance');
      const provenance = document.createElement('code');
      provenance.className = 'timeline-provenance';
      provenance.textContent = shot.selected_take_id
        ? `out ${compactHash(shot.output_sha256)} · op ${compactHash(shot.operation_fingerprint)}`
        : 'out not selected · op not selected';
      const open = document.createElement('button');
      open.type = 'button';
      open.dataset.timelineOpen = shot.shot_id;
      open.textContent = shot.kind === 'render'
        ? `Open ${shot.shot_id} in prepare/review`
        : `Review pass-through ${shot.shot_id}`;
      open.addEventListener('click', () => openShot(shot.shot_id));
      item.append(heading, state, detail, provenance, open);
      track.append(item);
    });
    $('m1-timeline-note').textContent = lastError
      ? `Timeline shown from the last successful read: ${lastError}`
      : `Timeline provenance read complete for scene revision ${snapshot.scene_revision_id}. `
        + 'Navigation does not enqueue attempts. Provenance is production evidence, not rights verification.';
  }

  async function requestTimeline(scene) {
    const version = ++requestEpoch;
    const response = await fetch(
      `/api/projects/${encodeURIComponent(scene.project_id)}/scene-revisions/`
      + `${encodeURIComponent(scene.id)}/timeline/provenance`,
      {method: 'GET'},
    );
    const payload = await response.json();
    if (!response.ok) {
      throw new Error(payload?.detail || `Timeline request failed (${response.status}).`);
    }
    if (version !== requestEpoch) return null;
    return payload;
  }

  async function refresh() {
    const scene = selectedScene();
    if (!scene) {
      snapshot = null;
      lastError = null;
      renderEmpty('Select a confirmed scene to see every original shot.');
      return null;
    }
    try {
      const payload = await requestTimeline(scene);
      if (payload === null) return snapshot;
      snapshot = payload;
      lastError = null;
      renderTimeline();
      return snapshot;
    } catch (error) {
      lastError = error.message;
      renderTimeline();
      $('m1-timeline-note').textContent = `Timeline unavailable: ${error.message}`;
      return null;
    }
  }

  async function syncFromM1() {
    const scene = selectedScene();
    if (!scene) {
      snapshot = null;
      lastError = null;
      renderEmpty('Select a confirmed scene to see every original shot.');
      return null;
    }
    if (snapshot?.project_id === scene.project_id
        && snapshot?.scene_revision_id === scene.id) {
      renderTimeline();
      return snapshot;
    }
    return refresh();
  }

  function openShot(shotId) {
    const scene = selectedScene();
    const shot = snapshot?.shots.find((item) => item.shot_id === shotId);
    if (!scene || !shot) return false;
    const prepare = $('m1-shot-select');
    if (shot.kind === 'render'
        && Array.from(prepare.options).some((option) => option.value === shotId)) {
      prepare.value = shotId;
      prepare.dispatchEvent(new Event('change', {bubbles: true}));
    }
    const review = $('m1-review-shot');
    if (Array.from(review.options).some((option) => option.value === shotId)) {
      review.value = shotId;
      review.dispatchEvent(new Event('change', {bubbles: true}));
    }
    $('m1-timeline-note').textContent = shot.kind === 'render'
      ? `${shotId} is active in the existing prepare and review controls. No attempt was created.`
      : `${shotId} is a pass-through and is active in review only. No attempt was created.`;
    return true;
  }

  $('m1-timeline-refresh').addEventListener('click', () => { void refresh(); });
  $('m1-scene-select').addEventListener('change', () => { void refresh(); });
  document.addEventListener('projects:selection-change', () => { void syncFromM1(); });
  document.addEventListener('projects:prepared', () => { void syncFromM1(); });
  document.addEventListener('studio:reset', () => { void syncFromM1(); });
  new MutationObserver(() => { void syncFromM1(); }).observe(
    $('m1-scene-select'), {childList: true},
  );

  window.TimelineUI = Object.freeze({
    refresh,
    syncFromM1,
    openShot,
    getState: () => ({snapshot, lastError}),
  });
  void syncFromM1();
})();
