import { PdfViewer, readJson } from './pdf_viewer.js';

const config = document.getElementById('sign-data');
const fields = readJson('fields-data');
const labels = { signature: 'Signature', initials: 'Initials', full_name: 'Full name', date_signed: 'Date signed', text: 'Text field', checkbox: 'Checkbox' };
const images = {
  signature: document.getElementById('signature-data').value,
  initials: document.getElementById('initials-data').value,
};
const ink = { signature: Boolean(images.signature), initials: Boolean(images.initials) };
let viewer;

function fieldComplete(field) {
  if (field.kind === 'signature' || field.kind === 'initials') return Boolean(field.text_value);
  if (field.kind === 'checkbox') return field.checkbox_value === true;
  return Boolean(String(field.text_value || '').trim());
}

function missingFields() { return fields.filter((field) => field.required && !fieldComplete(field)); }
function updateSummary(message = '') {
  const summary = document.getElementById('required-summary');
  const missing = missingFields();
  summary.className = `notice mt-3 text-xs ${missing.length ? 'notice-info' : 'notice-success'}`;
  summary.innerHTML = '';
  const text = document.createElement('span');
  text.textContent = message || (missing.length ? `${missing.length} required field${missing.length === 1 ? '' : 's'} incomplete: ${missing.map((field) => `${labels[field.kind]} (page ${field.page})`).join(', ')}.` : 'All required fields are complete. Review the document, tick test consent, and finish.');
  summary.appendChild(text);
}

function renderFields() {
  document.querySelectorAll('.esign-field-layer').forEach((layer) => {
    layer.innerHTML = '';
    const page = Number(layer.parentElement.dataset.page);
    fields.filter((field) => field.page === page).forEach((field) => {
      const box = document.createElement('div');
      box.className = `esign-sign-field${fieldComplete(field) ? ' is-complete' : ''}`;
      Object.assign(box.style, { left: `${field.x * 100}%`, top: `${field.y * 100}%`, width: `${field.width * 100}%`, height: `${field.height * 100}%` });
      if (field.kind === 'signature' || field.kind === 'initials') {
        const button = document.createElement('button');
        button.type = 'button';
        button.className = 'esign-apply-field';
        button.setAttribute('aria-label', `${labels[field.kind]} on page ${page}. ${fieldComplete(field) ? 'Applied' : 'Click to apply your drawing'}`);
        if (field.text_value) {
          const image = document.createElement('img'); image.src = field.text_value; image.alt = `${labels[field.kind]} applied`;
          button.appendChild(image);
        } else {
          button.textContent = `Click to apply ${labels[field.kind].toLowerCase()}${field.required ? ' *' : ''}`;
        }
        button.addEventListener('click', () => applyDrawing(field.kind));
        box.appendChild(button);
      } else if (field.kind === 'checkbox') {
        const label = document.createElement('label'); label.className = 'esign-checkbox-field';
        const input = document.createElement('input'); input.type = 'checkbox'; input.checked = field.checkbox_value; input.className = 'accent-accent'; input.setAttribute('aria-label', `${labels[field.kind]} page ${page}${field.required ? ', required' : ''}`);
        input.addEventListener('change', () => { field.checkbox_value = input.checked; updateSummary(); box.classList.toggle('is-complete', fieldComplete(field)); });
        label.append(input, document.createTextNode(field.required ? ' Required' : ' Optional')); box.appendChild(label);
      } else {
        const input = document.createElement('input');
        input.type = field.kind === 'date_signed' ? 'date' : 'text';
        input.value = field.text_value || '';
        input.className = 'esign-text-field';
        input.maxLength = 4000;
        input.setAttribute('aria-label', `${labels[field.kind]} page ${page}${field.required ? ', required' : ''}`);
        if (field.required) input.required = true;
        input.placeholder = `${labels[field.kind]}${field.required ? ' *' : ''}`;
        input.addEventListener('input', () => { field.text_value = input.value; updateSummary(); box.classList.toggle('is-complete', fieldComplete(field)); });
        box.appendChild(input);
      }
      layer.appendChild(box);
    });
  });
}

function applyDrawing(kind) {
  if (!ink[kind]) {
    updateSummary(`Draw your ${kind === 'signature' ? 'signature' : 'initials'} first, then choose “Review & apply”.`);
    document.getElementById(`${kind}-pad`).scrollIntoView({ behavior: 'smooth', block: 'center' });
    return;
  }
  images[kind] = document.getElementById(`${kind}-pad`).toDataURL('image/png');
  fields.filter((field) => field.kind === kind).forEach((field) => { field.text_value = images[kind]; });
  const preview = document.getElementById(`${kind}-preview`); preview.src = images[kind]; preview.hidden = false;
  document.getElementById(`${kind}-data`).value = images[kind];
  updateSummary(); renderFields();
}

document.querySelectorAll('[data-apply-pad]').forEach((button) => button.addEventListener('click', () => applyDrawing(button.dataset.applyPad)));
document.querySelectorAll('[data-clear-pad]').forEach((button) => button.addEventListener('click', () => {
  const kind = button.dataset.clearPad;
  const canvas = document.getElementById(`${kind}-pad`);
  canvas.getContext('2d').clearRect(0, 0, canvas.width, canvas.height);
  ink[kind] = false; images[kind] = '';
  fields.filter((field) => field.kind === kind).forEach((field) => { field.text_value = ''; });
  document.getElementById(`${kind}-preview`).hidden = true;
  document.getElementById(`${kind}-data`).value = '';
  updateSummary(); renderFields();
}));

function setupPad(kind) {
  const canvas = document.getElementById(`${kind}-pad`);
  canvas.width = 700; canvas.height = 180;
  const context = canvas.getContext('2d');
  context.strokeStyle = '#102a43'; context.lineWidth = 3; context.lineCap = 'round'; context.lineJoin = 'round';
  let drawing = false;
  function point(event) {
    const rect = canvas.getBoundingClientRect();
    return { x: (event.clientX - rect.left) * canvas.width / rect.width, y: (event.clientY - rect.top) * canvas.height / rect.height };
  }
  canvas.addEventListener('pointerdown', (event) => {
    if (event.button !== 0) return;
    event.preventDefault(); canvas.setPointerCapture(event.pointerId); drawing = true;
    const p = point(event); context.beginPath(); context.moveTo(p.x, p.y); context.lineTo(p.x + 0.01, p.y + 0.01); context.stroke();
  });
  canvas.addEventListener('pointermove', (event) => {
    if (!drawing) return; event.preventDefault(); const p = point(event); context.lineTo(p.x, p.y); context.stroke(); ink[kind] = true;
  });
  function stop() { drawing = false; }
  canvas.addEventListener('pointerup', stop); canvas.addEventListener('pointercancel', stop);
}
setupPad('signature'); setupPad('initials');

document.getElementById('finish-form').addEventListener('submit', (event) => {
  const missing = missingFields();
  if (missing.length) {
    event.preventDefault(); updateSummary(); missing[0] && document.querySelector('.esign-sign-field')?.scrollIntoView({ behavior: 'smooth', block: 'center' }); return;
  }
  const payload = {};
  fields.forEach((field) => { payload[field.id] = { value: field.kind === 'checkbox' ? field.checkbox_value : field.text_value }; });
  document.getElementById('signing-payload').value = JSON.stringify(payload);
  document.getElementById('signature-data').value = images.signature || document.getElementById('signature-data').value;
  document.getElementById('initials-data').value = images.initials || document.getElementById('initials-data').value;
  const button = event.currentTarget.querySelector('button[type="submit"]'); button.disabled = true; button.textContent = 'Finishing…';
});

if (!fields.some((field) => field.kind === 'signature')) document.getElementById('signature-panel').hidden = true;
if (!fields.some((field) => field.kind === 'initials')) document.getElementById('initials-panel').hidden = true;
viewer = new PdfViewer(document.getElementById('pdf-pages'), config.dataset.pdfUrl, renderFields);
viewer.ready.then(() => { renderFields(); updateSummary(); }).catch(() => updateSummary('The PDF preview could not be loaded. Reload the page before signing.'));
