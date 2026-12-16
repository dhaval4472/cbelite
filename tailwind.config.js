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
          900: '#10243e',
          800: '#193551',
          700: '#294865',
        },
        canvas: '#f5f7fa',
        inset: '#f2f5f9',
        line: '#e3e9f1',
        'line-strong': '#cfd9e5',
        ink: '#122033',
        'ink-2': '#516074',
        'ink-3': '#7a8798',
        accent: {
          DEFAULT: '#2457f5',
          dark: '#173fc4',
          soft: '#edf3ff',
        },
      },
      fontFamily: {
        sans: ['Inter', 'ui-sans-serif', 'system-ui', 'sans-serif'],
        mono: ['JetBrains Mono', 'ui-monospace', 'SFMono-Regular', 'monospace'],
      },
      borderRadius: {
        DEFAULT: '0.375rem',
        md: '0.625rem',
        lg: '0.875rem',
        xl: '1.125rem',
      },
      boxShadow: {
        card: '0 1px 2px rgba(18, 32, 51, 0.03), 0 8px 24px rgba(18, 32, 51, 0.04)',
        panel: '0 24px 60px -16px rgba(18, 32, 51, 0.20), 0 8px 20px -8px rgba(18, 32, 51, 0.10)',
      },
    },
  },
  plugins: [],
};
