import { PdfViewer, readJson } from './pdf_viewer.js';

const config = document.getElementById('sign-data');
const fields = readJson('fields-data');
const labels = {
  signature: 'Signature', initials: 'Initials', full_name: 'Full name',
  date_signed: 'Date signed', text: 'Text', checkbox: 'Checkbox',
};

function renderFields() {
  document.querySelectorAll('.esign-field-layer').forEach((layer) => {
    layer.innerHTML = '';
    const page = Number(layer.parentElement.dataset.page);
    fields.filter((field) => field.page === page).forEach((field) => {
      const box = document.createElement('div');
      box.className = 'esign-sign-field is-complete';
      Object.assign(box.style, {
        left: `${field.x * 100}%`, top: `${field.y * 100}%`,
        width: `${field.width * 100}%`, height: `${field.height * 100}%`,
      });
      if (field.kind === 'signature' || field.kind === 'initials') {
        if (field.text_value) {
          const image = document.createElement('img');
          image.src = field.text_value;
          image.alt = `${labels[field.kind]} submitted by this signer`;
          image.className = 'w-full h-full object-contain';
          box.appendChild(image);
        }
      } else if (field.kind === 'checkbox') {
        const value = document.createElement('span');
        value.className = 'w-full h-full grid place-items-center text-sm font-bold';
        value.textContent = field.checkbox_value ? '☑' : '☐';
        value.setAttribute('aria-label', field.checkbox_value ? 'Checked' : 'Not checked');
        box.appendChild(value);
      } else {
        const value = document.createElement('input');
        value.className = 'esign-text-field';
        value.value = field.text_value || '';
        value.disabled = true;
        value.setAttribute('aria-label', `${labels[field.kind]}: ${field.text_value || 'Not completed'}`);
        box.appendChild(value);
      }
      layer.appendChild(box);
    });
  });
}

const viewer = new PdfViewer(document.getElementById('pdf-pages'), config.dataset.pdfUrl, renderFields);
viewer.ready.then(renderFields).catch(() => {});
