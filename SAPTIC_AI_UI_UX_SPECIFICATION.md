# SapticAI — Mobile Companion UI/UX Design Specification
**Document Version:** 2.0.0  
**Design System:** Titanium Graphite & Moonlight Silver (Swiss Stealth Luxury)  
**Target Viewport:** 390 × 844 px (Standard Executive Mobile Viewport)  
**Classification:** Confidential / Product & Design Architecture Handoff  
# SapticAI — Mobile App Product Requirements & Wireframe Blueprint
**Document Type:** Product Requirements Document (PRD) & Screen Architecture Blueprint for UI/UX Designers  
**Target Platform:** Mobile App (iOS & Android — Base Viewport: 390 × 844 px)  
**Version:** 3.0.0  
**Classification:** Product Design Handoff  

---

## 1. Executive Summary & Brand Architecture
## 1. Creative Brief & Design Freedom

### 1.1 Product Vision
**SapticAI** is an ultra-luxury, sovereign executive AI companion designed for senior leaders, founders, and confidential operators. It serves as an ambient cognitive copilot that synthesizes chaotic voice notes, emails, meetings, and directives into an organized, horologically precise daily workflow.
> [!NOTE]
> **To the UI/UX Designer:**
> This document details the **functional anatomy, information architecture, screen-by-screen breakdown, and user flows from A to Z**.  
> You have **complete creative freedom** over visual identity, color palettes, typography, gradients, shadows, icon sets, and micro-interactions. The high-level guidance is simply: **Sleek, premium, executive-tier dark theme for senior leaders and founders**. You decide the aesthetic execution.

### 1.2 Aesthetic Principles
1. **Minimalist Swiss Stealth Luxury**: Understated elegance. Clean, architectural surfaces without visual noise.
2. **Zero Neon & Zero Glow Clutter**: Saturated neon blues/greens/purples are strictly prohibited. Visual priority is achieved through luminance shifts and hairline borders.
3. **Hairline Precision**: No heavy drop shadows. All elevation is expressed through `1px solid #2A2E37` hairline borders and subtle tonal background gradients.
4. **Horological Discipline**: Readouts, telemetry, metrics, and timestamps are rendered with the clinical clarity of a luxury Swiss timepiece.
---

## 2. High-Level App Structure & Information Architecture

The mobile application is structured around a **Persistent Shell Architecture**:

```mermaid
flowchart TD
    AppShell["Main Mobile Viewport (390px)"]
    TopBar["1. Persistent Top App Bar"]
    ContentArea["2. Main Scrollable Content Area"]
    BottomNav["3. Persistent Bottom Navigation Dock (5 Tabs)"]
    
    AppShell --> TopBar
    AppShell --> ContentArea
    AppShell --> BottomNav
    
    TopBar --> KebabMenu["3-Dots Action Menu (⋮)"]
    KebabMenu --> SuperSaptic["🪐 SuperSaptic (Memorae Memory Bubbles)"]
    KebabMenu --> SettingsScreen["⚙️ Settings & Enclave"]
    KebabMenu --> IntegrationsScreen["🔗 Connected Integrations"]
    KebabMenu --> CalibrationScreen["🧬 Neural Acoustic Calibration"]
    
    TopBar --> VoiceCapture["🎙️ Voice Capture Button"]
    TopBar --> ChatDialog["💬 AI Assistant Chat Button"]
    
    BottomNav --> Tab1["Tab 1: Dashboard"]
    BottomNav --> Tab2["Tab 2: Tasks & Kanban"]
    BottomNav --> Tab3["Tab 3: Reminders"]
    BottomNav --> Tab4["Tab 4: Calendar & Orbit"]
    BottomNav --> Tab5["Tab 5: Smart Lists"]
```

---

## 2. Design System & Design Tokens
## 3. Persistent Top App Bar & 3-Dots Menu (`⋮`)

### 2.1 Color Palette
### 3.1 Top App Bar Components
Located at the top of every main tab:
1. **Left: Brand Identity & Companion Logo**:
   - App icon / SapticAI 3D orb logo mark.
   - App Name: `SapticAI`.
   - **Neural Coherence Indicator**: A subtle pill badge showing real-time system sync status (e.g., `99.4% Synchronized` with an animated pulse dot).
2. **Right: Quick-Action Triggers**:
   - **Voice Capture Button (Microphone Icon)**: One-tap access to open the Acoustic Voice Capture screen.
   - **AI Chat Button (Speech Bubble Icon)**: One-tap access to open the full conversational AI Assistant screen.
   - **3-Dots Menu Button (`⋮` Kebab Menu)**: Opens the executive options popover / drawer.

| Token Name | Hex Code | Role & Description |
| :--- | :--- | :--- |
| `--bg-basement` | `#0C0E12` | Deepest matte obsidian basement; ambient frame background. |
| `--bg-surface` | `#111317` | Primary application surface canvas. |
| `--bg-card` | `#1A1C20` | Default card and container background. |
| `--bg-card-elevated`| `#202328` | Elevated modal sheets, dropdowns, and active cards. |
| `--surface-bright` | `#37393E` | Hover highlight state and secondary interactive buttons. |
| `--border-hairline`| `#2A2E37` | Universal 1px hairline border for cards, inputs, and dividers. |
| `--border-subtle`  | `#1E222A` | Internal nested dividers and secondary borders. |
| `--border-focus`   | `#525B6C` | Active border state on hover or input focus. |
| `--text-primary`   | `#F8FAFC` | Moonlight Silver; high-contrast headings, values, and primary CTAs. |
| `--text-secondary` | `#E2E8F0` | Platinum; secondary labels, body copy, and active badges. |
| `--text-muted`     | `#94A3B8` | Slate; captions, timestamps, and inactive iconography. |
---

### 2.2 Gradients & Surfaces
- **Moonlight Surface Glow**: `linear-gradient(180deg, rgba(248, 250, 252, 0.08) 0%, rgba(17, 19, 23, 0) 100%)`  
  *Used on the top app header and hero canvas.*
- **Titanium Card Sheen**: `linear-gradient(135deg, #1A1C20 0%, #111317 100%)`  
  *Used on elevated executive cards to provide depth.*
- **Orbital Halo Glow**: `radial-gradient(circle, rgba(248, 250, 252, 0.14) 0%, rgba(12, 14, 18, 0) 70%)`  
  *Used behind the 3D SapticAI orb companion avatar.*
### 3.2 The 3-Dots Kebab Menu (`⋮`) Breakdown
When the user taps the `⋮` 3-dots button, an elevated popover menu or bottom drawer appears with 4 primary options:

### 2.3 Typography
#### Item 1: 🪐 SuperSaptic (Memorae Memory Bubbles)
- **What it is**: This is the dedicated **Memorae Memory Bubble Explorer**. SapticAI continuously organizes the user's chaotic thoughts, voice notes, emails, and meetings into floating "memory bubbles" (knowledge clusters).
- **What happens on tap**: Opens the full-screen **SuperSaptic Constellation View** (detailed in Section 5).

| Role | Font Family | Weights | Sizing Scale | Usage |
| :--- | :--- | :--- | :--- | :--- |
| **Display & Headers** | `Space Grotesk` | 500, 600, 700 | 20px, 16px, 14px, 12px | Brand title, card headlines, metrics, timestamps. |
| **Body & Transcripts** | `Inter` | 300, 400, 500 | 14px, 13px, 12px, 11px | General copy, transcription text, descriptions, forms. |
| **Monospace / Keys** | System Monospace | 400, 600 | 10px, 9.5px | Cryptographic SHA-256 hashes, vector IDs, YubiKey serials. |
#### Item 2: ⚙️ Settings & Sovereign Enclave
- **What it is**: The executive control panel for privacy, AI behavior, and hardware security.
- **What happens on tap**: Opens the **Settings & Enclave Sub-Screen** (detailed in Section 6).

### 2.4 Corner Radii & Elevation
- **Cards & Inputs**: `8px` corner radius.
- **Modals & Sheets**: `20px` top corner radius for bottom sliding drawers.
- **Buttons & Badges**: `9999px` (full pill radius) for primary CTAs and status pills.
- **Elevation**: Flat surfaces separated exclusively by `1px solid #2A2E37` hairline borders.
#### Item 3: 🔗 Connected Integrations
- **What it is**: Hub showing connected accounts and sync statuses.
- **What it displays**:
  - Google Workspace (Google Calendar, Gmail, Drive).
  - Messaging Gateway (Telegram / WhatsApp for proactive morning briefings).
  - Voice Engine (Groq Whisper Turbo API).
  - Status pills (`Connected`, `Active`, `Re-authenticate`).

#### Item 4: 🧬 Neural Acoustic Calibration
- **What it is**: Voice and acoustic tuning wizard.
- **What it displays**: Live microphone frequency visualizer and domain knowledge seed selector.

---

## 3. 3D Companion Avatar & Logo Specification
## 4. The 5 Core Bottom Tabs (A to Z)

The focal visual anchor of SapticAI is the **3D Sculptural Orb Companion**:
- **Geometry**: A sculptural liquid mercury and brushed titanium orb creature with gentle, luminous icy moonlight white glowing digital eyes.
- **Micro-Orbital Ring**: A floating, polished platinum micro-ring rotating at a `-18°` incline around the equator (`@keyframes orbitRotate`, 12s duration).
- **Physical States**:
  - **Nominal / Idle**: Gentle vertical floating motion (`@keyframes orbFloat`, 5s duration) with soft radial halo glow pulse.
  - **Listening / Voice Capture**: Halo glow expands; digital eyes pulse; beamforming audio bars synchronize to incoming decibels.
  - **Reasoning / Vector Search**: Platinum ring rotation accelerates; subtle tonal shimmer indicates active enclave computation.
The bottom navigation bar contains **5 primary tabs**:

---

## 4. Information Architecture & Navigation
### TAB 1: Dashboard (`#tab-dashboard`)
The primary executive command center when opening the app.

```mermaid
flowchart TD
    Shell["Persistent App Shell (390px)"]
    Header["Top App Bar (Logo • Sync 99.4% • Mic • Chat • Kebab Menu)"]
    BottomDock["Bottom Tab Navigation Dock (5 Tabs)"]
    
    Shell --> Header
    Shell --> BottomDock
    
    Header --> KebabPopover["3-Dots Enclave Menu (⋮)"]
    KebabPopover --> SuperSaptic["🪐 SuperSaptic (Memorae Bubbles)"]
    KebabPopover --> Settings["⚙️ Settings & Enclave"]
    KebabPopover --> Integrations["🔗 Connected Integrations"]
    KebabPopover --> Calibration["🧬 Neural Calibration"]
    
    Header --> ScreenChat["💬 AI Assistant Chat"]
    Header --> ScreenCapture["🎙️ Voice Capture"]
    
    BottomDock --> TabDashboard["1. Dashboard"]
    BottomDock --> TabTasks["2. Tasks & Kanban"]
    BottomDock --> TabReminders["3. Reminders"]
    BottomDock --> TabCalendar["4. Calendar & Orbit"]
    BottomDock --> TabLists["5. Smart Lists"]
```
#### Content & Wireframe Breakdown (Top to Bottom):
1. **Ambient Telemetry Strip**:
   - Live Weather info (e.g. `24°C Tokyo`).
   - Air Quality Index badge (`AQI 42 Good`).
   - UV Index badge (`UV 3 Moderate`).
   *(Note: Auto-inferred based on user schedule or travel location).*
2. **Hero Companion Stage (The SapticAI Orb)**:
   - Centered visual of the SapticAI companion avatar (a 3D sculptural orb with glowing eyes and rotating micro-ring).
   - Dynamic Coherence Status Badge (e.g. `Coherence 99.8% Nominal`).
   - Tapping the orb triggers quick calibration or greeting.
3. **Executive Synthesis Digest Card**:
   - An AI-generated morning executive briefing summarizing overnight voice notes, unread priorities, and key directives for the day.
   - Headline (e.g., "Tokyo Summit Directives & Bilateral Memo").
   - 2-3 sentence distilled executive brief.
4. **Primary Quick-Action Buttons**:
   - **`Start Briefing`**: Launches the AI Chat Dialog for an interactive morning briefing.
   - **`SuperSaptic`**: Shortcut to open the Memorae Memory Bubbles screen.
5. **Today's Orbit (Daily Focus Schedule)**:
   - Chronological list of today's key meetings and focus blocks.
   - Each item displays: Time block (e.g., `10:00 AM`), status dot, event title (e.g., `Tokyo Summit Prep Sync`), and location/attendee context (`Roppongi Hills • Marcus Vance`).
6. **AI-Extracted Actions Queue**:
   - Dynamic cards showing tasks or directives automatically parsed from ambient voice notes or chat messages.
   - Each card displays: Source tag (`Voice Decomposed`), task description, and two inline action buttons:
     - `Execute`: Marks action as approved/completed.
     - `Snooze`: Postpones action for later review.

---

## 5. Detailed Screen Specifications
### TAB 2: Tasks & Kanban (`#tab-tasks`)
Executive project and task execution board.

### 5.1 Screen 1: Dashboard (`#tab-dashboard`)
- **Telemetry Strip**: Top bar displaying live ambient temperature, city tag (e.g., `24°C Tokyo`), Air Quality Index (`AQI 42 Good`), and UV radiation index (`UV 3 Moderate`).
- **Hero Stage**: Floating 3D SapticAI orb with ambient orbital halo glow and dynamic Coherence Badge (`COHERENCE 99.8% • NOMINAL`).
- **Executive Synthesis Digest**: Summary card showing morning distilled briefing, extracted from overnight voice notes and calendar events.
- **Action CTAs**: Two Moonlight Silver high-contrast pill buttons:
  - `Start Briefing`: Opens the AI Assistant Chat screen.
  - `SuperSaptic`: Triggers the Memorae Memory Bubbles constellation.
- **Today's Orbit**: Chronological schedule blocks displaying time, status indicator, event title, and enclave location.
- **AI-Extracted Actions Queue**: Decomposed voice directives with inline `Execute` and `Snooze` controls.
#### Content & Wireframe Breakdown:
1. **Daily Trajectory Completion Ring**:
   - Circular progress ring showing daily target pace (e.g., `73%` completed).
   - Text readout: `11 of 15 executive focus items executed across active orbits`.
2. **Kanban Status Filter Tabs**:
   - Segmented filter controls allowing the user to filter tasks by status:
     - `All` | `To Do` | `In Progress` | `Done`
3. **Interactive Task Checklist Stream**:
   - Task cards containing:
     - Interactive checkbox with completion strike-through animation.
     - Task title.
     - Sub-metadata: Priority tag (`High Impact`, `Executive Orbit`), due time, and linked memory tag (e.g. `#ArchitectureDirective`).
4. **Action Buttons**:
   - **`+ Add Task` Button**: Triggers a modal drawer to manually add a new task (Title, Priority: High/Medium/Low, Due Date).
   - **`Auto-Synthesize New Tasks from Memory` Button**: Triggers AI to parse recent unorganized voice recordings into structured tasks.

### 5.2 Screen 2: SuperSaptic — Memorae Bubbles Explorer (`#screen-supersaptic`)
- **Trigger**: Click `SuperSaptic` in the 3-dots kebab menu or from the Dashboard CTA.
- **Purpose**: Autonomous, self-organizing memory bubbles clustering executive thoughts, directives, contacts, and ideas.
- **Bubble Constellation Stage**: Visual cluster of interactive memory bubbles:
  1. **Tokyo Summit**: 18 vector nodes, Coherence 94%.
  2. **Architecture Core**: 24 vector nodes, Coherence 98%.
  3. **Executive Health & Vitality**: 9 vector nodes, Coherence 91%.
  4. **Capital & Asset Allocation**: 14 vector nodes, Coherence 95%.
  5. **Hardware Sovereign Enclave**: 12 vector nodes, Coherence 99%.
  6. **Frontier Ideas**: 7 vector nodes, Coherence 88%.
- **Decomposed Node Inspector Drawer**: Tapping any bubble expands a detailed thesis card showing extracted entities, confidence scores, and an `Inject Bubble Into Chat Dialog` CTA button.
---

### 5.3 Screen 3: Tasks & Kanban (`#tab-tasks`)
- **Daily Trajectory Radial Ring**: Circular SVG target pace progress meter showing `73%` completion (`stroke-dasharray: 219.9`, `stroke-dashoffset: 59.3`).
- **Kanban Filter Tabs**: Segmented control with four states: `All`, `To Do`, `In Progress`, `Done`.
- **Checklist Cards**: Hairline square checkboxes with strike-through completion animation, priority tags, and linked memory badges (e.g. `#ArchitectureDirective`).
- **AI Task Synthesis**: Secondary button `Auto-Synthesize New Tasks from Memory` that triggers the backend decomposition engine.
- **Modal Sheet**: `+ Add Task` sliding drawer for manually adding high-priority orbit tasks.
### TAB 3: Reminders Engine (`#tab-reminders`)
Horological time-based commitment tracker.

### 5.4 Screen 4: Reminders Engine (`#tab-reminders`)
- **Purpose**: Horological time-based and recurring commitment tracking.
- **Reminder Rows**: Displays due time tag (e.g. `Today 02:00 PM`), title, recurrence frequency (`Once`, `Daily`, `Weekly`), and a `Done` dismiss button.
- **Modal Sheet**: `+ Set Reminder` drawer with title, time selector, and category.
#### Content & Wireframe Breakdown:
1. **Header Action**:
   - Title: `Reminders Engine`.
   - **`+ Set Reminder` Button**: Opens modal drawer to schedule a new reminder.
2. **Reminder Stream (Grouped by Urgency / Time)**:
   - **Today's Reminders** (e.g., `Today 02:00 PM — Review Haneda VIP Landing Protocol`).
   - **Upcoming Reminders** (e.g., `Tomorrow 08:30 AM — Disclose Bilateral Agenda to Board`).
   - **Recurring Reminders** (e.g., `Daily 09:00 PM — Sovereign Enclave Cryptographic Audit`).
3. **Reminder Card Anatomy**:
   - Time Badge (formatted with time & frequency).
   - Reminder Description.
   - Context / Sub-details.
   - One-tap `Done` dismissal button.

### 5.5 Screen 5: Calendar & Orbit (`#tab-calendar`)
- **Google Calendar Synchronization Badge**: Indicator showing active bidirectional sync with the user's primary calendar account.
- **Calendar Event Cards**: Highlighting event title, time block (e.g. `10:00 - 11:30 AM JST`), participants, and location suite.
- **Modal Sheet**: `+ Add Event` drawer with date, time, title, and location fields.
---

### 5.6 Screen 6: Smart Lists (`#tab-lists`)
- **Purpose**: Intelligent contextual checklists (travel packing, executive reading, project deliverables).
- **List Cards**: Displays list name, progress fraction (e.g., `3 OF 4 COMPLETE`), and interactive checkable line items.
- **Modal Sheet**: `+ New List` drawer to instantiate new categorized smart lists.
### TAB 4: Calendar & Orbit (`#tab-calendar`)
Synchronized schedule and meetings timeline.

### 5.7 Screen 7: AI Assistant Chat (`#screen-chat`)
- **Neural Context Bar**: Persistent sub-header indicating live server latency (`12ms Latency`), active vector memory count (`4`), and sovereign end-to-end encryption status.
- **Chat Stream**:
  - `Agent Message`: Left-aligned card with SapticAI brand tag and synthesized response.
  - `User Message`: Right-aligned elevated card.
  - `Interactive Calendar Action Card`: Inline interactive card containing event title, suggested time, and two actionable buttons:
    - **Approve & Push**: Instantly confirms and pushes the event to Google Calendar and local DB.
    - **Edit Details**: Allows inline customization of agenda and participants.
- **Multimodal Input Dock**: Hairline input bar with voice dictate trigger and send button.
#### Content & Wireframe Breakdown:
1. **Google Calendar Synchronization Badge**:
   - Live status indicator displaying: `✓ Google Calendar Synchronized • Local Enclave Active`.
2. **Timeline Schedule Cards**:
   - Day agenda cards sorted chronologically.
   - Each card displays:
     - Time interval badge (e.g., `10:00 - 11:30 AM JST`).
     - Calendar source badge (`Google Calendar` vs `Local Enclave`).
     - Event title.
     - Location and participants (e.g., `With Marcus Vance • Suite 42, Roppongi Hills`).
3. **Header Action**:
   - **`+ Add Event` Button**: Opens modal drawer to input title, date, time, location, and guest emails.

### 5.8 Screen 8: Acoustic Voice Capture (`#screen-capture`)
- **Acoustic Stage**: Centered 3D SapticAI orb with active beamforming equalizer waveform bars reacting dynamically to microphone input.
- **Real-Time Transcription Card**: Displays live transcription with confidence metric (`99.2% Confidence`) and extracted entity pills (`#DesignTokens`, `Marcus`, `Tokyo Summit`, `Friday EOD`).
- **Bottom Recording Dock**:
  - Circular Discard button (trash icon).
  - Primary Moonlight Silver Circular Commit button (checkmark icon) triggering voice decomposition.
---

### 5.9 Screen 9: Settings & Sovereign Enclave (`#screen-settings`)
- **Executive Identity Card**: Displays user name (`Alex Vance`), sovereign tier (`Enclave Tier IV Sovereign`), and master public key hash.
- **Cognitive Tuning Toggles**:
  - Autonomous Action Extraction (toggle).
  - Morning Neural Briefing (toggle).
  - Exhaustive Reasoning Depth (toggle).
- **Hardware & Security Enclave**:
  - Titanium YubiKey 5C NFC authentication indicator.
  - Local Vector Storage Only toggle.
  - `Export Encrypted JSON` action.
  - `Emergency Wipe` zero-fill cryptographic sanitize trigger with safety confirmation.
### TAB 5: Smart Lists (`#tab-lists`)
Categorized, context-aware smart checklists for travel, meetings, and projects.

### 5.10 Screen 10: Neural Acoustic Calibration (`#screen-calibration`)
- **Acoustic Frequency Spectrometer**: Live bar graph visualizer displaying decibel resonance across five fundamental executive speech bands (`128 Hz`, `256 Hz`, `512 Hz`, `1024 Hz`, `2048 Hz`).
- **Vector Knowledge Seeding**: Multi-select pill selector for tuning domain intelligence (`Executive Strategy`, `System Architecture`, `Quantitative Finance`, `Product Design`).
- **Calibration Lock CTA**: Final button sealing acoustic parameters into the local sovereign enclave.
#### Content & Wireframe Breakdown:
1. **Header Action**:
   - Title: `Smart Lists`.
   - **`+ New List` Button**: Opens modal drawer to create a new list container.
2. **Smart List Cards**:
   - Example 1: **Tokyo Summit Packing** (Progress: `3 of 4 Complete`).
     - Checkbox items: YubiKey Hardware Token, Diplomatic Passport, Bilateral Memorandum.
   - Example 2: **Executive Reading & Directives** (Progress: `Active`).
     - Checkbox items: Swiss Enclave Vector Governance Spec v4, Groq Whisper Benchmarks.
3. **Interactive Features**:
   - Checkboxes toggle line item completion with visual strike-through.
   - Ability to add new items directly to each list.

---

## 6. Backend API Endpoint Mapping
## 5. SuperSaptic — Memorae Memory Bubbles Explorer

| Screen / Feature | HTTP Method | Endpoint | Description |
| :--- | :--- | :--- | :--- |
| **Dashboard** | `GET` | `/api/v1/dashboard/overview?chat_id={id}` | Ingests telemetry, weather, AQI, UV, and today's agenda. |
| **Chat Dialog** | `POST` | `/api/v1/chat/message` | Sends text message; receives synthesized response. |
| **Voice Capture** | `POST` | `/api/v1/chat/voice` | Uploads multipart audio to Groq Whisper decomposition. |
| **Tasks & Kanban** | `GET` | `/api/v1/tasks?chat_id={id}` | Fetches tasks categorized by column. |
| **Task Creation** | `POST` | `/api/v1/tasks?chat_id={id}` | Adds a new task to the user's active orbit. |
| **AI Task Synthesis**| `POST` | `/api/v1/tasks/generate-ai?chat_id={id}` | Auto-extracts tasks from latest memory vectors. |
| **Reminders** | `GET` | `/api/v1/reminders?chat_id={id}&section=all` | Retrieves active and scheduled reminders. |
| **Add Reminder** | `POST` | `/api/v1/reminders?chat_id={id}` | Creates a scheduled reminder with recurrence. |
| **Calendar Events**| `GET` | `/api/v1/calendar/events?chat_id={id}` | Retrieves Google & Enclave calendar events. |
| **Calendar Push** | `POST` | `/api/v1/calendar/events?chat_id={id}` | Inserts and syncs event to Google Calendar. |
| **Smart Lists** | `GET` | `/api/v1/lists?chat_id={id}` | Retrieves smart lists and checklist items. |
| **SuperSaptic** | `GET` | `/api/bubbles` | Fetches frontier memory bubbles and vector counts. |
| **Emergency Wipe**| `POST` | `/api/v1/vault/emergency?chat_id={id}` | Zero-fills and cryptographically purges vector memories. |
Accessible via the **3-dots menu (`⋮`)** or the **Dashboard CTA button**.

### 5.1 Purpose
This screen visualizes the user's **frontier knowledge memory bubbles**. SapticAI continuously clusters stored memory vectors into self-organizing thematic bubbles.

### 5.2 Screen Anatomy & Components:
1. **Header**:
   - Back button (`← Orbit`), Screen title: `SuperSaptic • Memorae Bubbles`, Status: `Cluster Active`.
2. **Overview Banner**:
   - Headline: `Frontier Cognitive Bubbles`.
   - Sub-headline: `1,536 embeddings clustered into autonomous memory orbits`.
3. **Bubble Constellation Stage (Grid or Floating Visual)**:
   - Interactive cluster of memory bubble cards:
     - 💼 **Tokyo Summit**: `18 Vector Nodes • Coherence 94%`
     - 🧠 **Architecture Core**: `24 Vector Nodes • Coherence 98%`
     - 🏃 **Executive Health**: `9 Vector Nodes • Coherence 91%`
     - 📈 **Capital Allocation**: `14 Vector Nodes • Coherence 95%`
     - 🛡️ **Sovereign Enclave**: `12 Vector Nodes • Coherence 99%`
     - 💡 **Frontier Ideas**: `7 Vector Nodes • Coherence 88%`
4. **Decomposed Node Inspector (Appears on Tapping any Bubble)**:
   - When a user taps a bubble, an inspection drawer appears displaying:
     - Bubble Name and Coherence Metric.
     - Extracted entities (e.g., `#MarcusVance`, `#TokyoSummit`, `#BilateralNDA`).
     - AI-distilled summary thesis of all memories inside that bubble.
     - **`Inject Bubble Into Chat Dialog` Button**: Instantly loads the selected bubble's memories into the AI Assistant chat for conversational inquiry.

---

## 7. Developer Handoff & Implementation Guidelines
## 6. Settings & Sovereign Enclave Sub-Screen

1. **Local Preview URL**: The complete implementation is accessible on localhost:
   `http://localhost:8001/saptic` (or `http://localhost:8001/app`)
2. **Asset Path**: 3D companion orb asset is located at:
   `/static/saptic_orb_3d.png` (with fallback to `/static/saptic_orb_3d.jpg`)
3. **Responsive Rule**:
   - `max-width: 480px`: Container expands to `100vw` and `100vh` without bezel.
   - `min-width: 481px`: Container displays inside a centered `390 × 844 px` mobile viewport with an executive `#181A1F` titanium outer frame.
4. **Performance Targets**:
   - Tab switching latency: `<16ms` (instant zero-reflow transition).
   - Audio visualizer frame rate: `60 fps` using CSS hardware acceleration.
   - Graceful offline fallback: Standalone mock luxury telemetry ensures every screen renders interactively regardless of API connectivity.
Accessible via the **3-dots menu (`⋮`)**.

### 6.1 Purpose
Executive privacy, cognitive tuning, and security hardware controls.

### 6.2 Screen Anatomy & Components:
1. **Executive Identity Card**:
   - User profile avatar.
   - User name (e.g. `Alex Vance`).
   - Tier designation (`Enclave Tier IV Sovereign`).
   - Cryptographic master key snippet (`KEY: 0x7F4B...99C2`).
2. **Cognitive Tuning Section (Toggles)**:
   - **Autonomous Action Extraction**: Toggle switch (auto-distills tasks from ambient voice notes).
   - **Morning Neural Briefing**: Toggle switch (delivers synthesized executive briefing daily at 08:00 AM).
   - **Exhaustive Reasoning Depth**: Toggle switch (activates dual-phase vector retrieval for complex questions).
3. **Hardware & Security Enclave Section**:
   - **Hardware Security Key**: Status indicator showing connected hardware token (e.g., `Titanium YubiKey 5C NFC • Authenticated`).
   - **Local Vector Storage Only**: Toggle switch (enforces zero cloud storage for vector embeddings).
   - **Export Encrypted JSON Button**: Generates and downloads a client-encrypted JSON backup of all memories.
   - **Emergency Wipe Button (High-Risk Action)**: Initiates a zero-fill cryptographic wipe of all local vector memories after double confirmation.

---

## 7. Acoustic Voice Capture Screen

Accessible via the **Microphone icon** in the top header.

### 7.1 Purpose
Hands-free brain dumping and rapid voice directive recording.

### 7.2 Screen Anatomy & Components:
1. **Top Bar**: Back button, Title: `Acoustic Voice Capture`, Recording status indicator (`● REC`).
2. **Center Sound-Reactive Stage**:
   - Centered SapticAI orb that pulses dynamically to voice volume.
   - Real-time equalizer waveform bars reacting to microphone audio frequency.
3. **Live Transcription Card**:
   - Displays real-time Groq Whisper speech-to-text transcript.
   - Confidence indicator badge (e.g., `99.2% Confidence`).
   - Extracted entity pills (e.g., `#DesignTokens`, `Marcus`, `Tokyo Summit`, `Friday EOD`).
4. **Bottom Recording Dock**:
   - **Discard Button (Left)**: Deletes recording and closes screen.
   - **Primary Save / Commit Button (Center)**: Large circular button that stops recording, decomposes directives, and commits them to memory.
   - **Pause / Resume Toggle (Right)**: Pauses active microphone feed.

---

## 8. AI Assistant Chat Dialog Screen

Accessible via the **Chat icon** in the top header.

### 8.1 Purpose
Conversational AI interface for reviewing insights, interrogating memory bubbles, and executing calendar/task actions.

### 8.2 Screen Anatomy & Components:
1. **Sub-Header: Live Neural Context Bar**:
   - Latency metric (e.g., `12ms Latency`).
   - Active Vector Memory Count (e.g., `4 Memories Injected`).
   - Encryption badge (`Sovereign E2E`).
2. **Chat Stream**:
   - Agent messages: Left-aligned with brand mark and synthesized text.
   - User messages: Right-aligned.
3. **Interactive Calendar Action Card (Inline inside Chat)**:
   - When the AI detects a scheduling request, it renders an interactive action card directly in the chat stream:
     - Title: `Tokyo Summit Prep Sync`.
     - Proposed Time: `Tomorrow 10:00 AM JST`.
     - Location & Participants: `Roppongi Hills Suite 42 • With Marcus Vance`.
     - Action Buttons:
       - **`Approve & Push`**: Directly syncs the meeting to Google Calendar and marks it confirmed.
       - **`Edit Details`**: Unlocks inline editing.
4. **Bottom Multimodal Input Dock**:
   - Text input field with voice dictation button and Send button.

---

## 9. Modal Drawers Summary

The app utilizes bottom sliding modal sheets for fast data entry without page navigation:
1. **Modal: Add Task**: Input fields for Title and Priority (`High`, `Medium`, `Low`).
2. **Modal: Set Reminder**: Input fields for Title, Due Time, and Recurrence (`Once`, `Daily`, `Weekly`).
3. **Modal: Add Calendar Event**: Input fields for Title, Start Time, End Time, and Location.
4. **Modal: New Smart List**: Input field for List Name.

---

## 10. Summary Checklist for UI/UX Designers

When designing the Figma / Sketch artboards:
- [ ] **Top Header**: Logo + App Name + Coherence Sync Pill + Voice Mic + Chat Icon + 3-Dots Button (`⋮`).
- [ ] **3-Dots Popover**: SuperSaptic (Memorae), Settings & Enclave, Connected Integrations, Neural Calibration.
- [ ] **Tab 1 (Dashboard)**: Weather/Telemetry + 3D Orb Stage + Synthesis Digest + CTAs + Today's Orbit + AI Action Queue.
- [ ] **Tab 2 (Tasks)**: Target Pace Radial Meter + Kanban Status Tabs + Checklist Cards + Add Task Modal.
- [ ] **Tab 3 (Reminders)**: Time-grouped reminder rows + Done dismissal + Set Reminder Modal.
- [ ] **Tab 4 (Calendar)**: Google Sync badge + Chronological agenda cards + Add Event Modal.
- [ ] **Tab 5 (Lists)**: Smart list containers + checkable line items + New List Modal.
- [ ] **Sub-Screen: SuperSaptic**: 6 floating memory bubbles + Node inspector drawer with "Inject into Chat".
- [ ] **Sub-Screen: Chat**: Neural context bar + Chat bubbles + Interactive Calendar Action Card ("Approve & Push").
- [ ] **Sub-Screen: Voice Capture**: Sound-reactive orb + Equalizer bars + Live Whisper transcript + Commit dock.
- [ ] **Sub-Screen: Settings**: Identity card + Cognitive toggles + YubiKey HSM + Emergency Wipe.
