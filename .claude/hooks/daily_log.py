"""Claude Code の会話をデイリーノート (daily/YYYY-MM-DD.md) に追記し、コミット・プッシュする。

Stop フック（Claude が1回応答し終わるたび）から呼ばれる。標準入力にフックの JSON が来る。
- 前回どこまで書いたかを .claude/hooks/.state.json（Git 管理外・パソコンごと）に保存し、新しい分だけ追記する
- メールアドレス・電話番号・SSN のような番号は伏せ字にする
- エラーは .claude/hooks/daily_log.err に書き、Claude の作業は止めない
"""
import json
import os
import re
import subprocess
import sys
import traceback
from datetime import datetime, timezone

HOOK_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_DIR = os.path.dirname(os.path.dirname(HOOK_DIR))
DAILY_DIR = os.path.join(PROJECT_DIR, "daily")
STATE_FILE = os.path.join(HOOK_DIR, ".state.json")
ERR_FILE = os.path.join(HOOK_DIR, "daily_log.err")

# ---- 伏せ字 ----
MASKS = [
    (re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+"), "[メール]"),
    (re.compile(r"\b\d{3}-\d{2}-\d{4}\b"), "[番号]"),  # SSN 形式
    (re.compile(r"(?<![\w/.-])(?:\+?\d{1,3}[-.\s]?)?\(?\d{2,4}\)?[-.\s]\d{2,4}[-.\s]\d{3,4}(?![\w/-])"), "[電話番号]"),
]


def mask(text):
    for pat, rep in MASKS:
        text = pat.sub(rep, text)
    return text


# ---- 本文の整形 ----
REMINDER = re.compile(r"<system-reminder>.*?</system-reminder>", re.S)
PASTED_TAG = re.compile(r"</?pasted_content[^>]*>")


def clean(text):
    text = REMINDER.sub("", text)
    text = PASTED_TAG.sub("", text)
    return text.strip()


def local_time(ts):
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone()
    except Exception:
        return datetime.now().astimezone()


def tool_line(block):
    name = block.get("name", "")
    inp = block.get("input") or {}
    if name == "AskUserQuestion":
        return None  # 質問と回答は結果のほうで書く
    detail = (
        inp.get("description")
        or inp.get("file_path")
        or inp.get("pattern")
        or inp.get("url")
        or inp.get("query")
        or ""
    )
    if name.startswith("mcp__ccd_turn__"):
        return None  # タスクリストなどアプリ内部の操作は省く
    detail = str(detail).replace("\n", " ")[:150]
    return f"- 🔧 `{name}` {detail}".rstrip()


def result_text(block):
    c = block.get("content")
    if isinstance(c, list):
        return "\n".join(b.get("text", "") for b in c if isinstance(b, dict))
    return str(c or "")


def entries_from(lines, ask_ids):
    """transcript の行から (時刻, 話者, 本文) を作る。"""
    out = []
    for raw in lines:
        d = json.loads(raw)
        t = d.get("type")
        if t not in ("user", "assistant") or d.get("isSidechain") or d.get("isMeta"):
            continue
        msg = d.get("message") or {}
        content = msg.get("content")
        when = local_time(d.get("timestamp", ""))
        if isinstance(content, str):
            content = [{"type": "text", "text": content}]
        if not isinstance(content, list):
            continue
        texts, tools = [], []
        for b in content:
            bt = b.get("type")
            if bt == "text":
                s = clean(b.get("text", ""))
                if s and not s.startswith("<local-command") and not s.startswith("<command-"):
                    texts.append(s)
            elif bt == "tool_use":
                if b.get("name") == "AskUserQuestion":
                    ask_ids.add(b.get("id"))
                line = tool_line(b)
                if line:
                    tools.append(line)
            elif bt == "tool_result" and b.get("tool_use_id") in ask_ids:
                s = result_text(b)
                m = re.search(r"The user answered: (.*?)(?:\. Read the answers|$)", s, re.S)
                texts.append("（質問への回答）" + (m.group(1) if m else s))
        if t == "user" and texts:
            out.append((when, "user", "\n\n".join(texts)))
        elif t == "assistant":
            if texts:
                out.append((when, "assistant", "\n\n".join(texts)))
            if tools:
                out.append((when, "tool", "\n".join(tools)))
    return out


def render(entries, session_id, title, existing):
    """日付ごとに追記する文字列を作る。"""
    by_date = {}
    last_kind = {}
    for when, kind, text in entries:
        day = when.strftime("%Y-%m-%d")
        buf = by_date.setdefault(day, [])
        marker = f"<!-- session:{session_id} -->"
        if not buf and marker not in existing.get(day, ""):
            buf.append(f"\n## {when.strftime('%H:%M')} {title}\n{marker}\n")
        text = mask(text)
        if kind == "user":
            buf.append(f"\n### 👤 {when.strftime('%H:%M')}\n\n{text}\n")
        elif kind == "assistant":
            buf.append(f"\n### 🤖 {when.strftime('%H:%M')}\n\n{text}\n")
        else:
            sep = "" if last_kind.get(day) == "tool" else "\n"
            buf.append(f"{sep}{text}\n")
        last_kind[day] = kind
    return by_date


def git(*args):
    return subprocess.run(
        ["git", "-C", PROJECT_DIR, *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=40,
    )


def main():
    hook = json.loads(sys.stdin.buffer.read().decode("utf-8") or "{}")
    if hook.get("stop_hook_active"):
        return
    path = hook.get("transcript_path")
    session_id = hook.get("session_id") or "unknown"
    if not path or not os.path.exists(path):
        return

    state = {}
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, encoding="utf-8") as f:
            state = json.load(f)
    done = state.get(session_id, {}).get("lines", 0)
    ask_ids = set(state.get(session_id, {}).get("ask_ids", []))
    title = state.get(session_id, {}).get("title")

    with open(path, encoding="utf-8") as f:
        all_lines = f.read().splitlines()
    # 書きかけの最終行は次回に回す
    new = []
    for raw in all_lines[done:]:
        try:
            json.loads(raw)
        except Exception:
            break
        new.append(raw)
    if not title:
        for raw in all_lines:
            d = json.loads(raw) if raw.startswith("{") else {}
            if d.get("type") == "custom-title" and d.get("customTitle"):
                title = d["customTitle"]
        title = title or f"セッション {session_id[:8]}"

    # 最新の状態を取り込んでから書く（もう一方のパソコンの記録とぶつからないように）
    git("pull", "--ff-only", "-q")

    entries = entries_from(new, ask_ids)
    os.makedirs(DAILY_DIR, exist_ok=True)
    existing = {}
    for when, _, _ in entries:
        day = when.strftime("%Y-%m-%d")
        p = os.path.join(DAILY_DIR, f"{day}.md")
        if day not in existing:
            existing[day] = open(p, encoding="utf-8").read() if os.path.exists(p) else ""
    chunks = render(entries, session_id, title, existing)

    written = []
    for day, parts in chunks.items():
        if not parts:
            continue
        p = os.path.join(DAILY_DIR, f"{day}.md")
        head = "" if existing[day] else f"---\ndate: {day}\ntags: [daily]\n---\n\n# {day}\n"
        with open(p, "a", encoding="utf-8", newline="\n") as f:
            f.write(head + "".join(parts))
        written.append(os.path.relpath(p, PROJECT_DIR).replace("\\", "/"))

    state[session_id] = {"lines": done + len(new), "ask_ids": sorted(i for i in ask_ids if i), "title": title}
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)

    if not written:
        return
    git("add", "--", *written)
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
    r = git("commit", "-q", "-m", f"デイリーノート更新 {stamp}", "--", *written)
    if r.returncode != 0:
        raise RuntimeError("commit失敗: " + r.stderr)
    r = git("push", "-q")
    if r.returncode != 0:
        # もう一方のパソコンが先にプッシュしていたら、取り込んでから再度プッシュ
        if git("pull", "--rebase", "--autostash", "-q").returncode == 0:
            r = git("push", "-q")
        if r.returncode != 0:
            raise RuntimeError("push失敗（次回の記録時に再度プッシュされます）: " + r.stderr)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        with open(ERR_FILE, "a", encoding="utf-8") as f:
            f.write(f"[{datetime.now():%Y-%m-%d %H:%M:%S}]\n{traceback.format_exc()}\n")
    sys.exit(0)
