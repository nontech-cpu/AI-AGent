# PHASE 1 CHANGELOG — Action Safety, Multi-Action Confirmations & Durable Idempotency

**Baseline Commit:** `5a2cf67` (`main`)  
**Status:** `COMPLETED` (local verification passed; not pushed/deployed per change control)

---

## Summary of Changes

1. **Tool Registry Completeness & Fail-Closed Unknown Guard ([agent/tool_metadata.py](agent/tool_metadata.py))**
   - Added missing `manage_invites` entry (`TOOL_RISK_REVERSIBLE_WRITE`), achieving **80/80** `TOOL_DEFINITIONS` coverage (`MISSING_META=0`).
   - Changed `get_tool_metadata()` so unlisted/unknown tool names fail closed as `TOOL_RISK_EXTERNAL_OR_IRREVERSIBLE` (`unlisted=True`), blocked in `validate_tool_call_parameters()` and `execute_tool()`.

2. **Durable DB-Backed Write Idempotency ([core/idempotency.py](core/idempotency.py))**
   - Replaced in-memory-only TTL deduplication with durable table `action_idempotency_keys` (PostgreSQL + SQLite compatible) backed by `UNIQUE (idempotency_key)`.
   - Added `claim_execution_slot()`, `mark_idempotency_unknown()`, and `release_idempotency_slot()` to prevent concurrent duplicate writes, survive process restarts, and mark upstream external timeouts/crashes as `unknown_outcome` so blind retries never resend duplicate emails or calendar invites.

3. **Multi-Action Pending Confirmation Groups ([state/pending.py](state/pending.py))**
   - Added `pending_action_groups` table and additive columns (`group_id`, `action_uid`, `risk_level`, `idempotency_key`, `execution_result`, `error_code`, `slot_index`) to `pending_actions`.
   - Preserved legacy un-grouped `save_pending_action()` superseding semantics while allowing multiple sibling actions within the same `group_id` to coexist side-by-side.
   - Added `get_pending_actions()`, `select_target_pending_actions()`, `execute_pending_group()`, and `_acquire_pending_action_lock()` enforcing user ownership, expiry rejection, atomic `pending -> executing` transition, and durable idempotency inside `execute_pending_action()`.

4. **Pre-Connector Contact Provenance & Recipient Grounding ([agent/tools.py](agent/tools.py))**
   - Enforced `_verify_recipients_provenance()` at the pre-connector dispatch boundary for `send_email` (closing the `connectors/gmail.py` bypass) and on `create_meeting` attendees.
   - Fabricated/ungrounded emails not present in the user's messages or verified DB contacts return `needs_info` (`unverified_recipient_email`) with zero confirmation or external calls.

5. **Deterministic Multi-Action Receipts & Compact Pending Prompt ([agent/loop.py](agent/loop.py), [agent/prompt.py](agent/prompt.py))**
   - Updated `_run_agent_turn_impl()` to collect all confirmations in a turn under one `turn_group_id` without overwriting `_deferred_fast_reply` or triggering un-grouped proxy overwrites.
   - Upgraded `format_companion_tool_receipts()` to deterministically surface failed actions (`time_already_passed`, `google_account_not_connected`), missing info, `unknown_outcome`, and missing/email-less `get_contact` results alongside active confirmations without an extra LLM synthesis call.
   - Kept `_get_pending_str()` compact in `agent/prompt.py` (~20–40 tokens when pending actions exist).

---

## Verification Evidence

- **Syntax Check:** `py_compile` passed with exit code `0` on all 7 edited/added Python files.
- **Tests:** **84 passed, 0 failed** across 10 suites:
  - `tests/test_phase1_action_safety.py` (new — multi-action coexistence, selective confirm, duplicate/expired confirm rejection, restart/concurrent/timeout idempotency, fabricated recipient rejection, 3-action batch turn, 80-tool metadata parity)
  - `tests/test_pending_state.py`
  - `tests/test_glass_tower_features.py`
  - `tests/test_phase4_prompt_and_routing.py`
  - `tests/test_phase6_meaning_regex_removal.py`
  - `tests/test_token_optimization_and_cache.py`
  - `tests/heldout/test_missing_info_heldout.py`
  - `tests/test_connected_email_intelligence.py`
  - `tests/test_google_drive_intelligence.py`
  - `tests/test_meeting_intelligence.py`
- **Parity:** `TOOLS=80`, `GROUPS=24`, `MISSING_META=0`, `ROUTES=153`.
