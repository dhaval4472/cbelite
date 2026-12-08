import * as pdfjsLib from '../vendor/pdf.js';

pdfjsLib.GlobalWorkerOptions.workerSrc = new URL('../vendor/pdf.worker.js', import.meta.url).href;

export class PdfViewer {
  constructor(container, url, onRendered) {
    this.container = container;
    this.url = url;
    this.onRendered = onRendered;
    this.pages = [];
    this.ready = this.load();
    let timer;
    window.addEventListener('resize', () => {
      clearTimeout(timer);
      timer = setTimeout(() => this.renderAll(), 180);
    });
  }

  async load() {
    try {
      const task = pdfjsLib.getDocument({ url: this.url, withCredentials: true });
      this.document = await task.promise;
      this.container.innerHTML = '';
      for (let number = 1; number <= this.document.numPages; number += 1) {
        const wrapper = document.createElement('div');
        wrapper.className = 'esign-pdf-page';
        wrapper.dataset.page = String(number);
        const canvas = document.createElement('canvas');
        canvas.setAttribute('aria-label', `PDF page ${number}`);
        const layer = document.createElement('div');
        layer.className = 'esign-field-layer';
        wrapper.append(canvas, layer);
        this.container.appendChild(wrapper);
        this.pages.push({ number, wrapper, canvas, layer });
      }
      await this.renderAll();
    } catch (error) {
      this.container.innerHTML = '<div class="notice notice-error">The PDF preview could not be loaded. Download the original or reload this page.</div>';
      throw error;
    }
  }

  async renderAll() {
    if (!this.document) return;
    for (const item of this.pages) {
      const page = await this.document.getPage(item.number);
      const base = page.getViewport({ scale: 1 });
      const cssWidth = Math.max(280, this.container.clientWidth || 700);
      const scale = cssWidth / base.width;
      const viewport = page.getViewport({ scale });
      const ratio = Math.min(window.devicePixelRatio || 1, 2);
      item.canvas.width = Math.floor(viewport.width * ratio);
      item.canvas.height = Math.floor(viewport.height * ratio);
      item.canvas.style.width = `${viewport.width}px`;
      item.canvas.style.height = `${viewport.height}px`;
      item.wrapper.style.width = `${viewport.width}px`;
      item.wrapper.style.height = `${viewport.height}px`;
      const context = item.canvas.getContext('2d', { alpha: false });
      await page.render({ canvasContext: context, viewport, transform: ratio !== 1 ? [ratio, 0, 0, ratio, 0, 0] : null }).promise;
      if (this.onRendered) this.onRendered(item);
    }
  }
}

export function readJson(id) {
  return JSON.parse(document.getElementById(id).textContent);
}
