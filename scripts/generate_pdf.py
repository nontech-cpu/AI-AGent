import os
import subprocess
import re

md_path = r"c:\Users\neera\OneDrive\ai agent\ai-agent\SAPTIC_AI_UI_UX_SPECIFICATION.md"
html_path = r"c:\Users\neera\OneDrive\ai agent\ai-agent\SAPTIC_AI_UI_UX_SPECIFICATION.html"
pdf_path = r"c:\Users\neera\OneDrive\ai agent\ai-agent\SAPTIC_AI_UI_UX_SPECIFICATION.pdf"

with open(md_path, "r", encoding="utf-8") as f:
    md_content = f.read()

# Simple markdown to HTML conversion for headers, tables, code, lists, and formatting
def md_to_html(text):
    lines = text.split("\n")
    html_lines = []
    in_table = False
    in_code = False
    
    for line in lines:
        if line.startswith("```"):
            if in_code:
                html_lines.append("</code></pre>")
                in_code = False
            else:
                lang = line[3:].strip()
                html_lines.append(f"<pre><code class='{lang}'>")
                in_code = True
            continue
        if in_code:
            html_lines.append(line.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))
            continue
            
        if line.startswith("# "):
            html_lines.append(f"<h1 class='doc-title'>{line[2:].strip()}</h1>")
            continue
        if line.startswith("## "):
            html_lines.append(f"<h2>{line[3:].strip()}</h2>")
            continue
        if line.startswith("### "):
            html_lines.append(f"<h3>{line[4:].strip()}</h3>")
            continue
        if line.startswith("---"):
            html_lines.append("<hr/>")
            continue
            
        # Tables
        if line.strip().startswith("|") and line.strip().endswith("|"):
            cells = [c.strip() for c in line.strip().split("|")[1:-1]]
            if all(set(c).issubset({"-", ":", " "}) for c in cells if c):
                continue
            if not in_table:
                html_lines.append("<div class='table-container'><table>")
                html_lines.append("<thead><tr>" + "".join(f"<th>{c}</th>" for c in cells) + "</tr></thead><tbody>")
                in_table = True
            else:
                html_lines.append("<tr>" + "".join(f"<td>{c}</td>" for c in cells) + "</tr>")
            continue
        elif in_table:
            html_lines.append("</tbody></table></div>")
            in_table = False
            
        # Lists
        if re.match(r"^\s*-\s+", line):
            content = re.sub(r"^\s*-\s+", "", line)
            html_lines.append(f"<li>{content}</li>")
            continue
        if re.match(r"^\s*\d+\.\s+", line):
            content = re.sub(r"^\s*\d+\.\s+", "", line)
            html_lines.append(f"<li>{content}</li>")
            continue
            
        if line.strip():
            html_lines.append(f"<p>{line.strip()}</p>")
        else:
            html_lines.append("<br/>")
            
    if in_table:
        html_lines.append("</tbody></table></div>")
    if in_code:
        html_lines.append("</code></pre>")
        
    out = "\n".join(html_lines)
    # Inline formatting
    out = re.sub(r"\*\*(.*?)\*\*", r"<strong>\1</strong>", out)
    out = re.sub(r"\*(.*?)\*", r"<em>\1</em>", out)
    out = re.sub(r"`([^`]+)`", r"<code>\1</code>", out)
    return out

body_html = md_to_html(md_content)

styled_html = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<title>SapticAI — UI/UX Specification</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&family=Space+Grotesk:wght@500;600;700&display=swap" rel="stylesheet">
<style>
  @page {{
    size: A4;
    margin: 20mm 16mm 20mm 16mm;
  }}
  body {{
    font-family: 'Inter', -apple-system, BlinkMacSystemFont, sans-serif;
    color: #1e293b;
    background: #ffffff;
    line-height: 1.6;
    font-size: 13px;
    padding: 0;
    margin: 0;
  }}
  .doc-title {{
    font-family: 'Space Grotesk', sans-serif;
    color: #0f172a;
    font-size: 24px;
    font-weight: 700;
    border-bottom: 2px solid #0f172a;
    padding-bottom: 8px;
    margin-top: 0;
  }}
  h2 {{
    font-family: 'Space Grotesk', sans-serif;
    color: #0f172a;
    font-size: 16px;
    font-weight: 700;
    border-bottom: 1px solid #e2e8f0;
    padding-bottom: 4px;
    margin-top: 24px;
    page-break-after: avoid;
  }}
  h3 {{
    font-family: 'Space Grotesk', sans-serif;
    color: #1e293b;
    font-size: 14px;
    font-weight: 600;
    margin-top: 16px;
    page-break-after: avoid;
  }}
  p {{
    margin: 6px 0;
  }}
  li {{
    margin: 4px 0;
  }}
  code {{
    font-family: 'Consolas', 'Courier New', monospace;
    background: #f1f5f9;
    padding: 2px 5px;
    border-radius: 4px;
    font-size: 11.5px;
    color: #0f172a;
    border: 1px solid #e2e8f0;
  }}
  pre {{
    background: #0f172a;
    color: #f8fafc;
    padding: 12px;
    border-radius: 8px;
    font-size: 11px;
    overflow-x: auto;
    page-break-inside: avoid;
  }}
  pre code {{
    background: transparent;
    color: inherit;
    border: none;
    padding: 0;
  }}
  .table-container {{
    margin: 12px 0;
    width: 100%;
    overflow-x: auto;
    page-break-inside: avoid;
  }}
  table {{
    width: 100%;
    border-collapse: collapse;
    font-size: 11.5px;
  }}
  th {{
    background: #0f172a;
    color: #ffffff;
    font-family: 'Space Grotesk', sans-serif;
    font-weight: 600;
    text-align: left;
    padding: 8px 10px;
    border: 1px solid #0f172a;
  }}
  td {{
    padding: 6px 10px;
    border: 1px solid #cbd5e1;
  }}
  tr:nth-child(even) {{
    background: #f8fafc;
  }}
  hr {{
    border: none;
    border-top: 1px solid #e2e8f0;
    margin: 18px 0;
  }}
  .header-badge {{
    display: inline-block;
    background: #0f172a;
    color: #ffffff;
    padding: 3px 8px;
    border-radius: 4px;
    font-size: 10px;
    font-family: 'Space Grotesk', sans-serif;
    font-weight: 700;
    margin-bottom: 8px;
  }}
</style>
</head>
<body>
  <div class="header-badge">SAPTIC AI EXECUTIVE SPECIFICATION</div>
  {body_html}
</body>
</html>"""

with open(html_path, "w", encoding="utf-8") as f:
    f.write(styled_html)

print("Wrote HTML file:", html_path)

chrome_exe = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
if not os.path.exists(chrome_exe):
    chrome_exe = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"

cmd = [
    chrome_exe,
    "--headless",
    "--disable-gpu",
    "--no-pdf-header-footer",
    f"--print-to-pdf={pdf_path}",
    html_path
]

res = subprocess.run(cmd, capture_output=True, text=True)
if os.path.exists(pdf_path):
    print("SUCCESS: PDF created at", pdf_path, "Size:", os.path.getsize(pdf_path), "bytes")
else:
    print("FAILED to create PDF. Stderr:", res.stderr)

