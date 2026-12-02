---
name: CB Elite Brokerage Portal
colors:
  surface: '#f8f9ff'
  surface-dim: '#cbdbf5'
  surface-bright: '#f8f9ff'
  surface-container-lowest: '#ffffff'
  surface-container-low: '#eff4ff'
  surface-container: '#e5eeff'
  surface-container-high: '#dce9ff'
  surface-container-highest: '#d3e4fe'
  on-surface: '#0b1c30'
  on-surface-variant: '#45464d'
  inverse-surface: '#213145'
  inverse-on-surface: '#eaf1ff'
  outline: '#76777d'
  outline-variant: '#c6c6cd'
  surface-tint: '#565e74'
  primary: '#000000'
  on-primary: '#ffffff'
  primary-container: '#131b2e'
  on-primary-container: '#7c839b'
  inverse-primary: '#bec6e0'
  secondary: '#0051d5'
  on-secondary: '#ffffff'
  secondary-container: '#316bf3'
  on-secondary-container: '#fefcff'
  tertiary: '#000000'
  on-tertiary: '#ffffff'
  tertiary-container: '#002114'
  on-tertiary-container: '#069669'
  error: '#ba1a1a'
  on-error: '#ffffff'
  error-container: '#ffdad6'
  on-error-container: '#93000a'
  primary-fixed: '#dae2fd'
  primary-fixed-dim: '#bec6e0'
  on-primary-fixed: '#131b2e'
  on-primary-fixed-variant: '#3f465c'
  secondary-fixed: '#dbe1ff'
  secondary-fixed-dim: '#b4c5ff'
  on-secondary-fixed: '#00174b'
  on-secondary-fixed-variant: '#003ea8'
  tertiary-fixed: '#85f8c4'
  tertiary-fixed-dim: '#68dba9'
  on-tertiary-fixed: '#002114'
  on-tertiary-fixed-variant: '#005137'
  background: '#f8f9ff'
  on-background: '#0b1c30'
  surface-variant: '#d3e4fe'
typography:
  headline-xl:
    fontFamily: Inter
    fontSize: 1.875rem
    fontWeight: '600'
    lineHeight: 2.25rem
    letterSpacing: -0.02em
  headline-xl-mobile:
    fontFamily: Inter
    fontSize: 1.5rem
    fontWeight: '600'
    lineHeight: 2rem
    letterSpacing: -0.015em
  headline-lg:
    fontFamily: Inter
    fontSize: 1.5rem
    fontWeight: '600'
    lineHeight: 2rem
    letterSpacing: -0.015em
  headline-md:
    fontFamily: Inter
    fontSize: 1.25rem
    fontWeight: '600'
    lineHeight: 1.75rem
    letterSpacing: -0.01em
  headline-sm:
    fontFamily: Inter
    fontSize: 1.125rem
    fontWeight: '600'
    lineHeight: 1.5rem
    letterSpacing: -0.005em
  body-lg:
    fontFamily: Inter
    fontSize: 1rem
    fontWeight: '400'
    lineHeight: 1.5rem
    letterSpacing: 0em
  body-md:
    fontFamily: Inter
    fontSize: 0.875rem
    fontWeight: '400'
    lineHeight: 1.25rem
    letterSpacing: 0em
  body-sm:
    fontFamily: Inter
    fontSize: 0.75rem
    fontWeight: '400'
    lineHeight: 1rem
    letterSpacing: 0.01em
  label-md:
    fontFamily: Inter
    fontSize: 0.875rem
    fontWeight: '500'
    lineHeight: 1.25rem
    letterSpacing: 0.005em
  label-sm:
    fontFamily: Inter
    fontSize: 0.75rem
    fontWeight: '600'
    lineHeight: 1rem
    letterSpacing: 0.025em
  data-mono:
    fontFamily: JetBrains Mono
    fontSize: 0.875rem
    fontWeight: '500'
    lineHeight: 1.25rem
    letterSpacing: -0.01em
rounded:
  sm: 0.125rem
  DEFAULT: 0.25rem
  md: 0.375rem
  lg: 0.5rem
  xl: 0.75rem
  full: 9999px
spacing:
  gutter: 1.5rem
  gutter-mobile: 1rem
  margin: 2rem
  margin-mobile: 1rem
  space-xs: 0.25rem
  space-sm: 0.5rem
  space-md: 0.75rem
  space-lg: 1.25rem
  space-xl: 2rem
---

## Brand & Style

The design system establishes a high-trust, mission-critical workspace for managing high-value Canadian real estate transactions, commissions, trust accounts, and agent rosters. Built for high-volume brokerage operations, principals, and administrative auditors in Manitoba, the aesthetic conveys institutional stability, mathematical precision, and rapid informational retrieval.

The visual style blends **Corporate Modernism** with utilitarian dense ergonomics:
- **Atmosphere:** Cool, authoritative, and audit-grade. Deep navy chrome elements frame pristine white work surfaces, preventing visual fatigue across multi-hour back-office shifts.
- **Tone:** Uncompromising clarity and restrained authority. Extraneous ornament, decorative drop-shadows, and marketing-driven stock photos are systematically omitted in favor of structural grid alignment, crisp hairline dividers, explicit status taxonomies, and clear fiscal figures.
- **Engineered for HTMX & Django:** Components are architectured around server-rendered partial swaps, immediate feedback indicators, stable bounding boxes, and resilient keyboard navigation.

## Colors

The palette enforces clear administrative contrast ratios compliant with WCAG 2.1 AA standards across all functional states.

### Core Structure
- **Navigation Chrome & Shell:** `#0f172a` (Primary Navy Deep) anchoring the root layout, sidebars, and high-level portal chrome, paired with `#1e293b` for hover states and secondary administrative headers.
- **Work Surfaces & Cards:** `#ffffff` (Pure Surface) isolated over a pale cool neutral canvas of `#f8fafc` (Canvas Root) and `#f1f5f9` (Subtle Table/Grouping Inset).
- **Hairlines & Dividers:** Crisp boundaries defined strictly by `#e2e8f0` (Borders Default) and `#cbd5e1` (Input/Active Borders).
- **Accents & Interactivity:** `#2563eb` (Royal Blue) designates interactive targets, key buttons, and focused inputs, darkening to `#1d4ed8` on hover.

### Transaction Lifecycle Badges
Status indicators use balanced tint-and-ink pairings for rapid scannability without visual clutter:
- **Active:** `#ecfdf5` background, `#047857` text, `#a7f3d0` border.
- **Pending:** `#fffbeb` background, `#b45309` text, `#fde68a` border.
- **Sold:** `#eff6ff` background, `#1d4ed8` text, `#bfdbfe` border.
- **On Hold:** `#f8fafc` background, `#475569` text, `#cbd5e1` border.
- **Moved / Transferred:** `#f5f3ff` background, `#6d28d9` text, `#ddd6fe` border.
- **Void / Cancelled:** `#fef2f2` background, `#b91c1c` text, `#fecaca` border.

## Typography

The typography system uses a single, neutral grotesque typeface (`Inter`) for all functional chrome, data lists, form controls, and section headings to preserve strict layout discipline.

### Numerical & Canadian Financial Data Formatting
- **Currency & Trust Ledgers:** Monetary values utilize tabular lining figures (`font-variant-numeric: tabular-nums`) with `JetBrains Mono` for balance sheets, deal splits, commission distribution matrices, and GST/PST allocations.
- **Canadian Currency Conventions:** Explicitly displayed with standard punctuation: `$10,000.00 CAD` or `$1,245,500.00 CAD`.
- **Date Standards:** Standardized human-scannable forms (`Nov 20, 2026`) across general portals, with ISO format (`2026-11-20`) for regulatory audit fields and time-stamped transaction ledgers.

## Layout & Spacing

The portal employs a fluid administrative grid bounded by responsive margins:
- **Application Shell:** A persistent 260px desktop side navigation bar (`#0f172a`), yielding to a compact header bar on tablet and mobile viewports.
- **Main Viewport:** Liquid fluid canvas constrained to a maximum content container width of `1600px` for multi-column deal desks and tabular ledgers.
- **Spacing Rhythm:** Standardized on a 4px baseline. Form inputs, table cells, and list items default to a dense vertical cadence (`space-sm` to `space-md`) to ensure critical deal data remains above the fold without forced vertical paging.
- **Breakpoints:**
  - **Desktop (`≥1024px`):** Permanent left navigation, full 12-column grid, persistent filter drawers.
  - **Tablet (`768px - 1023px`):** Collapsed icon-rail navigation, 6-column reflow, stacked financial cards.
  - **Mobile (`<768px`):** Single-column workflow, sticky transaction action footer, full-width data rows.

## Elevation & Depth

Visual hierarchy is maintained via flat tonal segmentation and low-contrast perimeter strokes rather than decorative drop shadows:
- **Card Surfaces:** Solid `#ffffff` background with an explicit `1px solid #e2e8f0` border. No default box-shadow.
- **Hover & Interactive State:** Shift to `border-color: #cbd5e1` with an ultra-subtle ambient shadow: `box-shadow: 0 1px 2px 0 rgba(15, 23, 42, 0.05)`.
- **Modals & Slide-out Drawers:** Elevation is achieved through layering and overlay contrast. Backdrop uses `rgba(15, 23, 42, 0.5)` blurless overlay, and dialog panels use crisp border boundaries with deep structural shadows: `box-shadow: 0 20px 25px -5px rgba(15, 23, 42, 0.1), 0 8px 10px -6px rgba(15, 23, 42, 0.1)`.
- **HTMX Inline Swap Transitions:** Elements receiving server-driven DOM updates briefly highlight with a 150ms ambient transition (`bg-blue-50/50`) before settling into flat slate neutrality.

## Shapes

The design system maintains a structured, low-curvature geometric profile (`roundedness: 1`):
- **Base Controls:** Inputs, select dropdowns, search triggers, and action buttons use `0.25rem` (`rounded` in Tailwind) corners.
- **Cards & Data Tables:** Surface containers and ledger wrappers use `0.375rem` to `0.5rem` (`rounded-md` to `rounded-lg`) corner radii to maintain clean division from page chrome.
- **Status Badges & Chips:** Minimal pill curves (`rounded-full`) or strict micro-radii (`0.25rem`) that maintain optical compactness alongside tabular data.

## Components

### Buttons
- **Primary:** Background `#2563eb`, text `#ffffff`, border transparent, hover `#1d4ed8`. Padding `0.5rem 1rem`, typography `label-md`. Focus ring `2px solid #2563eb` with `2px offset`.
- **Secondary / Administrative:** Background `#ffffff`, text `#0f172a`, border `1px solid #e2e8f0`, hover `#f8fafc` and `#cbd5e1`.
- **Destructive:** Background `#ffffff`, text `#b91c1c`, border `1px solid #fecaca`, hover `#fef2f2`.
- **HTMX Indicators:** Interactive buttons incorporate a persistent SVG inline spinner mapped to `htmx-request` classes, disabling click actions during round-trip execution.

### Data Tables & Commission Ledgers
- **Header:** Background `#f8fafc`, bottom border `1px solid #e2e8f0`, typography `label-sm` in `#64748b`, text-transform uppercase.
- **Rows:** Alternating clean rows (default `#ffffff`, subtle hover `#f8fafc`), separated by hairline `1px solid #f1f5f9`.
- **Alignment:** Alphanumeric fields, property IDs, and MLS references align left; financial values, trust account balances, and percentage splits align right using `data-mono`.

### Status Badges
- Displayed with `padding: 0.125rem 0.5rem`, `fontSize: 0.75rem`, `fontWeight: 600`, radius `0.25rem`, accompanied by an inline `6px` status dot:
  - *Active:* dot `#10b981`, surface `#ecfdf5`, border `#a7f3d0`.
  - *Pending:* dot `#f59e0b`, surface `#fffbeb`, border `#fde68a`.
  - *Sold:* dot `#3b82f6`, surface `#eff6ff`, border `#bfdbfe`.
  - *Void:* dot `#ef4444`, surface `#fef2f2`, border `#fecaca`.

### Form Inputs & Search Fields
- Standard height `2.5rem` (`40px`), background `#ffffff`, border `1px solid #cbd5e1`, font `body-md` in `#0f172a`.
- **Focus:** Outline zero, `border-color: #2563eb`, ring `1px solid #2563eb`.
- **Currency Field Prefix:** Static inset prefix container (`$ CAD`) rendered in `#64748b` and background `#f8fafc` with divider before the editable numerical field.

### Filter Panels & Quick Drawers
- Docked directly above table collections or deployed as right-hand audit drawers (`width: 420px`). Structured with top and bottom fixed hairline toolbars, internal scrolling, and explicit HTMX-bound change triggers (`hx-trigger="change, keyup delay:300ms"`).