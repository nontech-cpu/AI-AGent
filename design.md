# Design System & UI/UX Specification (`design.md`)

## 1. Core Rule: Dynamic Codebase Alignment
- **Strict Grounding:** Never invent dummy features, fake metrics, or unrelated sections. First inspect the existing codebase, routes, components, and actual product capabilities (e.g., AI memory, WhatsApp/Telegram bot integration, smart search, notes/reminders) and adapt every section to match what the app genuinely does.
- **Theme Mode:** Strictly Light Mode (`Periwinkle Cloud & Cobalt`). Do not generate dark mode defaults.

## 2. Color Palette (Periwinkle Cloud & Cobalt)
- **Primary Canvas Background:** `#F2F4FF` (Soft Periwinkle Cloud)
- **Secondary / Section Alternate Background:** `#EAEFFE` (Misty Periwinkle Tint)
- **Elevated Surface / Cards / Floating Navbar:** `#FFFFFF` (Pure White with `1px solid #DCE3F9` border)
- **Primary Headline & Ink Text:** `#0F172A` (Midnight Navy — crisp, high-contrast editorial ink)
- **Secondary Body & Muted Text:** `#475569` (Cool Slate Blue-Gray)
- **Primary Brand Accent & CTA Buttons:** `#2563EB` (Electric Cobalt — used for primary CTAs, active tabs, and focus rings)
- **Primary Accent Hover State:** `#1D4ED8` (Deep Cobalt)
- **Soft Accent Badge / Pill Highlight:** `#DBEAFE` (Ice Blue Tint with `#1E40AF` text)
- **Subtle Dividers & Input Borders:** `#CBD5E1` (Soft Slate Border)

## 3. Typography
- **Display / Editorial Headlines (H1, H2):** High-contrast editorial serif (`Instrument Serif`, `Newsreader`, or `Playfair Display`), weight `400`, letter-spacing `-0.02em`, line-height `1.08`, color `#0F172A`.
- **UI, Navigation & Body Copy:** Clean geometric sans-serif (`Plus Jakarta Sans` or `Inter`), weights `400` / `500` / `600`, line-height `1.6`, color `#475569`.
- **Eyebrow / Kicker Labels:** Uppercase sans-serif, `12px`, weight `600`, letter-spacing `0.12em`, color `#2563EB`.

## 4. Component Styling & Elevation
- **Floating Top Navbar:**
  - Centered pill container (`max-width: 960px`, `border-radius: 9999px`), `#FFFFFF` background, `1px solid #DCE3F9`, shadow `0 8px 24px -6px rgba(15, 23, 42, 0.06)`.
  - Left: App logo/name; Center: Actual page/section links from the repo; Right: Pill CTA button (`#2563EB` fill, `#FFFFFF` text).
- **Buttons & Pills:**
  - *Primary CTA:* `#2563EB` background, `#FFFFFF` text, `border-radius: 9999px`, padding `12px 24px`, smooth hover lift (`translateY(-1px)`).
  - *Secondary / Filter Tags:* `#FFFFFF` background, `#0F172A` text, `1px solid #DCE3F9`, `border-radius: 9999px` (modeled after clean search/tag chips).
- **Cards & Interactive Containers:**
  - `border-radius: 20px` to `24px`, `#FFFFFF` background, `1px solid #DCE3F9`, soft shadow `0 12px 32px -8px rgba(37, 99, 235, 0.08)`.
- **Chat / AI Memory UI (If Applicable to Page):**
  - Outer frame: `#FFFFFF` with `#F8FAFC` message area.
  - User message bubble: `#2563EB` background with `#FFFFFF` text.
  - AI Assistant response card: `#FFFFFF` with `1px solid #DCE3F9` and `#0F172A` text.
