---
name: "Clinical Precision"
description: "High-craft light-mode B2B healthtech design system combining crisp tonal layering, clinical emerald authority, and geometric precision for FastAPI + Jinja2 + HTMX + Tailwind CDN."
---

## Overview

**Clinical Precision** is a modern B2B healthtech design system built for clinic operations teams, receptionists, and agency administrators managing AI-assisted WhatsApp patient triage. It rejects generic dark-slate templates in favor of an airy, high-contrast clinical workspace inspired by Linear and Stripe: clean white surfaces, subtle mint-tinted neutral layering, tabular numerals, and calm emerald authority.

Every screen prioritizes rapid scanning of urgent human handoffs, clear distinction between automated AI replies and live human interventions, and effortless multi-clinic switching across desktop and mobile viewports.

## Colors

The palette anchors on a deep clinical emerald (`#006948`) that clears WCAG AA contrast with pure white text (`#FFFFFF`), paired with subtle botanical-neutral surfaces (`#F5FBF5` canvas, `#FFFFFF` elevated cards, `#EFF5EF` inset containers) and purposeful semantic states for human handoffs, warnings, and Meta delivery status.

- **Primary (`#006948`):** Clinical emerald for primary actions, active states, and AI bot status.
- **Secondary (`#3E6753` / `#C0EDD3`):** Soft sage containers for secondary highlights and supportive tags.
- **Tertiary / Alert (`#9B3E3B`) & Error (`#BA1A1A`):** Reserved strictly for human handoff urgency, opt-outs, and delivery failures.
- **Info (`#0284C7`) & Warning (`#B45309`):** Used for technical metadata, sandbox mode indicators, and 24h Meta template fallbacks.

```yaml
colors:
  info: "#0284C7"
  on-info: "#131313"
  info-container: "#E0F2FE"
  on-info-container: "#075985"
  warning: "#B45309"
  on-warning: "#FFFFFF"
  warning-container: "#FEF3C7"
  on-warning-container: "#78350F"
  light:
    primary: "#006948"
    on-primary: "#FFFFFF"
    primary-container: "#00855D"
    on-primary-container: "#F5FFF7"
    secondary: "#3E6753"
    on-secondary: "#FFFFFF"
    secondary-container: "#C0EDD3"
    on-secondary-container: "#446D58"
    tertiary: "#9B3E3B"
    on-tertiary: "#FFFFFF"
    tertiary-container: "#BA5551"
    on-tertiary-container: "#FFFBFF"
    error: "#BA1A1A"
    on-error: "#FFFFFF"
    error-container: "#FFDAD6"
    on-error-container: "#93000A"
    background: "#F5FBF5"
    on-background: "#171D19"
    surface: "#F5FBF5"
    surface-dim: "#D5DCD6"
    surface-bright: "#F5FBF5"
    surface-container-lowest: "#FFFFFF"
    surface-container-low: "#EFF5EF"
    surface-container: "#E9EFE9"
    surface-container-high: "#E4EAE4"
    surface-container-highest: "#DEE4DE"
    on-surface: "#171D19"
    surface-variant: "#D8E6DC"
    on-surface-variant: "#3D4A42"
    outline: "#6D7A72"
    outline-variant: "#BCCAC0"
    inverse-surface: "#2C322E"
    inverse-on-surface: "#ECF2EC"
    inverse-primary: "#68DBA9"
```

## Typography

**Afacad Flux** brings geometric, modern character to display metrics and section headings, while **Instrument Sans** delivers crisp legibility for dense operational tables, conversation threads, and forms. **Source Code Pro** handles slugs, phone numbers, Meta IDs, and JSON payloads with `tabular-nums`.

```yaml
typography:
  display-lg:
    fontFamily: "Afacad Flux"
    fontSize: 36px
    fontWeight: 700
    lineHeight: 42px
    letterSpacing: -0.02em
  display-lg-mobile:
    fontFamily: "Afacad Flux"
    fontSize: 28px
    fontWeight: 700
    lineHeight: 34px
    letterSpacing: -0.02em
  headline-lg:
    fontFamily: "Afacad Flux"
    fontSize: 24px
    fontWeight: 700
    lineHeight: 30px
    letterSpacing: -0.015em
  headline-md:
    fontFamily: "Afacad Flux"
    fontSize: 18px
    fontWeight: 700
    lineHeight: 24px
    letterSpacing: -0.01em
  title-md:
    fontFamily: "Instrument Sans"
    fontSize: 15px
    fontWeight: 600
    lineHeight: 22px
    letterSpacing: 0em
  body-md:
    fontFamily: "Instrument Sans"
    fontSize: 14px
    fontWeight: 400
    lineHeight: 21px
    letterSpacing: 0em
  body-sm:
    fontFamily: "Instrument Sans"
    fontSize: 13px
    fontWeight: 400
    lineHeight: 19px
    letterSpacing: 0em
  label-lg:
    fontFamily: "Instrument Sans"
    fontSize: 13px
    fontWeight: 600
    lineHeight: 18px
    letterSpacing: 0em
  label-sm:
    fontFamily: "Instrument Sans"
    fontSize: 11px
    fontWeight: 600
    lineHeight: 15px
    letterSpacing: 0.03em
  mono-sm:
    fontFamily: "Source Code Pro"
    fontSize: 12px
    fontWeight: 500
    lineHeight: 18px
    letterSpacing: 0em
```

## Layout & Spacing

The desktop shell uses a **Fixed-Max-Width Fluid Grid** (`max-w-7xl`, 12-column grid with `20px` gutters) anchored by a sticky top command bar (`h-16`) plus a secondary mobile tab strip (`md:hidden`) so navigation remains accessible on narrow viewports. Multi-column grids collapse to a single column on mobile with `20px` (`page-margin`) horizontal padding. Primary auth inputs and primary submit actions use `44px` (`min-h-11`) height, while compact toolbar/filter buttons use `36px–40px` (`min-h-9`–`min-h-10`, keeping `44px` as the target for primary mobile touch controls). Spacing follows a strict `4px` / `8px` rhythmic scale.

```yaml
spacing:
  gutter-xs: 4px
  gutter-sm: 8px
  gutter-md: 16px
  gutter-lg: 20px
  gutter-xl: 24px
  section: 32px
  page-margin: 20px
```

## Elevation & Depth

Hierarchy relies on **tonal surface layering** paired with subtle `1px` `outline-variant` hairlines (`#BCCAC0`) and ultra-diffused ambient shadows (`0 1px 2px rgba(23,29,25,0.04), 0 8px 24px -6px rgba(23,29,25,0.06)`). Primary cards sit on `surface-container-lowest` (`#FFFFFF`) over the `surface` (`#F5FBF5`) canvas, while inset panels and table headers use `surface-container-low` (`#EFF5EF`).

## Shapes

Corners are crisp and approachable: `12px` (`md`) for interactive inputs and buttons, `16px` (`lg`) for operational cards and chat containers, `20px` (`xl`) for auth cards and dialogs, and `9999px` (`full`) for status pills and segmented tabs.

```yaml
rounded:
  sm: 6px
  DEFAULT: 10px
  md: 12px
  lg: 16px
  xl: 20px
  full: 9999px
```

## Motion & Micro-interaction

Transitions are immediate and restrained (`120ms` for hover/focus state changes, `220ms` for panel switches). Subtle GSAP (`3.12.5` via CDN) entrance and tab-switch animations must always check `prefers-reduced-motion: reduce` and apply `clearProps: "transform,opacity"` so HTMX partial swaps never leave elements stuck hidden. No decorative looping animations except subtle live/typing indicators.

```yaml
motion:
  state-change:
    duration: 120ms
    delay: 0ms
    timingFunction: ease-out
  surface-enter:
    duration: 220ms
    delay: 0ms
    timingFunction: cubic-bezier(0.2, 0, 0, 1)
```

## Voice & Content Strategy

Interface copy is in **Brazilian Portuguese (pt-BR)**, direct, clinical, and action-oriented.

- **Tone:** Calm, trustworthy, and operational—never playful or vague.
- **Actions:** Verb-first labels (`Entrar no Painel`, `Reativar Bot Agora`, `Exportar CSV (Excel)`, `Zerar Memória da IA`).
- **Numbers & Formatting:** All KPIs, timestamps (`dd/mm HH:mm`), and Brazilian currency (`R$ 180,00`) use `tabular-nums`. Phone numbers in audit logs are masked (`+55 11 *****-1111`) for LGPD compliance.

## Stack & Technical Guardrails

- **Python-Only / Zero Node.js:** FastAPI + Jinja2 + HTMX `1.9.11` (CDN with SRI) + Tailwind CSS CDN (`?plugins=forms,container-queries`) + Google Fonts + GSAP `3.12.5` (CDN) + vanilla JS. Never introduce Node.js, `npm`, React, or JS build steps; keep styles and `tailwind.config` inside `app/templates/login.html` and `app/templates/index.html` (no `/static` mount required).
- **Security & Auth:** Preserve `<meta name="csrf-token">`, the `htmx:configRequest` `X-CSRF-Token` header injector, and `<input type="hidden" name="_csrf_token" ...>` in `/login` and `/logout`. Never pre-fill credentials in `login.html`.
- **RBAC Isolation:** Keep `{% if is_agency_admin | default(true) %}` guards around admin-only navigation (`Guia &amp; Roadmap`), clinic CRUD, and user management; `clinic_operator` views must never render `Guia &amp; Roadmap` or cross-tenant data.
- **Light-Mode Prose & Editors:** Keep `:root { color-scheme: light; }`, `.wysiwyg-content` dark text tokens (`#171D19` / `#3D4A42`), and `.guide-prose` styling aligned with `#FFFFFF` / `#EFF5EF` surfaces so Markdown documents and WYSIWYG previews maintain high contrast.
- **HTMX & JS Contracts:** Preserve all functional `id`, `name`, `hx-*` attributes, `refreshDashboard` / `clinicsUpdated` triggers, WYSIWYG `<dialog>` (`#text-editor-dialog`), and JSON importer (`#services-json-dialog`).

## Template Map

All UI templates live in `app/templates/` and are rendered directly by `app/main.py`:

- **Shell & Auth:** `app/templates/login.html`, `app/templates/index.html`
- **Operação ao Vivo:** `app/templates/partials/overview.html`, `app/templates/partials/conversations_list.html`, `app/templates/partials/conversation_detail.html`
- **Leads:** `app/templates/partials/leads_table.html`
- **Clínica & Sandbox:** `app/templates/partials/clinics_manager.html`, `app/templates/partials/clinic_form.html`, `app/templates/partials/users_manager.html`, `app/templates/partials/chat_messages.html`, `app/templates/partials/chat_reset.html`
- **Guia & Auxiliares:** `app/templates/partials/guide_hub.html`, `app/templates/partials/guide_doc_viewer.html`, `app/templates/partials/clinic_inspector.html`, `app/templates/partials/clinic_options.html`
