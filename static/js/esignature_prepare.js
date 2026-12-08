import { PdfViewer, readJson } from './pdf_viewer.js';

const config = document.getElementById('prepare-data');
const signers = readJson('signers-data');
let fields = readJson('fields-data');
const colours = ['#2563eb', '#7c3aed', '#047857', '#c2410c', '#be123c', '#0e7490'];
const labels = { signature: 'Signature', initials: 'Initials', full_name: 'Full name', date_signed: 'Date signed', text: 'Text', checkbox: 'Checkbox' };
const sizes = { signature: [0.23, 0.065], initials: [0.12, 0.055], full_name: [0.22, 0.04], date_signed: [0.16, 0.04], text: [0.22, 0.045], checkbox: [0.035, 0.035] };
let activeSigner = signers[0]?.id;
let activeKind = null;
let dirty = false;
let saving = false;
let saveTimer;
let viewer;

const signerSelect = document.getElementById('active-signer');
const status = document.getElementById('layout-status');
const pages = document.getElementById('pdf-pages');
const csrf = config.dataset.csrf;

signers.forEach((signer) => {
  const option = document.createElement('option');
  option.value = signer.id;
  option.textContent = `${signer.name} — ${signer.role}`;
  signerSelect.appendChild(option);
});
signerSelect.value = activeSigner;
signerSelect.addEventListener('change', () => { activeSigner = signerSelect.value; renderFields(); });

function signerFor(id) { return signers.find((signer) => signer.id === id); }
function colourFor(id) { return colours[signerFor(id)?.color_index || 0]; }
function setDirty(value) {
  dirty = value;
  if (value) status.textContent = 'Saving layout…';
}
function scheduleSave() { setDirty(true); clearTimeout(saveTimer); saveTimer = setTimeout(saveLayout, 450); }

async function saveLayout() {
  clearTimeout(saveTimer);
  if (saving) { scheduleSave(); return false; }
  saving = true;
  status.textContent = 'Saving layout…';
  try {
    const response = await fetch(config.dataset.fieldsUrl, {
      method: 'POST', credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrf },
      body: JSON.stringify({ fields }),
    });
    const result = await response.json();
    if (!response.ok) throw new Error(result.error || 'The layout could not be saved.');
    fields = result.fields;
    setDirty(false);
    status.textContent = `Layout saved · ${fields.length} field${fields.length === 1 ? '' : 's'}`;
    renderFields();
    return true;
  } catch (error) {
    status.textContent = error.message;
    status.classList.add('text-rose-700');
    return false;
  } finally {
    saving = false;
    if (!dirty) status.classList.remove('text-rose-700');
  }
}

document.getElementById('save-layout').addEventListener('click', saveLayout);
document.getElementById('send-request-form').addEventListener('submit', async (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  const button = form.querySelector('button');
  button.disabled = true;
  if (await saveLayout()) form.submit();
  else button.disabled = false;
});

document.querySelectorAll('[data-kind]').forEach((button) => {
  button.addEventListener('click', () => {
    activeKind = button.dataset.kind;
    document.querySelectorAll('[data-kind]').forEach((item) => item.classList.toggle('btn-primary', item === button));
    document.querySelectorAll('[data-kind]').forEach((item) => item.classList.toggle('btn-secondary', item !== button));
    document.getElementById('placement-hint').textContent = `Click a PDF page to place ${labels[activeKind]} for ${signerFor(activeSigner).name}.`;
    pages.classList.add('esign-placing');
  });
});

function addField(page, clientX, clientY, layer) {
  if (!activeKind || !activeSigner) return;
  const rect = layer.getBoundingClientRect();
  const [width, height] = sizes[activeKind];
  const x = Math.max(0, Math.min(1 - width, (clientX - rect.left) / rect.width - width / 2));
  const y = Math.max(0, Math.min(1 - height, (clientY - rect.top) / rect.height - height / 2));
  fields.push({ signer_id: activeSigner, kind: activeKind, page, x, y, width, height, required: document.getElementById('new-field-required').checked, text_value: '', checkbox_value: false });
  scheduleSave();
  renderFields();
}

function removeField(id) { fields = fields.filter((field) => field.id !== id); scheduleSave(); renderFields(); }

function beginDrag(event, field, element) {
  if (event.button !== 0 || event.target.closest('[data-remove-field]')) return;
  event.preventDefault();
  const layer = element.parentElement;
  const rect = layer.getBoundingClientRect();
  const resizing = event.target.closest('[data-resize-field]');
  const start = { x: event.clientX, y: event.clientY, fx: field.x, fy: field.y, fw: field.width, fh: field.height };
  element.setPointerCapture(event.pointerId);
  function move(moveEvent) {
    if (resizing) {
      field.width = Math.max(0.015, Math.min(1 - field.x, start.fw + (moveEvent.clientX - start.x) / rect.width));
      field.height = Math.max(0.015, Math.min(1 - field.y, start.fh + (moveEvent.clientY - start.y) / rect.height));
    } else {
      field.x = Math.max(0, Math.min(1 - field.width, start.fx + (moveEvent.clientX - start.x) / rect.width));
      field.y = Math.max(0, Math.min(1 - field.height, start.fy + (moveEvent.clientY - start.y) / rect.height));
    }
    positionElement(element, field);
  }
  function end() {
    element.removeEventListener('pointermove', move);
    element.removeEventListener('pointerup', end);
    element.removeEventListener('pointercancel', end);
    scheduleSave();
  }
  element.addEventListener('pointermove', move);
  element.addEventListener('pointerup', end);
  element.addEventListener('pointercancel', end);
}

function positionElement(element, field) {
  Object.assign(element.style, { left: `${field.x * 100}%`, top: `${field.y * 100}%`, width: `${field.width * 100}%`, height: `${field.height * 100}%` });
}

function renderFields() {
  document.querySelectorAll('.esign-field-layer').forEach((layer) => {
    layer.querySelectorAll('.esign-placed-field').forEach((element) => element.remove());
    const page = Number(layer.parentElement.dataset.page);
    fields.filter((field) => field.page === page).forEach((field) => {
      const signer = signerFor(field.signer_id);
      const element = document.createElement('div');
      element.className = `esign-placed-field${field.signer_id === activeSigner ? ' is-active' : ''}`;
      element.style.setProperty('--field-colour', colourFor(field.signer_id));
      element.tabIndex = 0;
      element.setAttribute('role', 'group');
      element.setAttribute('aria-label', `${labels[field.kind]} for ${signer.name}, page ${page}. Drag to move, Delete to remove.`);
      positionElement(element, field);
      const caption = document.createElement('span');
      caption.className = 'esign-field-caption';
      caption.textContent = `${labels[field.kind]} · ${signer.role}${field.required ? ' *' : ''}`;
      const remove = document.createElement('button');
      remove.type = 'button'; remove.dataset.removeField = 'true'; remove.className = 'esign-remove-field'; remove.textContent = '×'; remove.setAttribute('aria-label', `Remove ${labels[field.kind]}`);
      remove.addEventListener('click', (event) => { event.stopPropagation(); removeField(field.id); });
      const resize = document.createElement('span'); resize.dataset.resizeField = 'true'; resize.className = 'esign-resize-field'; resize.setAttribute('aria-hidden', 'true');
      element.append(caption, remove, resize);
      element.addEventListener('pointerdown', (event) => beginDrag(event, field, element));
      element.addEventListener('keydown', (event) => {
        if (event.key === 'Delete' || event.key === 'Backspace') { event.preventDefault(); removeField(field.id); }
        if (['ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown'].includes(event.key)) {
          event.preventDefault();
          const step = event.shiftKey ? 0.01 : 0.002;
          if (event.key === 'ArrowLeft') field.x = Math.max(0, field.x - step);
          if (event.key === 'ArrowRight') field.x = Math.min(1 - field.width, field.x + step);
          if (event.key === 'ArrowUp') field.y = Math.max(0, field.y - step);
          if (event.key === 'ArrowDown') field.y = Math.min(1 - field.height, field.y + step);
          positionElement(element, field); scheduleSave();
        }
      });
      layer.appendChild(element);
    });
    if (!layer.dataset.clickBound) {
      layer.addEventListener('click', (event) => {
        if (event.target.closest('.esign-placed-field')) return;
        addField(page, event.clientX, event.clientY, layer);
      });
      layer.dataset.clickBound = 'true';
    }
  });
}

viewer = new PdfViewer(pages, config.dataset.pdfUrl, renderFields);
viewer.ready.then(renderFields).catch(() => { status.textContent = 'PDF preview unavailable.'; });
window.addEventListener('beforeunload', (event) => { if (dirty) { event.preventDefault(); event.returnValue = ''; } });
