const $ = (id) => document.getElementById(id);
const state = {project: null, projects: [], provider: false, poppler: false, busy: false};
const sourceView = {id: null, page: 1, region: null, serial: 0, url: null};
const unitMM = {mm: 1, cm: 10, m: 1000, in: 25.4};
const statuses = {
  created: 'Drawings saved', running: 'In progress', awaiting_input: 'Needs clarification',
  awaiting_review: 'Ready for review', awaiting_interpretation: 'Needs interpretation',
  completed: 'Completed', failed: 'Generation failed', unsupported: 'Unsupported',
  budget_exhausted: 'Budget exhausted',
};
const names = {
  step: 'STEP', stl: 'STL', glb: 'GLB', cadquery_script: 'CadQuery Python',
  validation_report: 'Validation report', model_spec: 'Model specification', dxf: 'DXF section',
};
const formatNumber = (value) => Number(value.toPrecision(10)).toString();
const pretty = (value) => value.replaceAll('_', ' ');
const purl = (id) => `/api/projects/${encodeURIComponent(id)}`;
const sourced = (p, s, action) => `${purl(p.id)}/sources/${encodeURIComponent(s.id)}/${action}`;
const artifact = (p, a, action) => `${purl(p.id)}/artifacts/${encodeURIComponent(a.id)}/${action}`;

function node(tag, text, className) {
  const out = document.createElement(tag);
  if (text != null) out.textContent = text;
  if (className) out.className = className;
  return out;
}

function button(text, className = 'secondary', handler = null, type = 'button') {
  const out = node('button', text, className);
  out.type = type;
  if (handler) out.addEventListener('click', handler);
  return out;
}

function anchor(text, href) {
  const out = node('a', text);
  out.href = href;
  return out;
}

function jumpLink(text, id) {
  const link = anchor(text, `#${id}`);
  link.addEventListener('click', (event) => {
    event.preventDefault();
    $(id).focus({preventScroll: true});
    $(id).scrollIntoView({block: 'start'});
  });
  return link;
}

function label(text, field) {
  const out = node('label', text);
  out.htmlFor = field.id;
  return out;
}

function announce(message = '', error = false) {
  const n = $('notice');
  n.textContent = message;
  n.hidden = !message;
  n.classList.toggle('error', error);
}

async function request(url, body) {
  const options = body === undefined ? {} : {
    method: 'POST', headers: {'Content-Type': 'application/json', 'X-CAD-Workbench': '1'},
    body: JSON.stringify(body),
  };
  const response = await fetch(url, options);
  const data = await response.json();
  if (!response.ok) {
    const error = new Error(data.error || 'The workbench could not complete this request.');
    error.projectId = data.project_id;
    throw error;
  }
  return data;
}

function renderProjects() {
  const list = $('projects');
  list.replaceChildren();
  $('provider-status').textContent = state.provider ? 'OpenAI configured' : 'OpenAI not configured';
  if (!state.projects.length) list.append(node('p', 'No drawing projects yet.', 'micro'));
  for (const p of state.projects) {
    const item = button('', 'project-link', () => selectProject(p.id));
    item.append(node('strong', p.title), node('span', statuses[p.status] || p.status));
    item.title = p.title;
    if (p.id === state.project?.id) item.setAttribute('aria-current', 'true');
    list.append(item);
  }
}

async function refreshProjects() {
  const response = await request('/api/projects');
  state.projects = response.projects;
  state.provider = response.provider_enabled;
  state.poppler = response.pdf_preview;
  renderProjects();
}

function projectHash() {
  return /^#project-([a-f0-9]{32})$/.exec(location.hash)?.[1];
}

function selectView(p, updateHistory = true) {
  if (p?.id !== state.project?.id) {
    sourceView.id = null;
    sourceView.page = 1;
    sourceView.region = null;
  }
  state.project = p;
  if (updateHistory && projectHash() !== p?.id) {
    history.pushState(null, '', p ? `/#project-${p.id}` : '/');
  }
  $('welcome').hidden = Boolean(p);
  $('workbench').hidden = !p;
  if (p) renderProject(p);
  else {
    $('result').replaceChildren();
    clearSourceImage();
  }
  renderProjects();
}

let selection = 0;
async function selectProject(id, updateHistory = true) {
  if (state.busy) return;
  const currentSelection = ++selection;
  announce();
  try {
    const p = id ? await request(purl(id)) : null;
    if (currentSelection === selection && !state.busy) selectView(p, updateHistory);
  } catch (error) {
    if (currentSelection === selection && !state.busy) announce(error.message, true);
  }
}

async function operate(message, operation, {hideResult = false} = {}) {
  if (state.busy) return;
  const matchingProject = state.project?.id;
  ++selection;
  state.busy = true;
  $('main').setAttribute('aria-busy', 'true');
  document.querySelectorAll('button, input, select, textarea').forEach((el) => {
    if (!el.disabled) { el.dataset.paused = ''; el.disabled = true; }
  });
  if (hideResult) {
    $('result').replaceChildren(node('p', 'Checking the correction against the current design…', 'viewer-empty'));
  }
  announce(message);
  try {
    const p = await operation();
    selectView(p);
    announce();
    await refreshProjects();
  } catch (error) {
    const id = error.projectId || matchingProject;
    if (id) {
      try { selectView(await request(purl(id))); } catch { /* Keep the original error. */ }
    }
    try { await refreshProjects(); } catch { /* Keep the original error. */ }
    announce(error.message, true);
  } finally {
    state.busy = false;
    $('main').removeAttribute('aria-busy');
    document.querySelectorAll('[data-paused]').forEach((el) => {
      el.disabled = false;
      delete el.dataset.paused;
    });
  }
}

const post = (p, action, message, data, options) => operate(
  message, () => request(`${purl(p.id)}/${action}`, data), options,
);

function measurement(p, key) { return p.measurements.find((m) => m.key === key); }

function clearSourceImage() {
  ++sourceView.serial;
  if (sourceView.url) URL.revokeObjectURL(sourceView.url);
  sourceView.url = null;
  $('source-stage').replaceChildren();
}

async function renderSource(p) {
  clearSourceImage();
  const serial = sourceView.serial;
  const controls = $('source-controls');
  const stage = $('source-stage');
  const meta = $('source-meta');
  controls.replaceChildren();
  meta.textContent = '';
  const source = p.sources.find((s) => s.id === sourceView.id) || p.sources[0];
  if (!source) {
    stage.append(node('p', 'No source sheets.', 'micro'));
    return;
  }
  sourceView.id = source.id;
  const select = node('select');
  select.setAttribute('aria-label', 'Source sheet');
  for (const [index, s] of p.sources.entries()) select.add(new Option(`${index + 1} · ${s.name}`, s.id));
  select.value = source.id;
  select.addEventListener('change', () => {
    sourceView.id = select.value;
    sourceView.page = 1;
    sourceView.region = null;
    renderSource(p);
  });
  controls.append(select, anchor('Download original', sourced(p, source, 'original')));
  const pdf = source.media_type === 'application/pdf';
  const baseMeta = `${source.id} · ${(source.size_bytes / 1024).toFixed(1)} KiB`;
  meta.textContent = baseMeta;
  if (!(source.media_type.startsWith('image/') || (pdf && state.poppler))) {
    stage.append(node('p', pdf ? 'Install Poppler to preview PDF pages here.' : 'Preview unavailable.', 'micro'));
    return;
  }
  let pageInput;
  if (pdf) {
    pageInput = node('input');
    pageInput.id = 'source-page';
    pageInput.type = 'number';
    pageInput.min = '1';
    pageInput.max = '999999999';
    pageInput.step = '1';
    pageInput.value = sourceView.page;
    pageInput.addEventListener('change', () => {
      if (pageInput.reportValidity() && pageInput.value) {
        sourceView.page = pageInput.valueAsNumber;
        sourceView.region = null;
        renderSource(p);
      }
    });
    controls.append(label('Page', pageInput), pageInput);
  }
  const page = pdf ? sourceView.page : 1;
  const href = sourced(p, source, pdf ? `preview/${page}` : 'preview');
  stage.append(node('p', 'Loading drawing…', 'micro'));
  const image = node('img');
  image.alt = `${source.name}${pdf ? `, page ${page}` : ''}`;
  const wrap = node('div', null, 'source-image');
  wrap.append(image);
  const fail = (text) => {
    if (serial === sourceView.serial) stage.replaceChildren(node('p', text, 'micro'));
  };
  image.addEventListener('error', () => fail('Drawing preview unavailable. Try the original download.'));
  image.addEventListener('load', () => {
    if (serial !== sourceView.serial) return;
    if (sourceView.region) {
      const [x, y, w, h] = sourceView.region;
      const marker = node('span', null, 'evidence-marker');
      for (const [key, value] of Object.entries({left: x, top: y, width: w, height: h})) {
        marker.style[key] = `${value * 100}%`;
      }
      wrap.append(marker);
    }
    stage.replaceChildren(wrap);
  });
  if (!pdf) { image.src = href; return; }
  try {
    const response = await fetch(href);
    if (!response.ok) throw new Error((await response.json()).error);
    const png = await response.blob();
    if (serial !== sourceView.serial) return;
    const pages = response.headers.get('X-PDF-Pages');
    pageInput.max = pages || '999999999';
    meta.textContent = `${baseMeta} · Page ${page} of ${pages}`;
    sourceView.url = URL.createObjectURL(png);
    image.src = sourceView.url;
  } catch (error) { fail(error.message); }
}

function addEvidence(target, p, items) {
  for (const e of items) {
    const link = button(`${e.source_id} · page ${e.page}${e.region ? ' · marked region' : ''}`, 'evidence-link', () => {
      sourceView.id = e.source_id;
      sourceView.page = e.page;
      sourceView.region = e.region;
      renderSource(p);
      $('source-title').scrollIntoView({block: 'nearest'});
    });
    const line = node('p', null, 'micro');
    line.append(link);
    if (e.note) line.append(node('span', e.note));
    target.append(line);
  }
}

function dimensionFields(id, m) {
  const unit = node('select');
  unit.id = `${id}-unit`;
  for (const u of Object.keys(unitMM)) unit.add(new Option(u, u));
  unit.value = m.unit;
  const number = node('input');
  number.type = 'number';
  number.step = 'any';
  number.required = true;
  number.inputMode = 'decimal';
  number.id = id;
  const valueLabel = label(`Value (${m.unit})`, number);
  if (m.value != null) number.value = m.value;
  function updateUnit() {
    valueLabel.textContent = `Value (${unit.value})`;
    number.min = m.minimum == null ? '' : m.minimum * unitMM[m.unit] / unitMM[unit.value];
    number.max = m.maximum == null ? '' : m.maximum * unitMM[m.unit] / unitMM[unit.value];
  }
  updateUnit();
  let prior = unit.value;
  unit.addEventListener('change', () => {
    if (Number.isFinite(number.valueAsNumber)) {
      number.value = formatNumber(number.valueAsNumber * unitMM[prior] / unitMM[unit.value]);
    }
    prior = unit.value;
    updateUnit();
  });
  const controls = node('div', null, 'controls');
  const first = node('div');
  const second = node('div');
  first.append(valueLabel, number);
  second.append(label('Unit', unit), unit);
  controls.append(first, second);
  return {controls, number, unit};
}

function consentField(form, id) {
  const check = node('input');
  check.type = 'checkbox';
  check.id = id;
  check.required = true;
  const caption = label('', check);
  caption.className = 'consent';
  caption.append(check, node('span', 'I agree to send the saved drawings and CAD request to OpenAI for interpretation.'));
  form.append(caption);
  return check;
}

function questionForm(p, q) {
  const form = node('form', null, 'question-form');
  form.append(node('h3', q.prompt));
  addEvidence(form, p, q.evidence);
  if (q.intent_target) {
    const select = node('select');
    select.id = `choice-${q.id}`;
    select.required = true;
    select.add(new Option('Select a choice…', ''));
    for (const value of q.choices) select.add(new Option(pretty(value), value));
    form.append(label('Intent choice', select), select);
    const needsProvider = p.mode === 'provider' && !p.proposal?.design && p.questions.length === 1;
    const consent = needsProvider ? consentField(form, `consent-${q.id}`) : null;
    const submit = button('Submit choice', 'primary', null, 'submit');
    submit.disabled = needsProvider && !state.provider;
    if (submit.disabled) form.append(node('p', 'OpenAI is not configured. Configure it and refresh before continuing.', 'micro'));
    form.append(submit);
    form.addEventListener('submit', (event) => {
      event.preventDefault();
      post(p, 'choose', 'Saving your intent choice…', {
        question_id: q.id, choice: select.value, consent: consent?.checked ?? false,
      });
    });
  } else {
    const m = measurement(p, q.measurement_key);
    const {controls, number, unit} = dimensionFields(`question-value-${q.id}`, m);
    form.append(controls, button('Submit answer', 'primary', null, 'submit'));
    form.addEventListener('submit', (event) => {
      event.preventDefault();
      post(p, 'answer', 'Saving your measurement…', {question_id: q.id, value: number.valueAsNumber, unit: unit.value});
    });
  }
  return form;
}

function renderActions(p) {
  const actions = $('actions');
  actions.replaceChildren();
  if (p.questions.length) {
    actions.append(node('p', 'Answer each question before the design can be approved.'));
    for (const q of p.questions) actions.append(questionForm(p, q));
  } else if (p.review_fingerprint) {
    const fingerprint = p.review_fingerprint;
    const detail = node('div', null, 'signoff');
    const stamp = node('code', fingerprint);
    stamp.id = 'review-fingerprint';
    detail.append(node('h3', 'Review fingerprint'), stamp, button('Approve & generate', 'primary', () => {
      post(p, 'approve', 'Generating and validating CAD. This can take a moment…', {fingerprint});
    }));
    actions.append(node('p', 'Approve only after checking the proposal against the drawings. Approval applies to this exact fingerprint.'),
      jumpLink('Inspect the measurements and feature plan ↓', 'review-title'), detail);
  } else if (p.status === 'completed') {
    actions.append(node('p', 'Current geometry passed the required checks. Use Accepted CAD below to orbit the model or download the exports. A measurement correction requires fresh approval.'));
    actions.append(jumpLink('Open the accepted model & downloads ↓', 'result-title'));
  } else if (p.mode === 'provider' && !p.proposal && ['created', 'running', 'awaiting_input'].includes(p.status)) {
    actions.append(node('p', 'Interpret these drawings to produce a proposal. No CAD is generated until you review and approve it.'));
    if (!state.provider) {
      actions.append(node('p', 'OpenAI is not configured. Set OPENAI_API_KEY and CAD_MODEL_VISION on the server, then restart and refresh this project.', 'micro'));
    } else {
      const form = node('form');
      const consent = consentField(form, 'provider-consent');
      form.append(button('Interpret with OpenAI', 'primary', null, 'submit'));
      form.addEventListener('submit', (event) => {
        event.preventDefault();
        post(p, 'run', 'Interpreting your saved drawings with OpenAI…', {consent: consent.checked});
      });
      actions.append(form);
    }
  } else if (p.mode === 'external_agent' && !p.proposal && ['created', 'awaiting_interpretation', 'running', 'awaiting_input'].includes(p.status)) {
    const projectId = node('code', p.id);
    projectId.id = 'handoff-project-id';
    const id = node('p', 'Project ID: ');
    id.append(projectId);
    const outputs = node('p', 'Required proposal outputs: ');
    outputs.append(node('code', p.intent.outputs.join(', ')));
    actions.append(
      node('h3', 'Hand off to a connected MCP agent'),
      node('p', 'Give your cad-generate MCP agent this project ID and use the same workspace. Reuse this project; do not create a second one.'),
      id,
      node('p', 'Use cad_get_project to read the request and revision. Inspect the preserved drawings with cad_get_source (images) or cad_get_source_page (PDF pages). Read the schema with cad_get_capabilities, then use cad_submit_proposal with this project ID and the current revision as expected_revision.'),
      outputs,
      node('p', 'After the agent submits, use Refresh projects to see questions or review the proposal. Approval happens here, after review. The workbench does not send these drawings to OpenAI.'),
    );
  } else if (['created', 'running'].includes(p.status)) {
    actions.append(node('p', 'Resume the saved project, or refresh if it is running in another client.'));
    actions.append(button('Resume project', 'secondary', () => post(p, 'run', 'Resuming the project…', {consent: false})));
  } else {
    const reason = p.proposal?.unsupported_reason;
    actions.append(node('p', reason || (p.status === 'budget_exhausted'
      ? 'This project reached its run budget. No CAD is accepted for this run.'
      : 'This run has no accepted result. Check the proposal, validation and task status before continuing.')));
  }
}

function featureText(expression) {
  if (Array.isArray(expression)) return expression.map(featureText).join(', ');
  if (typeof expression !== 'object' || !expression) return String(expression);
  const terms = expression.terms.map(({factor, key}) => `${factor} × ${key}`);
  if (expression.offset || !terms.length) terms.push(String(expression.offset));
  return terms.join(' + ');
}

function renderProposal(p) {
  const container = $('proposal');
  container.replaceChildren();
  if (!p.proposal) {
    container.append(node('p', 'No interpretation has been recorded yet.', 'micro'));
    return;
  }
  const i = p.intent;
  container.append(node('p', p.proposal.summary), node('p',
    `${pretty(i.domain)} · ${pretty(i.representation)} · ${pretty(i.purpose)} · ${i.fidelity} fidelity · ${i.outputs.map((o) => names[o] || o).join(', ')}`, 'micro'));
  if (p.measurements.length) {
    const table = node('table');
    table.setAttribute('aria-label', 'Current measurements and evidence');
    const header = table.createTHead().insertRow();
    for (const title of ['Measurement', 'Value', 'Status', 'Evidence & notes']) {
      const th = node('th', title);
      th.scope = 'col';
      header.append(th);
    }
    const body = table.createTBody();
    for (const m of p.measurements) {
      const row = body.insertRow();
      row.insertCell().textContent = m.label || m.key;
      row.insertCell().textContent = m.value == null ? `— ${m.unit}` : `${formatNumber(m.value)} ${m.unit}`;
      row.insertCell().append(node('span', m.status, `badge${m.value == null ? ' wait' : ''}`));
      const notes = row.insertCell();
      if (m.note) notes.append(node('p', m.note, 'micro'));
      addEvidence(notes, p, m.evidence);
      if (m.value != null) notes.append(node('p', `Tolerance: ±${formatNumber(m.tolerance)} ${m.unit}`, 'micro'));
    }
    const wrap = node('div', null, 'table-wrap');
    wrap.append(table);
    container.append(wrap);
  }
  const design = p.proposal.design;
  if (design) {
    const features = node('details');
    features.open = true;
    features.append(node('summary', `Feature plan · ${design.features.length} operations`));
    if (design.notes) features.append(node('p', design.notes, 'micro'));
    const list = node('ol');
    for (const f of design.features) {
      const row = node('li');
      row.append(node('strong', `${f.operation} ${f.primitive.kind}`), node('span', ` · ${pretty(f.id)}`, 'micro'));
      row.append(node('div', Object.entries(f.primitive).filter(([key]) => key !== 'kind')
        .map(([key, expr]) => `${key}: ${featureText(expr)}`).join(' · '), 'micro mono'));
      list.append(row);
    }
    features.append(list, node('p', 'Feature coordinates and parameters are evaluated in millimetres (mm).', 'micro'));
    container.append(features);
  }
  if (p.proposal.limitations.length) {
    const limitations = node('ul');
    for (const l of p.proposal.limitations) limitations.append(node('li', l));
    container.append(node('h3', 'Limitations'), limitations);
  }
  if (p.can_revise) renderCorrection(container, p);
}

function renderCorrection(container, p) {
  const revisions = p.measurements.filter((m) => {
    const primitives = p.proposal.design.features.map((f) => f.primitive);
    return primitives.some((primitive) => Object.values(primitive).flat()
      .some((s) => s?.terms?.some((term) => term.key === m.key)));
  });
  if (!revisions.length) return;
  const form = node('form', null, 'correction');
  form.append(node('h3', 'Correct a dimension'), node('p', 'Saving a correction requires a new review and clears the current accepted result.', 'micro'));
  const select = node('select');
  select.id = 'revision-key';
  for (const m of revisions) select.add(new Option(m.label || m.key, m.key));
  const block = node('div');
  let dimension;
  const current = () => {
    dimension = dimensionFields('revision-value', measurement(p, select.value));
    block.replaceChildren(dimension.controls);
  };
  select.addEventListener('change', current);
  current();
  form.append(label('Measurement', select), select, block, button('Save correction', 'secondary', null, 'submit'));
  form.addEventListener('submit', (event) => {
    event.preventDefault();
    post(p, 'revise', 'Saving your correction…', {
      key: select.value, value: dimension.number.valueAsNumber, unit: dimension.unit.value, revision: p.revision,
    }, {hideResult: true});
  });
  container.append(form);
}

let viewerModule;
function renderResult(p) {
  const result = $('result');
  result.replaceChildren();
  const model = p.artifacts.find((a) => a.kind === 'glb');
  if (model) {
    const stage = node('div', null, 'viewer-stage');
    const viewer = node('model-viewer');
    viewer.id = 'cad-preview';
    viewer.setAttribute('alt', 'Orbitable preview of the current accepted CAD model');
    viewer.setAttribute('camera-controls', '');
    viewer.setAttribute('loading', 'eager');
    viewer.setAttribute('disable-pan', '');
    viewer.setAttribute('touch-action', 'pan-y');
    viewer.setAttribute('interaction-prompt', 'none');
    viewer.setAttribute('camera-orbit', '38deg 54deg auto');
    viewer.setAttribute('shadow-intensity', '0.45');
    const info = node('p', 'Loading the accepted model…', 'micro');
    viewer.addEventListener('load', () => {
      const {x, y, z} = viewer.getDimensions();
      const extents = [x, y, z].map((v) => formatNumber(v * 1000)).join(' × ');
      info.textContent = `Preview extent (X × Y × Z): ${extents} mm. Drag to orbit; scroll or pinch to zoom. GLB stores metres; STL coordinates are millimetres.`;
    });
    viewer.addEventListener('error', () => { info.textContent = '3D preview unavailable. The accepted files can still be downloaded.'; });
    viewer.setAttribute('src', artifact(p, model, 'preview'));
    stage.append(viewer);
    result.append(stage, info);
    viewerModule ||= import('/model-viewer.min.js');
    viewerModule.catch(() => { info.textContent = 'The local 3D viewer could not load. Use the downloads below.'; });
  } else {
    result.append(node('p', p.artifacts.length ? 'No GLB was requested for this accepted result.'
      : 'The 3D preview and downloads unlock after this exact design is approved and passes validation.', 'viewer-empty'));
  }
  const links = node('div');
  links.id = 'downloads';
  if (p.artifacts.length) {
    const sorted = [...p.artifacts].sort((a, b) => Object.keys(names).indexOf(a.kind) - Object.keys(names).indexOf(b.kind));
    for (const a of sorted) links.append(anchor(names[a.kind] || a.name, artifact(p, a, 'download')));
    links.setAttribute('aria-label', 'Current accepted CAD downloads');
    result.append(links);
  }
  if (p.tasks.length) {
    const validation = node('details');
    validation.open = true;
    validation.append(node('summary', 'Validation & task status'));
    const list = node('ul', null, 'validation-list');
    for (const task of p.tasks) {
      const item = node('li', `${pretty(task.id)}: ${task.status} · ${task.attempts} ${task.attempts === 1 ? 'attempt' : 'attempts'}`);
      if (task.checks.length) {
        const checks = node('ul');
        for (const check of task.checks) checks.append(node('li', `${pretty(check.name)}: ${check.status} — ${check.message}`));
        item.append(checks);
      }
      list.append(item);
    }
    validation.append(list);
    result.append(validation);
  }
}

function renderProject(p) {
  $('project-title').textContent = p.title;
  $('project-mode').textContent = ({'pre-authored': 'SAMPLE · PRE-AUTHORED, NO VISION',
    provider: 'DRAWING PROJECT · OPENAI INTERPRETATION', external_agent: 'DRAWING PROJECT · EXTERNAL AGENT'})[p.mode];
  $('project-meta').textContent = `Revision ${p.revision} · ${p.id} · ${p.sources.length} source ${p.sources.length === 1 ? 'file' : 'files'}`;
  const badge = $('project-status');
  badge.textContent = statuses[p.status] || p.status;
  badge.className = `badge${p.status.startsWith('awaiting_') ? ' wait' : ''}${['failed', 'unsupported', 'budget_exhausted'].includes(p.status) ? ' alert' : ''}`;
  const flow = $('workflow');
  flow.replaceChildren();
  const step = p.accepted_fingerprint ? 3 : p.review_fingerprint ? 2 : p.proposal ? 1 : 0;
  for (const [index, name] of ['Intake', 'Clarify', 'Review', 'Accepted CAD'].entries()) {
    const n = node('li', `${String(index + 1).padStart(2, '0')} · ${name}`, index < step ? 'done' : null);
    if (index === step) n.setAttribute('aria-current', 'step');
    flow.append(n);
  }
  renderSource(p);
  renderActions(p);
  renderProposal(p);
  renderResult(p);
}

function fileData(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.addEventListener('load', () => resolve({name: file.name, data: reader.result.split(',', 2)[1]}));
    reader.addEventListener('error', () => reject(new Error('A drawing file could not be read.')));
    reader.readAsDataURL(file);
  });
}

$('drawing-files').addEventListener('change', (event) => {
  const chosen = [...event.target.files];
  $('file-order').textContent = chosen.length ? chosen.map((f, i) => `${i + 1}. ${f.name}`).join(' · ')
    : '1–8 files, 16 MiB combined. Files are saved in the listed order.';
});
$('upload-form').addEventListener('submit', (event) => {
  event.preventDefault();
  const selected = [...$('drawing-files').files];
  if (!selected.length || selected.length > 8 || selected.reduce((n, f) => n + f.size, 0) > 16 * 1024 ** 2) {
    announce('Choose 1–8 files, with a combined size of at most 16 MiB.', true);
    return;
  }
  const prompt = $('request').value;
  const interpreter = $('interpreter').value;
  operate('Saving your drawing project locally…', async () => {
    const payload = await Promise.all(selected.map(fileData));
    const p = await request('/api/upload', {prompt, files: payload, interpreter});
    $('upload-form').reset();
    $('drawing-files').dispatchEvent(new Event('change'));
    return p;
  });
});
$('sample').addEventListener('click', () => operate('Opening the offline mounting plate sample…', () => request('/api/sample', {})));
$('new-project').addEventListener('click', () => selectProject(null));
$('refresh').addEventListener('click', async () => {
  if (state.busy) return;
  try {
    await refreshProjects();
    if (state.project) await selectProject(state.project.id);
    else announce('Project list refreshed.');
  } catch (error) { announce(error.message, true); }
});
window.addEventListener('popstate', () => selectProject(projectHash(), false));
try {
  await refreshProjects();
  if (projectHash()) await selectProject(projectHash(), false);
} catch (error) { announce(error.message, true); }
