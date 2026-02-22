#!/usr/bin/env python3
"""Unified converter for Claude Code (JSONL) and Claude Web (JSON) sessions to PDF."""

import json
import re
import sys
import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path

CONFIG_PATH = os.path.expanduser("~/.claude_session_converter.json")

# ─── Helpers ────────────────────────────────────────────────────────────────────

def strip_emojis(text):
    """Remove emoji and other problematic Unicode characters for LaTeX."""
    emoji_pattern = re.compile(
        "["
        "\U0001F600-\U0001F64F"
        "\U0001F300-\U0001F5FF"
        "\U0001F680-\U0001F6FF"
        "\U0001F1E0-\U0001F1FF"
        "\U00002702-\U000027B0"
        "\U000024C2-\U0001F251"
        "\U0001f926-\U0001f937"
        "\U00010000-\U0010ffff"
        "\u2640-\u2642"
        "\u2600-\u2B55"
        "\u200d"
        "\u23cf"
        "\u23e9"
        "\u231a"
        "\ufe0f"
        "\u3030"
        "\u2705\u2714\u274C\u274E\u2728\u2b50"
        "]+",
        flags=re.UNICODE,
    )
    return emoji_pattern.sub("", text)


def clean_latex_problematic(text):
    """Clean sequences that are problematic for LaTeX rendering."""
    text = text.replace("\\n", "\n")
    text = text.replace("\\t", "    ")
    return text


def escape_latex_commands(text):
    """Escape or replace LaTeX commands that pandoc cannot handle.

    Converts common LaTeX commands to plain text equivalents:
    - \\ac{FINDS} → FINDS
    - \\cite{key} → [key]
    - \\ref{label} → label
    - \\kicite{key}{author}{year} → [key] (author, year)
    Also handles bare commands (without arguments) and project-specific commands.
    """
    # Handle \kicite{key}{author}{year}
    text = re.sub(r'\\kicite\{([^}]+)\}\{([^}]+)\}\{([^}]+)\}', r'[\1] (\2, \3)', text)

    # Handle \ac{ACRONYM} (acronym package)
    text = re.sub(r'\\ac\{([^}]+)\}', r'\1', text)

    # Handle \cite{key}
    text = re.sub(r'\\cite\{([^}]+)\}', r'[\1]', text)

    # Handle \ref{label}
    text = re.sub(r'\\ref\{([^}]+)\}', r'\1', text)

    # Handle \label{name}
    text = re.sub(r'\\label\{[^}]+\}', '', text)

    # Handle remaining \command{arg} patterns (generic fallback)
    # If arg is empty (e.g. \sn{}), keep the command name; otherwise keep the arg
    def _replace_cmd(m):
        return m.group(2) if m.group(2) else m.group(1)
    text = re.sub(r'\\([a-zA-Z]+)\{([^}]*)\}', _replace_cmd, text)

    # Handle bare \command without arguments (e.g. \kicite, \sn, \zb)
    # Only match \word NOT followed by { to avoid double-processing
    text = re.sub(r'\\([a-zA-Z]{2,})(?![{a-zA-Z])', r'\1', text)

    return text


def clean_system_tags(text):
    """Remove system tags like <ide_opened_file>, <system-reminder> etc."""
    text = re.sub(r"<ide_opened_file>.*?</ide_opened_file>\s*", "", text, flags=re.DOTALL)
    text = re.sub(r"<system-reminder>.*?</system-reminder>\s*", "", text, flags=re.DOTALL)
    text = re.sub(r"<ide_selection>.*?</ide_selection>\s*", "", text, flags=re.DOTALL)
    text = re.sub(r"\[Request interrupted by user.*?\]", "", text)
    text = strip_emojis(text)
    text = clean_latex_problematic(text)
    text = escape_latex_commands(text)
    return text.strip()


def format_timestamp(ts_str):
    """Format ISO timestamp to readable German format."""
    try:
        dt = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
        return dt.strftime("%d.%m.%Y %H:%M:%S")
    except Exception:
        return ts_str


def ensure_markdown_breaks(text):
    """Ensure blank lines before markdown block elements for proper pandoc rendering.

    User messages often have single newlines before lists, headers, or code blocks.
    Pandoc needs a blank line before these to recognize them as block elements.
    """
    lines = text.split("\n")
    result = []
    block_re = re.compile(r"^(\s*[-*+]\s|#{1,6}\s|\d+\.\s|```|>\s)")

    for i, line in enumerate(lines):
        if i > 0 and block_re.match(line) and result and result[-1].strip():
            result.append("")
        result.append(line)

    return "\n".join(result)


def sanitize_filename(name):
    """Convert a title to a safe filename."""
    name = strip_emojis(name)
    name = re.sub(r"[^\w\s\-]", "", name)
    name = re.sub(r"\s+", "_", name.strip())
    return name[:120] if name else "session"


# ─── Claude Code (JSONL) parser ────────────────────────────────────────────────

MAX_DETAIL_LINES = 30


def _truncate_code(text, max_lines=MAX_DETAIL_LINES):
    """Truncate code to max_lines, adding a note if truncated."""
    lines = text.splitlines()
    if len(lines) <= max_lines:
        return text
    return "\n".join(lines[:max_lines]) + f"\n... ({len(lines) - max_lines} weitere Zeilen)"


def _fence(code):
    """Wrap code in a fenced block, using tildes to avoid backtick conflicts."""
    return f"~~~\n{code}\n~~~"


def extract_text_from_content(content):
    """Extract readable text, tool calls, changes, and attachments from content."""
    texts = []
    tool_calls = []
    changes = []      # Edit/Write details rendered separately from tool list
    attachments = []

    if isinstance(content, str):
        return clean_system_tags(content), [], [], []

    for block in content:
        if isinstance(block, str):
            cleaned = clean_system_tags(block)
            if cleaned:
                texts.append(cleaned)
        elif isinstance(block, dict):
            btype = block.get("type", "")
            if btype == "text":
                cleaned = clean_system_tags(block.get("text", ""))
                if cleaned:
                    texts.append(cleaned)
            elif btype == "tool_use":
                tool_name = block.get("name", "Unknown")
                tool_input = block.get("input", {})
                summary = f"**Tool: {tool_name}**"
                if tool_name == "Edit":
                    fpath = tool_input.get("file_path", "")
                    summary += f" - `{fpath}`"
                    old = tool_input.get("old_string", "")
                    new = tool_input.get("new_string", "")
                    if old or new:
                        changes.append({"action": "Edit", "file": fpath,
                                        "old": old, "new": new})
                elif tool_name == "Write":
                    fpath = tool_input.get("file_path", "")
                    summary += f" - `{fpath}`"
                    wc = tool_input.get("content", "")
                    if wc:
                        changes.append({"action": "Write", "file": fpath,
                                        "content": wc})
                elif tool_name == "Read":
                    summary += f" - `{tool_input.get('file_path', '')}`"
                elif tool_name == "Bash":
                    cmd = tool_input.get("command", "")
                    if len(cmd) > 120:
                        cmd = cmd[:120] + "..."
                    summary += f" - `{cmd}`"
                elif tool_name == "Grep":
                    summary += f" - Pattern: `{tool_input.get('pattern', '')}`"
                elif tool_name == "Glob":
                    summary += f" - `{tool_input.get('pattern', '')}`"
                elif tool_name == "WebFetch":
                    summary += f" - `{tool_input.get('url', '')}`"
                elif tool_name == "Task":
                    summary += f" - {tool_input.get('description', '')}"
                tool_calls.append(summary)
            elif btype == "image":
                source = block.get("source", {})
                media = source.get("media_type", "image")
                attachments.append({"type": "image", "media_type": media})
            elif btype in ("tool_result", "thinking"):
                pass

    return "\n\n".join(texts), tool_calls, changes, attachments


def parse_jsonl_session(filepath):
    """Parse a Claude Code JSONL session file into the unified structure."""
    messages = []
    session_info = {}
    first_timestamp = None

    with open(filepath, "r") as f:
        for line in f:
            try:
                obj = json.loads(line.strip())
            except json.JSONDecodeError:
                continue

            msg_type = obj.get("type", "")

            if msg_type == "user":
                timestamp = obj.get("timestamp", "")
                if not first_timestamp and timestamp:
                    first_timestamp = timestamp
                content = obj.get("message", {}).get("content", [])
                text, tools, chg, atts = extract_text_from_content(content)
                if text or atts:
                    if not session_info:
                        session_info = {
                            "branch": obj.get("gitBranch", ""),
                            "version": obj.get("version", ""),
                            "cwd": obj.get("cwd", ""),
                            "sessionId": obj.get("sessionId", ""),
                            "model": obj.get("model", ""),
                        }
                    messages.append(
                        {"role": "user", "text": text, "tools": tools,
                         "changes": chg, "attachments": atts, "timestamp": timestamp}
                    )

            elif msg_type == "assistant":
                timestamp = obj.get("timestamp", "")
                content = obj.get("message", {}).get("content", [])
                text, tools, chg, atts = extract_text_from_content(content)
                if text or tools or chg:
                    if messages and messages[-1]["role"] == "assistant":
                        if text:
                            messages[-1]["text"] += "\n\n" + text
                        messages[-1]["tools"].extend(tools)
                        messages[-1]["changes"].extend(chg)
                    else:
                        messages.append(
                            {"role": "assistant", "text": text, "tools": tools,
                             "changes": chg, "attachments": [], "timestamp": timestamp}
                        )

    if not messages:
        return None

    # Derive title from first user message
    first_user = next((m["text"] for m in messages if m["role"] == "user"), "")
    title = first_user[:80].split("\n")[0].strip()
    if not title:
        title = Path(filepath).stem[:12]

    return {
        "title": title,
        "source": "claude-code",
        "model": session_info.get("model", ""),
        "created_at": first_timestamp or "",
        "session_info": session_info,
        "messages": messages,
        "filepath": str(filepath),
    }


# ─── Claude Web (JSON) parser ──────────────────────────────────────────────────

def parse_web_session(filepath):
    """Parse a Claude Web JSON session file into the unified structure."""
    with open(filepath, "r") as f:
        data = json.load(f)

    title = data.get("name", Path(filepath).stem)
    summary = data.get("summary", "")
    model = data.get("model", "")
    created_at = data.get("created_at", "")
    chat_messages = data.get("chat_messages", [])

    messages = []
    for msg in chat_messages:
        sender = msg.get("sender", "")
        if sender not in ("human", "assistant"):
            continue

        role = "user" if sender == "human" else "assistant"
        timestamp = msg.get("created_at", "")
        content_blocks = msg.get("content", [])

        texts = []
        for block in content_blocks:
            if not isinstance(block, dict):
                continue
            btype = block.get("type", "")
            if btype == "text":
                raw = block.get("text", "")
                cleaned = clean_system_tags(raw)
                if cleaned:
                    texts.append(cleaned)
            # Skip thinking blocks

        # Extract attachments
        atts = []
        for att in msg.get("attachments", []):
            atts.append({
                "type": "file",
                "file_name": att.get("file_name", ""),
                "file_type": att.get("file_type", ""),
                "file_size": att.get("file_size", 0),
                "extracted_content": att.get("extracted_content", ""),
            })

        text = "\n\n".join(texts)
        if not text and not atts:
            continue

        # Merge consecutive assistant messages
        if messages and messages[-1]["role"] == "assistant" and role == "assistant":
            messages[-1]["text"] += "\n\n" + text
        else:
            messages.append({"role": role, "text": text, "tools": [],
                             "attachments": atts, "timestamp": timestamp})

    if not messages:
        return None

    return {
        "title": title,
        "source": "claude-web",
        "model": model,
        "created_at": created_at,
        "summary": summary,
        "session_info": {},
        "messages": messages,
        "filepath": str(filepath),
    }


# ─── Markdown generation ───────────────────────────────────────────────────────

def to_markdown(session, custom_title=None):
    """Convert a unified session dict to Markdown with YAML front matter."""
    title = custom_title or session["title"]
    source_label = "Claude Code" if session["source"] == "claude-code" else "Claude Web"
    messages = session["messages"]

    lines = []

    # YAML front matter
    safe_title = title.replace('"', '\\"')
    lines.append("---")
    lines.append(f'title: "{safe_title}"')
    lines.append(f"subtitle: {source_label} Session")
    date_str = ""
    if session["created_at"]:
        date_str = format_timestamp(session["created_at"])
    if not date_str:
        date_str = datetime.now().strftime("%d.%m.%Y")
    lines.append(f"date: {date_str}")
    lines.append("geometry: margin=2.5cm")
    lines.append("fontsize: 11pt")
    lines.append("toc: true")
    lines.append("toc-title: Inhaltsverzeichnis")
    lines.append("header-includes:")
    lines.append("  - \\usepackage{fancyhdr}")
    lines.append("  - \\pagestyle{fancy}")
    lines.append(f"  - \\fancyhead[L]{{{source_label} Session}}")
    lines.append("  - \\fancyhead[R]{FINDS Projekt}")
    lines.append("  - \\usepackage{xcolor}")
    lines.append("  - \\definecolor{usercolor}{RGB}{0,102,204}")
    lines.append("  - \\definecolor{assistantcolor}{RGB}{34,139,34}")
    lines.append("---")
    lines.append("")

    # Summary (Claude Web only)
    summary = session.get("summary", "")
    if summary:
        lines.append("## Zusammenfassung")
        lines.append("")
        lines.append(ensure_markdown_breaks(clean_system_tags(summary)))
        lines.append("")

    # Session info (Claude Code only)
    si = session.get("session_info", {})
    if si and any(si.get(k) for k in ("sessionId", "branch", "cwd", "version")):
        lines.append("## Session-Info")
        lines.append("")
        lines.append("| Eigenschaft | Wert |")
        lines.append("|-------------|------|")
        if si.get("sessionId"):
            lines.append(f"| Session-ID | `{si['sessionId']}` |")
        if si.get("branch"):
            lines.append(f"| Git Branch | `{si['branch']}` |")
        if si.get("cwd"):
            lines.append(f"| Arbeitsverzeichnis | `{si['cwd']}` |")
        if si.get("version"):
            lines.append(f"| Claude Code Version | `{si['version']}` |")
        lines.append("")

    if session.get("model"):
        lines.append(f"**Modell:** `{session['model']}`")
        lines.append("")

    lines.append("---")
    lines.append("")
    lines.append("## Konversation")
    lines.append("")

    msg_num = 0
    for msg in messages:
        msg_num += 1
        role_label = "Benutzer" if msg["role"] == "user" else "Claude"
        timestamp = format_timestamp(msg["timestamp"]) if msg["timestamp"] else ""

        lines.append(f"### {role_label} #{msg_num}" + (f" ({timestamp})" if timestamp else ""))
        lines.append("")

        if msg["text"]:
            lines.append(ensure_markdown_breaks(msg["text"]))
            lines.append("")

        if msg.get("attachments"):
            for att in msg["attachments"]:
                if att.get("type") == "image":
                    media = att.get("media_type", "image")
                    lines.append(f"> **Anhang:** Bild ({media})")
                    lines.append("")
                elif att.get("type") == "file":
                    name = att.get("file_name") or "Unbenannt"
                    ftype = att.get("file_type", "")
                    size = att.get("file_size", 0)
                    label = f"{name}" if name else ftype
                    if size:
                        label += f" ({size} Bytes)"
                    lines.append(f"> **Anhang:** {label}")
                    lines.append(">")
                    ec = att.get("extracted_content", "")
                    if ec:
                        lines.append("> *Extrahierter Inhalt:*")
                        lines.append(">")
                        for ec_line in ec.splitlines():
                            lines.append(f"> {ec_line}")
                        lines.append("")

        if msg.get("tools"):
            lines.append("*Verwendete Tools:*")
            lines.append("")
            for tool in msg["tools"]:
                lines.append(f"- {tool}")
            lines.append("")

        if msg.get("changes"):
            lines.append("*Aenderungen:*")
            lines.append("")
            for chg in msg["changes"]:
                fpath = chg.get("file", "")
                if chg["action"] == "Edit":
                    lines.append(f"**Edit** `{fpath}`")
                    lines.append("")
                    old = chg.get("old", "")
                    new = chg.get("new", "")
                    if old:
                        lines.append("Ersetzt:")
                        lines.append("")
                        lines.append(_fence(_truncate_code(old)))
                        lines.append("")
                    if new:
                        lines.append("Durch:")
                        lines.append("")
                        lines.append(_fence(_truncate_code(new)))
                        lines.append("")
                elif chg["action"] == "Write":
                    lines.append(f"**Write** `{fpath}`")
                    lines.append("")
                    lines.append(_fence(_truncate_code(chg.get("content", ""))))
                    lines.append("")

        lines.append("---")
        lines.append("")

    return "\n".join(lines)


# ─── Configuration ──────────────────────────────────────────────────────────────

def load_config():
    """Load saved config or return None."""
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r") as f:
                return json.load(f)
        except (json.JSONDecodeError, OSError):
            pass
    return None


def save_config(config):
    """Save config to disk."""
    with open(CONFIG_PATH, "w") as f:
        json.dump(config, f, indent=2)
    print(f"Konfiguration gespeichert: {CONFIG_PATH}")


def run_setup():
    """Interactive setup: choose project and directories."""
    projects_dir = os.path.expanduser("~/.claude/projects")
    if not os.path.isdir(projects_dir):
        print(f"Fehler: {projects_dir} existiert nicht.")
        sys.exit(1)

    # List projects
    entries = sorted(
        [e for e in os.listdir(projects_dir) if os.path.isdir(os.path.join(projects_dir, e))]
    )
    if not entries:
        print("Keine Projekte gefunden.")
        sys.exit(1)

    print("\n=== Claude Session Converter — Setup ===\n")
    print("Verfuegbare Claude Code Projekte:\n")
    for i, name in enumerate(entries, 1):
        # Show the decoded path for readability
        decoded = "/" + name.lstrip("-").replace("-", "/")
        print(f"  [{i}] {decoded}")

    print()
    while True:
        choice = input("Projekt waehlen (Nummer): ").strip()
        try:
            idx = int(choice) - 1
            if 0 <= idx < len(entries):
                break
        except ValueError:
            pass
        print("Ungueltige Eingabe.")

    claude_code_project = os.path.join(projects_dir, entries[idx])

    # Web JSON dir
    default_web = "ProjektDoku/literatur/fluechtige_quellen/ki_chats"
    web_dir = input(f"Verzeichnis fuer Web-JSONs [{default_web}]: ").strip() or default_web

    # Output dir
    default_out = web_dir
    out_dir = input(f"Ausgabeverzeichnis fuer PDFs [{default_out}]: ").strip() or default_out

    config = {
        "claude_code_project": claude_code_project,
        "web_json_dir": web_dir,
        "output_dir": out_dir,
    }
    save_config(config)
    return config


# ─── Main ───────────────────────────────────────────────────────────────────────

def collect_sessions(config):
    """Collect all sessions from both sources."""
    sessions = []

    # Claude Code JSONL sessions
    cc_dir = config["claude_code_project"]
    if os.path.isdir(cc_dir):
        for fname in sorted(os.listdir(cc_dir)):
            if not fname.endswith(".jsonl"):
                continue
            fpath = os.path.join(cc_dir, fname)
            parsed = parse_jsonl_session(fpath)
            if parsed:
                sessions.append(parsed)

    # Claude Web JSON sessions
    web_dir = config["web_json_dir"]
    if os.path.isdir(web_dir):
        for fname in sorted(os.listdir(web_dir)):
            if not fname.endswith(".json"):
                continue
            fpath = os.path.join(web_dir, fname)
            parsed = parse_web_session(fpath)
            if parsed:
                sessions.append(parsed)

    # Sort by created_at
    def sort_key(s):
        try:
            return datetime.fromisoformat(s["created_at"].replace("Z", "+00:00"))
        except Exception:
            return datetime.min.replace(tzinfo=timezone.utc)
    sessions.sort(key=sort_key)

    return sessions


def interactive_select(sessions):
    """Let user pick sessions and edit titles. Returns list of (session, title) tuples."""
    print(f"\n{'Nr':>3}  {'Quelle':<12} {'Datum':<20} Titel")
    print("─" * 80)
    for i, s in enumerate(sessions, 1):
        source_tag = "Code" if s["source"] == "claude-code" else "Web"
        date = format_timestamp(s["created_at"]) if s["created_at"] else "—"
        title = s["title"][:50]
        print(f"{i:>3}  [{source_tag:<4}]      {date:<20} {title}")

    print()
    raw = input("Sessions waehlen (z.B. 1,3,5 oder 'all') [all]: ").strip()
    if not raw or raw.lower() == "all":
        indices = list(range(len(sessions)))
    else:
        indices = []
        for part in raw.split(","):
            part = part.strip()
            if "-" in part:
                lo, hi = part.split("-", 1)
                indices.extend(range(int(lo) - 1, int(hi)))
            else:
                indices.append(int(part) - 1)
        indices = [i for i in indices if 0 <= i < len(sessions)]

    if not indices:
        print("Keine gueltige Auswahl.")
        sys.exit(0)

    selected = []
    print("\nTitel bestaetigen/aendern (Enter = beibehalten):\n")
    for idx in indices:
        s = sessions[idx]
        current = s["title"]
        new_title = input(f"  [{idx+1}] \"{current}\"\n       Neuer Titel: ").strip()
        title = new_title if new_title else current
        selected.append((s, title))
        print()

    return selected


BIB_PATH = "ProjektDoku/literatur/literatur.bib"

# Map source identifiers to BibTeX author / usera values
_SOURCE_META = {
    "claude-code": {"author": "{{Anthropic}}", "usera": "Claude Code"},
    "claude-web":  {"author": "{{Anthropic}}", "usera": "Claude"},
}


def _bib_key(title):
    """Generate a BibTeX citation key from a session title."""
    # Keep only ASCII-safe word chars
    words = re.sub(r"[^\w\s]", "", title).split()
    slug = "_".join(w.capitalize() for w in words[:6])
    return f"Claude_{slug}" if slug else "Claude_Session"


def _escape_bib(text):
    """Escape special LaTeX/BibTeX characters in a value."""
    # Strip markdown formatting
    text = re.sub(r"\*{1,2}(.+?)\*{1,2}", r"\1", text)
    for ch in ("&", "%", "$", "#", "_"):
        text = text.replace(ch, f"\\{ch}")
    text = text.replace("{", "\\{").replace("}", "\\}")
    return text


def _existing_bib_keys(bib_path):
    """Read all existing citation keys from a .bib file."""
    keys = set()
    if os.path.exists(bib_path):
        with open(bib_path, "r") as f:
            for line in f:
                m = re.match(r"@\w+\{([^,]+),", line)
                if m:
                    keys.add(m.group(1).strip())
    return keys


def _remove_bib_entry(key, bib_path):
    """Remove an existing BibTeX entry by key from the .bib file."""
    if not os.path.exists(bib_path):
        return
    with open(bib_path, "r") as f:
        content = f.read()

    # Match the full entry: @type{key, ... } (handling nested braces)
    pattern = re.compile(
        r"\n?@\w+\{" + re.escape(key) + r",.*?(?=\n@|\Z)", flags=re.DOTALL
    )
    new_content = pattern.sub("", content)
    if new_content != content:
        with open(bib_path, "w") as f:
            f.write(new_content)


def add_bib_entry(session, title, bib_path=BIB_PATH):
    """Add or update a @misc BibTeX entry for the session. Returns the citation key."""
    existing = _existing_bib_keys(bib_path)
    key = _bib_key(title)

    if key in existing:
        # Same title → replace (session was continued)
        _remove_bib_entry(key, bib_path)
        print(f"  -> BibTeX-Eintrag '{key}' aktualisiert.")
    else:
        # Check for suffix collisions from unrelated entries
        if any(k.startswith(key + "_") for k in existing):
            counter = 1
            while f"{key}_{counter}" in existing:
                counter += 1
            key = f"{key}_{counter}"

    meta = _SOURCE_META.get(session["source"], _SOURCE_META["claude-web"])

    # Date
    date_str = ""
    if session.get("created_at"):
        try:
            dt = datetime.fromisoformat(session["created_at"].replace("Z", "+00:00"))
            date_str = dt.strftime("%Y-%m-%d")
        except Exception:
            pass
    if not date_str:
        date_str = datetime.now().strftime("%Y-%m-%d")

    # Model / version
    model = session.get("model", "")

    # Build note from summary (web) or first user message
    summary = session.get("summary", "")
    if summary:
        note_text = summary.split("\n\n")[0][:250]
    else:
        first_user = next((m["text"] for m in session["messages"] if m["role"] == "user"), "")
        note_text = first_user[:250].split("\n")[0]
    note_text = _escape_bib(note_text)

    safe_title = _escape_bib(title)

    entry = (
        f"\n@misc{{{key},\n"
        f"    usera = {{{meta['usera']}}},\n"
        f"    author = {meta['author']},\n"
        f"    title = {{{safe_title}}},\n"
        f"    howpublished = {{Chat-Protokoll}},\n"
        f"    note = {{{note_text}}},\n"
        f"    date = {{{date_str}}},\n"
    )
    if model:
        entry += f"    version = {{{model}}},\n"
    entry += (
        f"    keywords = {{KI-Zitat}},\n"
        f"}}\n"
    )

    with open(bib_path, "a") as f:
        f.write(entry)

    return key


def convert_to_pdf(session, title, output_dir):
    """Convert a single session to PDF via pandoc."""
    os.makedirs(output_dir, exist_ok=True)

    md_content = to_markdown(session, custom_title=title)
    safe_name = sanitize_filename(title)
    md_path = os.path.join(output_dir, f"{safe_name}.md")
    pdf_path = os.path.join(output_dir, f"{safe_name}.pdf")

    if os.path.exists(pdf_path):
        print(f"  -> PDF existiert bereits, wird ersetzt.")

    with open(md_path, "w") as f:
        f.write(md_content)

    result = subprocess.run(
        [
            "pandoc", md_path,
            "-o", pdf_path,
            "--pdf-engine=lualatex",
            "-V", "lang=de",
            "-V", "monofont=DejaVu Sans Mono",
            "--wrap=auto",
        ],
        capture_output=True,
        text=True,
    )

    if result.returncode == 0:
        print(f"  -> PDF erstellt: {pdf_path}")
        # Clean up temp markdown only on success
        try:
            os.remove(md_path)
        except OSError:
            pass
        return True
    else:
        # Keep markdown file for inspection on error
        print(f"  -> PDF-Fehler: Pandoc/LaTeX konnte die Datei nicht konvertieren")
        print(f"     Fehlerdetails: {result.stderr[:500]}")
        print(f"     Markdown-Datei behalten zur Inspektion: {md_path}")
        print(f"     Tipp: Suchen Sie nach LaTeX-Befehlen (\\command) im Markdown,")
        print(f"           die möglicherweise nicht unterstützt werden.")
        return False


def main():
    setup_mode = "--setup" in sys.argv

    config = load_config()
    if config is None or setup_mode:
        config = run_setup()

    print(f"\nClaude Code Projekt: {config['claude_code_project']}")
    print(f"Web-JSON Verzeichnis: {config['web_json_dir']}")
    print(f"Ausgabeverzeichnis:   {config['output_dir']}")

    sessions = collect_sessions(config)
    if not sessions:
        print("\nKeine Sessions gefunden.")
        sys.exit(1)

    print(f"\n{len(sessions)} Session(s) gefunden.")
    selected = interactive_select(sessions)

    print(f"\nKonvertiere {len(selected)} Session(s)...\n")
    ok = 0
    bib_keys = []
    for session, title in selected:
        source_tag = "Code" if session["source"] == "claude-code" else "Web"
        print(f"[{source_tag}] \"{title}\"")
        if convert_to_pdf(session, title, config["output_dir"]):
            ok += 1
            key = add_bib_entry(session, title)
            bib_keys.append((key, title))
            print(f"  -> BibTeX-Key: {key}")

    print(f"\nFertig: {ok}/{len(selected)} PDFs erstellt in {config['output_dir']}")
    if bib_keys:
        print(f"\nBibTeX-Eintraege in {BIB_PATH}:")
        for key, title in bib_keys:
            print(f"  \\cite{{{key}}}  —  {title[:60]}")


if __name__ == "__main__":
    main()
