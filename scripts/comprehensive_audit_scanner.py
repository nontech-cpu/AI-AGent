import ast
import os
import re
import glob
import json

ROOT_DIR = os.path.abspath(os.path.dirname(os.path.dirname(__file__)))

IGNORE_DIRS = {'.git', 'venv', '__pycache__', '.pytest_cache', '.ruff_cache', 'scratch'}

REGEX_CALL_PATTERN = re.compile(r'\bre\.(search|match|findall|finditer|sub|subn|split|compile)\b')

def scan_file(filepath):
    rel_path = os.path.relpath(filepath, ROOT_DIR)
    findings = []
    
    try:
        with open(filepath, 'r', encoding='utf-8', errors='ignore') as f:
            lines = f.readlines()
            content = ''.join(lines)
    except Exception as e:
        return rel_path, [{'type': 'read_error', 'error': str(e)}]

    # 1. Regex calls scan
    for idx, line in enumerate(lines, start=1):
        for m in REGEX_CALL_PATTERN.finditer(line):
            fn_name = m.group(1)
            findings.append({
                'category': 'regex',
                'line': idx,
                'snippet': line.strip()[:160],
                'detail': f're.{fn_name}'
            })

    # 2. AST parsing for dictionaries, lists, intent detection, system prompts
    try:
        tree = ast.parse(content, filename=rel_path)
    except SyntaxError:
        tree = None

    class CodeVisitor(ast.NodeVisitor):
        def __init__(self):
            self.current_scope = []

        def visit_FunctionDef(self, node):
            self.current_scope.append(node.name)
            self.generic_visit(node)
            self.current_scope.pop()

        def visit_AsyncFunctionDef(self, node):
            self.current_scope.append(node.name)
            self.generic_visit(node)
            self.current_scope.pop()

        def visit_ClassDef(self, node):
            self.current_scope.append(node.name)
            self.generic_visit(node)
            self.current_scope.pop()

        def visit_Assign(self, node):
            scope_str = " -> ".join(self.current_scope) or "module"
            for target in node.targets:
                target_name = ""
                if isinstance(target, ast.Name):
                    target_name = target.id
                elif isinstance(target, ast.Attribute):
                    target_name = target.attr

                target_lower = target_name.lower()
                
                # Check for keyword dictionaries/sets/lists
                if any(k in target_lower for k in [
                    'intent', 'pattern', 'keyword', 'command', 'synonym', 'mapping',
                    'action', 'fallback', 'words', 'phrases', 'regex', 'filter', 'verbs',
                    'confirm', 'cancel', 'reject', 'status', 'city', 'cities', 'restaurant',
                    'hotel', 'location', 'travel', 'hinglish', 'hindi', 'alias', 'typo'
                ]):
                    # Check if value is a dict, list, set or tuple
                    if isinstance(node.value, (ast.Dict, ast.List, ast.Set, ast.Tuple)):
                        count = len(node.value.keys) if isinstance(node.value, ast.Dict) else len(node.value.elts)
                        findings.append({
                            'category': 'hardcoded_data_structure',
                            'line': node.lineno,
                            'scope': scope_str,
                            'name': target_name,
                            'size': count,
                            'snippet': lines[node.lineno-1].strip()[:160]
                        })
            self.generic_visit(node)

        def visit_If(self, node):
            # Check for hardcoded string branch routing
            scope_str = " -> ".join(self.current_scope) or "module"
            cond_str = ast.unparse(node.test) if hasattr(ast, 'unparse') else ""
            cond_lower = cond_str.lower()
            if any(k in cond_lower for k in ['in clean', 'in text', 'in user_text', 'in message', 'in low', '.startswith', '.endswith', 'in clean_lower']):
                if any(kw in cond_lower for kw in ['cancel', 'confirm', 'yes', 'no', 'meeting', 'reminder', 'delete', 'update', 'baje', 'today', 'kal', 'notion', 'github', 'mail', 'email']):
                    findings.append({
                        'category': 'hardcoded_if_branch',
                        'line': node.lineno,
                        'scope': scope_str,
                        'condition': cond_str[:120],
                        'snippet': lines[node.lineno-1].strip()[:160]
                    })
            self.generic_visit(node)

    if tree:
        visitor = CodeVisitor()
        visitor.visit(tree)

    return rel_path, findings

def main():
    all_findings = {}
    py_files = []
    other_files = []
    for root, dirs, files in os.walk(ROOT_DIR):
        dirs[:] = [d for d in dirs if d not in IGNORE_DIRS]
        for f in files:
            p = os.path.join(root, f)
            if f.endswith('.py'):
                py_files.append(p)
            elif f.endswith(('.json', '.yaml', '.yml', '.md')):
                other_files.append(p)

    print(f"Scanning {len(py_files)} Python files and {len(other_files)} config/doc files...")
    
    total_regex = 0
    total_ds = 0
    total_branches = 0
    
    for pf in py_files:
        rel_path, findings = scan_file(pf)
        if findings:
            all_findings[rel_path] = findings
            for find in findings:
                if find['category'] == 'regex':
                    total_regex += 1
                elif find['category'] == 'hardcoded_data_structure':
                    total_ds += 1
                elif find['category'] == 'hardcoded_if_branch':
                    total_branches += 1

    summary = {
        'total_python_files': len(py_files),
        'total_config_files': len(other_files),
        'files_with_findings': len(all_findings),
        'total_regex_occurrences': total_regex,
        'total_hardcoded_data_structures': total_ds,
        'total_hardcoded_if_branches': total_branches
    }
    print("SCAN COMPLETE:")
    print(json.dumps(summary, indent=2))
    
    out_path = os.path.join(ROOT_DIR, 'scripts', 'comprehensive_audit_findings.json')
    with open(out_path, 'w', encoding='utf-8') as f:
        json.dump({'summary': summary, 'findings': all_findings}, f, indent=2)
    print(f"Saved full findings to {out_path}")

if __name__ == '__main__':
    main()

