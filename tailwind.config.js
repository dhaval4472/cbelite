/** @type {import('tailwindcss').Config} */
// Palette and type scale transcribed from the preserved Stitch export:
// stitch_cb_elite_brokerage_portal/cb_elite_brokerage_portal/DESIGN.md
module.exports = {
  content: [
    './templates/**/*.html',
    './**/templates/**/*.html',
    './static/js/**/*.js',
    './**/forms.py',
  ],
  theme: {
    extend: {
      colors: {
        navy: {
          900: '#0f172a',
          800: '#1e293b',
          700: '#334155',
        },
        canvas: '#f8fafc',
        inset: '#f1f5f9',
        line: '#e2e8f0',
        'line-strong': '#cbd5e1',
        ink: '#0f172a',
        'ink-2': '#475569',
        'ink-3': '#64748b',
        accent: {
          DEFAULT: '#2563eb',
          dark: '#1d4ed8',
          soft: '#eff6ff',
        },
      },
      fontFamily: {
        sans: ['Inter', 'ui-sans-serif', 'system-ui', 'sans-serif'],
        mono: ['JetBrains Mono', 'ui-monospace', 'SFMono-Regular', 'monospace'],
      },
      borderRadius: {
        DEFAULT: '0.25rem',
        md: '0.375rem',
        lg: '0.5rem',
        xl: '0.75rem',
      },
      boxShadow: {
        card: '0 1px 2px 0 rgba(15, 23, 42, 0.05)',
        panel: '0 20px 25px -5px rgba(15, 23, 42, 0.10), 0 8px 10px -6px rgba(15, 23, 42, 0.10)',
      },
    },
  },
  plugins: [],
};
