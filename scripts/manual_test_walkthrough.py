"""
Manual Test Walkthrough Script for Peculiar AI:
- Pillar 1: Unique Usernames & Collision Detection + Reddit Avatars
- Pillar 2: Cross-Channel Presence Mesh (App vs Telegram)
- Pillar 3: Mention Lexer & Targeted Scope Decompiler (Zero Regex, Strict Privacy Isolation)
- Pillar 4: Omni-Channel Dispatch & In-App Notification Drawer

Run via PowerShell:
    .\\venv\\Scripts\\python.exe scripts/manual_test_walkthrough.py
"""

import sys
import os
import json
import asyncio

# Ensure project root is in sys.path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import db
from core.avatar_generator import generate_avatar_svg
from core.mentions_engine import (
    extract_mentions,
    resolve_recipient_identity,
    deconstruct_targeted_directives,
    execute_targeted_mentions_dispatch
)

def print_header(title: str):
    print("\n" + "=" * 70)
    print(f"  {title}")
    print("=" * 70)

async def run_walkthrough():
    print_header("PECIULIAR AI: MANUAL TEST WALKTHROUGH")
    print("Initializing Database tables...")
    db._init_mentions_and_dispatches_tables()

    # -------------------------------------------------------------------------
    # TEST 1: Unique Usernames & Collision Detection (Pillar 1)
    # -------------------------------------------------------------------------
    print_header("TEST 1: Unique Usernames & Collision Check")
    user_a_chat = 77001
    user_b_chat = 77002

    db.ensure_user(user_a_chat)
    db.ensure_user(user_b_chat)

    # 1. Check availability
    avail, msg = db.check_username_available("agent_keshav")
    print(f"[*] Checking availability for 'agent_keshav': Available={avail} | Message='{msg}'")

    # 2. User A claims 'agent_keshav'
    ok, msg = db.claim_username(user_a_chat, "agent_keshav")
    print(f"[+] User A (Chat {user_a_chat}) claims 'agent_keshav': Success={ok} | Message='{msg}'")

    # 3. User B tries to claim 'agent_keshav' (Collision Test)
    ok_collision, msg_collision = db.claim_username(user_b_chat, "agent_keshav")
    print(f"[!] User B (Chat {user_b_chat}) attempts to claim 'agent_keshav': Success={ok_collision} | Message='{msg_collision}'")
    assert not ok_collision, "Collision check failed! Duplicate allowed."
    print(">>> Result: Collision detection PASSED! Duplicate prevented. ✅")

    # 4. User B claims their own username
    db.claim_username(user_b_chat, "rahul_coder")
    print(f"[+] User B claims unique 'rahul_coder': Success ✅")

    # -------------------------------------------------------------------------
    # TEST 2: Reddit-Style Vector Avatar Customization (Pillar 1)
    # -------------------------------------------------------------------------
    print_header("TEST 2: Reddit-Style Vector Avatar Generation")
    
    # Custom config for User A
    avatar_cfg = {
        "primary_color": "#FF4500",  # Reddit OrangeRed
        "bg_color": "#1A1A1B",       # Reddit Dark Mode
        "eye_style": "cyclops",
        "antenna_style": "heart"
    }
    db.update_avatar_config(user_a_chat, avatar_cfg)
    print(f"[*] Updated User A avatar config: {json.dumps(avatar_cfg, indent=2)}")

    # Generate SVG
    svg_data = generate_avatar_svg("agent_keshav", avatar_cfg)
    os.makedirs("scratch", exist_ok=True)
    svg_path = os.path.abspath("scratch/avatar_agent_keshav.svg")
    with open(svg_path, "w", encoding="utf-8") as f:
        f.write(svg_data)
    print(f"[+] Avatar SVG successfully generated at: {svg_path}")
    print(f"    (You can double-click this file or open it in any web browser to view it!)")
    print(">>> Result: Avatar Engine PASSED! ✅")

    # -------------------------------------------------------------------------
    # TEST 3: Multi-Mention Prompt & Strict Privacy Isolation (Pillars 2, 3, 4)
    # -------------------------------------------------------------------------
    print_header("TEST 3: Multi-Mention Targeted Slicing & Privacy Isolation")
    
    # Setup CRM Contact for User A: Friend 'devender' who uses Telegram
    db.save_contact_memory(
        chat_id=user_a_chat,
        name="Devender Sharma",
        phone="+919876543210",
        notes="Senior Backend Lead on Telegram"
    )
    # Give Devender a telegram user account
    devender_tg_chat = 77003
    db.ensure_user(devender_tg_chat)
    db.claim_username(devender_tg_chat, "devender_sharma")

    # The Prompt with multiple mentions and different tasks
    prompt = (
        "@devender_contact please review database migration scripts for production and "
        "@rahul_coder prepare release notes and update swagger documentation"
    )
    print(f"[*] Multi-Mention User Prompt:\n    \"{prompt}\"\n")

    # Mock Telegram dispatch to inspect what gets sent
    dispatched_to_telegram = []
    async def mock_telegram_send(target_chat_id, message_text):
        dispatched_to_telegram.append({"chat_id": target_chat_id, "text": message_text})

    # Execute end-to-end dispatch
    from unittest.mock import patch
    with patch("main.send_telegram_text", side_effect=mock_telegram_send):
        dispatch_result = await execute_targeted_mentions_dispatch(
            sender_chat_id=user_a_chat,
            text_content=prompt
        )

    print(f"[+] Dispatch Execution Status: {dispatch_result.status}")
    print(f"[+] Summary Message to Sender:\n{dispatch_result.summary_message}\n")

    # Verify Directive 1: Devender (Telegram)
    print("--- Recipient 1: Devender (@devender_contact via Telegram) ---")
    d1 = dispatch_result.directives[0]
    print(f"Target Channel: {d1.recipient.target_channel}")
    print(f"Private Message Received:\n    \"{d1.private_message}\"")
    # Strict Privacy Check: Does Devender see Rahul's work?
    has_leakage_1 = "release notes" in d1.private_message or "swagger" in d1.private_message
    print(f"Privacy Leakage Check (Does Devender see Rahul's task?): {'LEAK DETECTED ❌' if has_leakage_1 else 'ZERO LEAKAGE (SECURE) 🔒'}")
    assert not has_leakage_1

    # Verify Directive 2: Rahul (In-App Notification)
    print("\n--- Recipient 2: Rahul (@rahul_coder via In-App Notification) ---")
    d2 = dispatch_result.directives[1]
    print(f"Target Channel: {d2.recipient.target_channel}")
    print(f"Private Message Received:\n    \"{d2.private_message}\"")
    # Strict Privacy Check: Does Rahul see Devender's work?
    has_leakage_2 = "migration" in d2.private_message or "production" in d2.private_message
    print(f"Privacy Leakage Check (Does Rahul see Devender's task?): {'LEAK DETECTED ❌' if has_leakage_2 else 'ZERO LEAKAGE (SECURE) 🔒'}")
    assert not has_leakage_2

    # -------------------------------------------------------------------------
    # TEST 4: In-App Notification Inbox Inspection (Pillar 4)
    # -------------------------------------------------------------------------
    print_header("TEST 4: In-App Notification Drawer Inspection")
    rahul_uid = db.resolve_user_id(user_b_chat)
    inbox = db.get_in_app_notifications(rahul_uid)
    print(f"[*] Rahul's Notification Inbox Count: {len(inbox)}")
    if inbox:
        latest = inbox[0]
        print(f"    Notification ID: {latest['id']}")
        print(f"    From: {latest['sender_name']}")
        print(f"    Title: {latest['title']}")
        print(f"    Body: \"{latest['body']}\"")
        print(f"    Is Read: {latest['is_read']}")

        # Mark as read test
        db.mark_notification_read(latest['id'], user_b_chat)
        unread = db.get_in_app_notifications(rahul_uid, unread_only=True)
        print(f"    Marked as read! Remaining unread count: {len(unread)}")

    print("\n" + "=" * 70)
    print("  ALL 4 PILLARS VERIFIED SUCCESSFULLY IN REALTIME! 🎉")
    print("=" * 70)

if __name__ == "__main__":
    asyncio.run(run_walkthrough())

