# WhatsApp Business API — 10-User Cost Analysis & Official Setup Blueprint
**Project:** SapticAI (Executive AI Companion & Receptionist)  
**Architecture:** Dual-Bot Setup (Main SapticAI Bot + Dedicated OTP Bot)  
**Target Audience:** Management, Finance, and Technical Leadership  
**Classification:** Operational Budget & Implementation Guide  

---

## 1. Executive Summary: What WhatsApp Charges & Why

Unlike traditional SMS where businesses pay per individual message (e.g. ₹0.25 per SMS), the **Meta WhatsApp Business API operates on a 24-Hour Conversation Window Model**.

- **A conversation is a 24-hour session** starting from the moment a message is delivered.
- Within that 24-hour window, multiple messages between the business and user in that category are covered under **a single conversation fee**.
- Meta divides all WhatsApp traffic into **4 strict categories**:
  1. **Authentication (OTP)**: One-time passwords and verification codes.
  2. **Utility (Transactional)**: Morning briefings, reminders, calendar alerts, and status updates.
  3. **Service (Customer-Initiated AI Chat)**: When a user sends a message or voice note to the bot first.
  4. **Marketing (Promotional)**: Advertising and re-engagement campaigns.

---

## 2. Concrete 10-User Daily & Monthly Message Matrix

Assuming **10 active executive users** using SapticAI daily for task management, voice notes, calendar scheduling, reminders, and login verification:

| Category | Bot Assigned | Daily Message Volume (Per User) | Daily Total (10 Users) | Monthly Message Volume (30 Days) | Billable 24-Hr Conversations | Cost per Conversation (India) | Monthly Total Cost (INR) |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| **Authentication (OTP)** | **Bot 2 (Verify Bot)** | ~0.2 msgs (1-2 per week) | 2 OTPs / day | ~60 OTPs / month | 60 conversations | ~₹0.12 | **₹7.20** |
| **Utility (Briefings & Reminders)** | **Bot 1 (Main AI)** | ~4.0 msgs / day (1 Morning Briefing + 2 Reminders + 1 Evening Wrap-up) | 40 msgs / day | ~1,200 msgs / month | 300 conversations (10 users × 30 days) | ~₹0.12 | **₹36.00** |
| **Service (User AI Dialog & Voice Notes)** | **Bot 1 (Main AI)** | ~10.0 msgs / day (Voice notes, queries, expense receipts, AI replies) | 100 msgs / day | ~3,000 msgs / month | 300 conversations (10 users × 30 days) | **FREE** (First 1,000 free/mo) | **₹0.00** |
| **Marketing (Promotions / Offers)** | **Bot 1 (Main AI)** | 0 msgs / day | 0 msgs / day | 0 msgs / month | 0 conversations | ~₹0.78 | **₹0.00** |
| **GRAND TOTAL (10 USERS)** | | **~14.2 msgs / user / day** | **142 msgs / day** | **~4,260 msgs / month** | **660 conversations** | | **~₹43.20 / month ($0.52 USD)** |

---

## 3. Deep-Dive: Exactly What Messages Are Sent (A to Z)

### Category 1: Authentication (Bot 2 — Saptic Verify)
- **Trigger**: User opens web companion app or mobile app and requests login verification.
- **Message Content**:
  `Your SapticAI login verification code is: 489201. Valid for 10 minutes. For security, never share this code.`
  `Button: [Copy Code]`
- **Daily Volume**: ~2 OTPs across 10 users (~60 per month).
- **Monthly Cost**: 60 × ₹0.12 = **₹7.20 / month**.

### Category 2: Utility (Bot 1 — Outbound Proactive Notifications)
- **Morning Executive Briefing (08:00 AM IST)**:
  `Good morning, Alex. Today's Orbit: 3 meetings scheduled. 10:00 AM Tokyo Summit Prep with Marcus. Weather: 24°C, AQI 42. High-priority tasks: 2 pending.`
- **Timed Reminders & Commitments**:
  `🔔 Reminder: Review Haneda VIP Landing Protocol (Flight JL005) at 02:00 PM.`
- **Calendar Booking Confirmation**:
  `✓ Scheduled: Bilateral Architecture Review pushed to Google Calendar for tomorrow 10:00 AM JST.`
- **Evening Wrap-up (09:00 PM IST)**:
  `Evening Orbit Complete: 4 of 5 focus items executed. 1 item snoozed to tomorrow.`
- **Why it costs only ₹36/month**: Because all utility messages sent to a user within 24 hours are bundled into a single ₹0.12 conversation fee. 10 users × 30 days = 300 conversations × ₹0.12 = **₹36.00 / month**.

### Category 3: Service (Bot 1 — 24-Hour Free AI Conversation Window)
- **Trigger**: User initiates interaction by sending a text message or voice note.
- **Examples**:
  - User sends voice note: *"Note this down: Schedule bilateral review with Marcus on Friday."*
  - SapticAI AI Response: *"Decomposed 1 action item and 1 reminder. Saved to active orbit."*
  - User asks: *"What are my unread tasks?"*
  - SapticAI replies with structured checklist.
- **Cost Rule**: Meta provides **1,000 Service conversations per month 100% FREE** per WhatsApp Business Account (WABA).
- For 10 users, total monthly service conversations = 300. Since 300 is well below the 1,000 free threshold, **the entire AI conversational cost is ₹0.00**.

---

## 4. Why We Need 2 Separate WhatsApp Numbers (Architecture Rationale)

```
                       ┌────────────────────────────────────────────────┐
                       │          SAPTIC AI WHATSAPP INFRASTRUCTURE     │
                       └───────────────────────┬────────────────────────┘
                                               │
             ┌─────────────────────────────────┴─────────────────────────────────┐
             │                                                                   │
  ┌──────────▼──────────┐                                             ┌──────────▼──────────┐
  │   BOT 1: MAIN BOT   │                                             │   BOT 2: OTP BOT    │
  │  (SapticAI Copilot) │                                             │   (Saptic Verify)   │
  └──────────┬──────────┘                                             └──────────┬──────────┘
             │                                                                   │
    ┌────────┴────────┐                                                          │
    ▼                 ▼                                                          ▼
 [SERVICE]        [UTILITY]                                              [AUTHENTICATION]
User AI Chat    • Morning Briefing                                       • 6-Digit Login Passcode
Voice Notes     • Reminders & Nudges                                     • "Copy Code" Action
Brain Dump      • Calendar Push Sync                                     • High Priority Delivery
(1,000 Free/Mo) (~₹0.12 / 24-hr)                                         (~₹0.12 / 24-hr)
```

1. **Reputation & Delivery Rate**: Authentication (OTP) numbers must maintain a green/high-quality rating with Meta. Separating the conversational bot from the OTP bot guarantees instantaneous OTP delivery without risk of rate limits.
2. **Cost Isolation**: Clear accounting between security/login traffic and productivity/assistant traffic.

---

## 5. Prerequisites & Requirements for WhatsApp Business API

Before applying for the WhatsApp Business API, prepare the following items:

### A. Business Legal Documents (For Meta Verification)
1. **Registered Business Name & Address Proof**:
   - GST Certificate (India) OR Certificate of Incorporation / Partnership Deed.
   - MSME / Udyam Registration Certificate.
2. **Address & Utility Verification**:
   - Recent Business Bank Statement OR Electricity/Telephone bill in the company's legal name.
3. **Official Business Website**:
   - Must be live with HTTPS (e.g., `https://sapticai.com` or company domain).
   - Must display legal business name, contact email, and privacy policy in the footer.

### B. Dedicated Phone Numbers (2 Clean Numbers)
- **Requirement**: Must be able to receive an SMS or phone call for initial verification.
- **Critical Rule**: The phone numbers **must NOT currently be registered on WhatsApp** (neither personal WhatsApp nor WhatsApp Business App). If currently registered, the WhatsApp account must be deleted first.
- Number 1: Dedicated to **Main SapticAI Assistant**.
- Number 2: Dedicated to **Saptic Verify (OTP Bot)**.

### C. Meta Business Manager Account & Billing
- Access to **Meta Business Manager** (`business.facebook.com`) as an Admin.
- Credit Card / International Debit Card (Visa/Mastercard) attached to Meta for pay-as-you-go billing.

---

## 6. Step-by-Step Procedure to Obtain & Launch the API

```mermaid
sequenceDiagram
    participant Dev as Engineering Team
    participant Meta as Meta Business Manager
    participant WABA as WhatsApp Business API
    participant Backend as SapticAI Server (FastAPI)

    Dev->>Meta: 1. Create Business App & Add WhatsApp Product
    Dev->>Meta: 2. Submit Legal Documents (GST / Incorporation)
    Meta-->>Dev: 3. Business Verification Approved (Tier 1 Unlocked)
    Dev->>WABA: 4. Add 2 Dedicated Phone Numbers (OTP & Main)
    WABA-->>Dev: 5. Verify Phone via SMS/Voice Code
    Dev->>WABA: 6. Submit Message Templates (OTP & Briefing)
    WABA-->>Dev: 7. Templates Approved (Instant / <1 Hour)
    Dev->>Backend: 8. Configure Webhook & Permanent System User Token
    Backend-->>WABA: 9. Live Bidirectional Message Processing Active
```

### Step 1: Create Meta Developer App
1. Go to `developers.facebook.com` and log in with your Meta/Facebook account.
2. Click **My Apps** > **Create App**.
3. Select **Other** > **Business** as the app type.
4. Name the app `SapticAI Engine` and link your Meta Business Account.

### Step 2: Add WhatsApp to the App
1. On the App Dashboard, find **WhatsApp** and click **Set Up**.
2. Meta will automatically provision a **WhatsApp Business Account (WABA)**.

### Step 3: Complete Meta Business Verification
1. Navigate to **Business Settings** (`business.facebook.com/settings`) > **Security Center**.
2. Click **Start Verification** under Business Verification.
3. Enter legal business name, address, phone number, and official website.
4. Upload your **GST Certificate** and **Bank Statement**.
5. Verification typically takes **24 to 72 hours**. Once approved, your daily messaging limit increases from 250 to 1,000+ unique recipients.

### Step 4: Add & Register the 2 Dedicated Phone Numbers
1. In WhatsApp Manager > **Account Tools** > **Phone Numbers**, click **Add Phone Number**.
2. Add Number 1 (`SapticAI Assistant`) and choose display name `SapticAI`.
3. Verify via 6-digit SMS code.
4. Add Number 2 (`Saptic Verify`) and choose display name `Saptic Verify`.
5. Verify via 6-digit SMS code.

### Step 5: Submit Message Templates for Pre-Approval
1. In WhatsApp Manager > **Message Templates** > **Create Template**:
   - **Template 1 (Authentication)**: Name: `saptic_login_otp`, Category: `Authentication`, Button: `Copy Code`.
   - **Template 2 (Utility - Morning Briefing)**: Name: `saptic_morning_briefing`, Category: `Utility`.
   - **Template 3 (Utility - Timed Reminder)**: Name: `saptic_task_reminder`, Category: `Utility`.
2. Approval is automated and typically takes **5 minutes to 1 hour**.

### Step 6: Generate Permanent System User Access Token
1. In Business Settings > **Users** > **System Users**, click **Add**.
2. Name: `SapticAI Server Daemon`, Role: `Admin`.
3. Click **Generate New Token**, select `sapticai-engine` app, and grant permissions:
   - `whatsapp_business_messaging`
   - `whatsapp_business_management`
4. Copy the permanent token into your server `.env`:
   `WHATSAPP_API_TOKEN=EAA...`
   `WHATSAPP_PHONE_NUMBER_ID=...`

### Step 7: Configure Webhook on SapticAI Server
1. In Meta App Dashboard > **WhatsApp** > **Configuration**:
2. Set Callback URL: `https://your-domain.com/api/v1/webhook/whatsapp`
3. Set Verify Token: (random secret matching `WHATSAPP_VERIFY_TOKEN` in `.env`).
4. Subscribe to the `messages` event field.
5. SapticAI is now fully live and autonomous!

---

## 7. Direct Meta Cloud API vs Third-Party BSP Comparison

| Factor | Direct Meta Cloud API (Recommended) | Third-Party BSP (Wati / Gupshup / AiSensy) |
| :--- | :--- | :--- |
| **Setup Cost** | **₹0 (Completely Free)** | ₹0 - ₹5,000 setup fee |
| **Monthly Software Fee** | **₹0 / month** | ₹1,500 - ₹3,500 / month platform charge |
| **Per-Message Markup** | **Zero markup (Direct Meta rates)** | 10% to 25% markup per message |
| **Infrastructure** | Hosted directly by Meta globally | Hosted on third-party servers |
| **Latency** | <500ms direct delivery | 1.5s - 4.0s (extra hops) |
| **Verdict for SapticAI** | **Superior for technical teams & 100% cost-effective** | Only useful for non-technical retail marketing |
