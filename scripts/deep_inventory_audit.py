import os
import re
import ast
import json

ROOT_DIR = os.path.abspath(os.path.dirname(os.path.dirname(__file__)))
IGNORE_DIRS = {'.git', 'venv', '__pycache__', '.pytest_cache', '.ruff_cache', 'scratch'}

findings = []

def add_finding(category_id, category_name, file_path, line_no, func_name, code_snippet, reason_exists, risk, classification, recommended_action):
    findings.append({
        "phase1_item": category_id,
        "category_name": category_name,
        "file_path": file_path,
        "line": line_no,
        "function": func_name,
        "code_snippet": code_snippet.strip()[:200],
        "why_it_exists": reason_exists,
        "risk_level": risk,
        "classification": classification,
        "recommended_action": recommended_action
    })

def scan_codebase():
    py_files = []
    for root, dirs, files in os.walk(ROOT_DIR):
        dirs[:] = [d for d in dirs if d not in IGNORE_DIRS]
        for f in files:
            if f.endswith('.py'):
                py_files.append(os.path.join(root, f))

    for filepath in sorted(py_files):
        rel = os.path.relpath(filepath, ROOT_DIR)
        with open(filepath, 'r', encoding='utf-8', errors='ignore') as f:
            lines = f.readlines()

        for idx, line in enumerate(lines, start=1):
            l_strip = line.strip()
            l_low = l_strip.lower()

            # 1. Regex calls
            if re.search(r'\bre\.(search|match|findall|sub|compile|split)\b', line):
                # Classify whether this is KEEP (e.g. security/sanitization/markdown/html stripping) or REPLACE/REMOVE
                is_safe_formatting = any(term in l_low for term in [
                    'html', 'markdown', '<pre>', '<code>', '<b>', '<i>', '<[^>]+>', 'sanitize',
                    're.sub(r"[^a-zA-Z0-9', 'uuid', 'isoformat', 'bearer', 'split', 'escape'
                ])
                is_security_auth = any(term in l_low for term in [
                    'email', 'github_pat', 'otp', 'token', 'auth', 'secret', 'password', 'bearer'
                ])
                is_nlp_meaning = any(term in l_low for term in [
                    'cancel', 'confirm', 'baje', 'shaam', 'subah', 'meeting', 'reminder', 'today', 'kal',
                    'parso', 'yes', 'haan', 'nahi', 'ticket', 'flight', 'agenda', 'free', 'busy'
                ])
                
                if is_security_auth and not is_nlp_meaning:
                    add_finding(1, "Regular Expression", rel, idx, "module", l_strip,
                                "Input validation / auth token / security check", "High if removed", "KEEP",
                                "Keep essential security and format validation")
                elif is_safe_formatting and not is_nlp_meaning:
                    add_finding(1, "Regular Expression", rel, idx, "module", l_strip,
                                "Text formatting / HTML cleaning / markdown conversion", "Medium if removed", "KEEP",
                                "Keep deterministic markup formatting")
                elif is_nlp_meaning:
                    add_finding(1, "Regular Expression", rel, idx, "module", l_strip,
                                "Brittle natural language regex interceptor / intent extractor", "High if retained (causes semantic misclassification)", "REPLACE",
                                "Replace with structured LLM / Pydantic natural language reasoning")
                else:
                    add_finding(1, "Regular Expression", rel, idx, "module", l_strip,
                                "String extraction / pattern matching", "Low/Medium", "REVIEW",
                                "Audit usage and preserve if deterministic")

            # 2. Hardcoded keyword dictionaries / lists
            if any(term in l_low for term in [
                'persona_words =', 'hinglish_words =', '_fallback_market_data =', 'city_spell_map =',
                'weekday_patterns =', 'currency_aliases =', 'weekday_aliases =', 'filler_words =',
                'supported_keywords =', 'hindi_yes =', 'hindi_no =', 'structural_confirm_commands =',
                'structural_cancel_commands ='
            ]):
                if 'structural_' in l_low:
                    add_finding(2, "Hardcoded Keyword Dictionaries", rel, idx, "module", l_strip,
                                "Exact button/slash deterministic commands", "Low", "KEEP",
                                "Keep single-word explicit slash/button commands as fallbacks")
                elif 'city_spell_map' in l_low or '_fallback_market_data' in l_low:
                    add_finding(8, "Hardcoded City/Market Data", rel, idx, "module", l_strip,
                                "Hardcoded static market/city table", "High (stale/incomplete static data)", "REPLACE",
                                "Replace with dynamic tool search (e.g. web search or dynamic market query)")
                elif 'weekday_patterns' in l_low or 'weekday_aliases' in l_low:
                    add_finding(6, "Hardcoded Date/Time Patterns", rel, idx, "module", l_strip,
                                "Hardcoded weekday pattern matcher", "High (brittle temporal parsing)", "REPLACE",
                                "Use LLM / standard dateutil/timeutil IST resolution")
                elif 'hinglish_words' in l_low or 'hindi_yes' in l_low or 'hindi_no' in l_low:
                    add_finding(5, "Hardcoded Language Keywords", rel, idx, "module", l_strip,
                                "Static multilingual vocabulary lists", "High (misses rich dialects and slang)", "REPLACE",
                                "Rely on LLM multilingual semantic understanding")

            # 4. Confirmation / Cancellation hardcoding
            if any(term in l_low for term in ['yes_no(', 'classify_yes_no_any_language', 'parse_confirmation_and_remainder']):
                add_finding(4, "Confirmation/Cancellation Logic", rel, idx, "module", l_strip,
                            "Pre-LLM binary intent gate", "Medium", "REVIEW",
                            "Verify if in legacy path or active agent loop; ensure active loop uses LLM")

            # 10. Fallback responses inventing success or facts
            if any(term in l_low for term in ['successfully complete ho gaya', 'action successfully complete', 'created successfully', 'confirmed and processed']):
                if 'return' in l_low or '=' in l_low:
                    add_finding(10, "Hardcoded Fallback Responses", rel, idx, "module", l_strip,
                                "Canned success string without verified tool result execution", "High (hallucination / fake success)", "REMOVE",
                                "Ensure verifier checks actual tool execution results before claiming success")

            # 11. Conflicting / Duplicated prompts
            if 'system_prompt' in l_low or 'runtime_system_prompt' in l_low or 'build_runtime_system_prompt' in l_low:
                add_finding(11, "Prompt Architecture", rel, idx, "module", l_strip,
                            "System prompt definition / assembly", "Medium", "REVIEW",
                            "Centralize in agent/prompt.py to prevent contradictory prompt injection")

    print(f"Total findings recorded: {len(findings)}")
    out_file = os.path.join(ROOT_DIR, 'scripts', 'deep_inventory_results.json')
    with open(out_file, 'w', encoding='utf-8') as f:
        json.dump(findings, f, indent=2)
    print(f"Written to {out_file}")

if __name__ == '__main__':
    scan_codebase()

