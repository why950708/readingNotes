import csv
import hashlib
import argparse
import json
import os
import re
import shutil
import subprocess
import unicodedata
import urllib.error
import urllib.request
from datetime import date

RAW_PATH = "inbox/weread_raw.txt"
MASTER_PATH = "data/cards_master.csv"
NEW_PATH = "data/new_cards.csv"

FIELDS = ["id", "deck", "source", "chapter", "question", "answer", "tags", "created_at", "hash", "highlight_hash"]
DEFAULT_MODEL = "gpt-4.1-mini"
OPENAI_RESPONSES_URL = "https://api.openai.com/v1/responses"

CARD_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "cards": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "chapter": {"type": "string"},
                    "question": {"type": "string"},
                    "answer": {"type": "string"},
                    "tags": {"type": "string"},
                },
                "required": ["chapter", "question", "answer", "tags"],
            },
        }
    },
    "required": ["cards"],
}

def normalize_text(s: str) -> str:
    return " ".join((s or "").strip().split())

def make_hash(question: str, answer: str, source: str) -> str:
    raw = f"{normalize_text(question)}|{normalize_text(answer)}|{normalize_text(source)}"
    return hashlib.md5(raw.encode("utf-8")).hexdigest()

def make_highlight_hash(text: str, source: str) -> str:
    normalized = unicodedata.normalize("NFC", normalize_text(text))
    return hashlib.md5(f"{normalized}|{normalize_text(source)}".encode("utf-8")).hexdigest()

def ensure_master_exists():
    if not os.path.exists(MASTER_PATH):
        os.makedirs(os.path.dirname(MASTER_PATH), exist_ok=True)
        with open(MASTER_PATH, "w", newline="", encoding="utf-8-sig") as f:
            writer = csv.DictWriter(f, fieldnames=FIELDS)
            writer.writeheader()

def _migrate_master_if_needed():
    if not os.path.exists(MASTER_PATH):
        return
    with open(MASTER_PATH, "r", newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        existing_fields = list(reader.fieldnames or [])
        if set(FIELDS) <= set(existing_fields):
            return
        rows = list(reader)
    with open(MASTER_PATH, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDS)
        writer.writeheader()
        for row in rows:
            writer.writerow({field: row.get(field, "") for field in FIELDS})

def load_existing_hashes():
    hashes = set()
    with open(MASTER_PATH, "r", newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        for row in reader:
            if row.get("hash"):
                hashes.add(row["hash"])
    return hashes

def load_existing_highlight_hashes() -> set:
    hashes = set()
    with open(MASTER_PATH, "r", newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        for row in reader:
            hh = row.get("highlight_hash", "")
            if hh:
                hashes.add(hh)
    return hashes

def next_id(existing_rows, deck: str) -> str:
    prefix = deck.lower()
    count = sum(1 for r in existing_rows if r["deck"].lower() == deck.lower())
    return f"{prefix}_{count + 1:04d}"

def load_master_rows():
    with open(MASTER_PATH, "r", newline="", encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))

def read_raw_highlights(path: str) -> str:
    with open(path, "r", encoding="utf-8-sig") as f:
        return f.read()

def extract_highlights(raw_text: str) -> list[dict]:
    chapter = ""
    highlights = []

    for line in raw_text.splitlines():
        text = normalize_text(line)
        if not text:
            continue

        if re.match(r"^第.+讲\b", text) or re.match(r"^第.+讲\s", text):
            chapter = text
            continue

        highlights.append({
            "chapter": chapter,
            "text": text,
        })

    return highlights

def chunked(items: list[dict], size: int):
    for i in range(0, len(items), size):
        yield items[i:i + size]

def build_flashcard_prompt(highlights: list[dict]) -> str:
    payload = {
        "task": "把这些读书摘录转成 Anki 闪卡。",
        "rules": [
            "每条摘录生成一张中文问答卡。",
            "问题要具体、可回忆。",
            "答案要忠于摘录，不要编造摘录外的信息。",
            "tags 用英文逗号分隔，保持简短。",
            "只返回 JSON，不要返回 Markdown 代码块或解释文字。",
        ],
        "json_shape": {
            "cards": [
                {
                    "chapter": "章节名",
                    "question": "问题",
                    "answer": "答案",
                    "tags": "tag1,tag2",
                }
            ]
        },
        "highlights": highlights,
    }
    return json.dumps(payload, ensure_ascii=False, indent=2)

def parse_cards_json(text: str) -> list[dict]:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)

    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError:
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start == -1 or end == -1 or end <= start:
            raise
        parsed = json.loads(cleaned[start:end + 1])

    # Claude Code CLI with --json-schema: structured output is in "structured_output" field
    if isinstance(parsed, dict) and isinstance(parsed.get("structured_output"), dict):
        so = parsed["structured_output"]
        if isinstance(so.get("cards"), list):
            return so["cards"]
    # Claude Code CLI without --json-schema: response text is in "result" field
    if isinstance(parsed, dict) and isinstance(parsed.get("result"), str):
        return parse_cards_json(parsed["result"])
    if not isinstance(parsed, dict) or not isinstance(parsed.get("cards"), list):
        raise ValueError(f"Expected JSON object with a cards array, got: {parsed!r}")
    return parsed["cards"]

def extract_response_text(data: dict) -> str:
    if data.get("output_text"):
        return data["output_text"]

    parts = []
    for item in data.get("output", []):
        for content in item.get("content", []):
            text = content.get("text")
            if text:
                parts.append(text)
    return "\n".join(parts)

def request_cards_from_openai(highlights: list[dict], model: str) -> list[dict]:
    api_key = os.environ.get("OPENAI_API_KEY")
    if not api_key:
        raise RuntimeError("Missing OPENAI_API_KEY. Set it before generating cards.")

    system_prompt = (
        "你是一个把读书摘录转成 Anki 闪卡的助手。"
        "每条摘录生成一张中文问答卡。问题要具体、可回忆；答案要忠于摘录，不要编造摘录外的信息。"
        "tags 用英文逗号分隔，保持简短。"
    )
    user_prompt = json.dumps(
        {
            "task": "把这些摘录转成闪卡。",
            "highlights": highlights,
        },
        ensure_ascii=False,
        indent=2,
    )
    payload = {
        "model": model,
        "input": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "text": {
            "format": {
                "type": "json_schema",
                "name": "flashcards",
                "strict": True,
                "schema": CARD_SCHEMA,
            }
        },
    }
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        OPENAI_RESPONSES_URL,
        data=body,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            response_data = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        error_body = e.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"OpenAI API request failed: HTTP {e.code}: {error_body}") from e
    except urllib.error.URLError as e:
        raise RuntimeError(f"OpenAI API request failed: {e.reason}") from e

    response_text = extract_response_text(response_data)
    if not response_text:
        raise RuntimeError(f"OpenAI API returned no text: {json.dumps(response_data, ensure_ascii=False)}")

    return parse_cards_json(response_text)

def request_cards_from_claude_sdk(highlights: list[dict], model: str) -> list[dict]:
    try:
        import anthropic
    except ImportError:
        raise RuntimeError("anthropic SDK not installed. Run: pip install anthropic")

    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        raise RuntimeError("Missing ANTHROPIC_API_KEY. Set it before generating cards.")

    sdk_model = model or "claude-haiku-4-5-20251001"
    system_prompt = (
        "你是一个把读书摘录转成 Anki 闪卡的助手。"
        "每条摘录生成一张中文问答卡。问题要具体、可回忆；答案要忠于摘录，不要编造摘录外的信息。"
        "tags 用英文逗号分隔，保持简短。"
        "只返回 JSON，不要返回 Markdown 代码块或解释文字。"
    )
    user_prompt = json.dumps(
        {"task": "把这些摘录转成闪卡。", "highlights": highlights},
        ensure_ascii=False,
        indent=2,
    )

    client = anthropic.Anthropic(api_key=api_key)
    message = client.messages.create(
        model=sdk_model,
        max_tokens=4096,
        system=system_prompt,
        messages=[{"role": "user", "content": user_prompt}],
    )
    return parse_cards_json(message.content[0].text)


def _find_claude_exe(claude_command: str) -> str:
    """Resolve the claude CLI path. If the default 'claude' isn't on PATH, auto-detect
    from the VS Code extension directory on Windows."""
    if claude_command != "claude":
        return claude_command
    if shutil.which("claude"):
        return "claude"
    if os.name == "nt":
        userprofile = os.environ.get("USERPROFILE", "")
        ext_dir = os.path.join(userprofile, ".vscode", "extensions")
        if os.path.isdir(ext_dir):
            candidates = sorted(
                [d for d in os.listdir(ext_dir) if d.startswith("anthropic.claude-code-")],
                reverse=True,
            )
            for d in candidates:
                exe = os.path.join(ext_dir, d, "resources", "native-binary", "claude.exe")
                if os.path.isfile(exe):
                    return exe
    return "claude"


def request_cards_from_claude_cli(highlights: list[dict], claude_command: str, claude_model: str) -> list[dict]:
    resolved = _find_claude_exe(claude_command)
    if shutil.which(resolved) is None and not os.path.isfile(resolved):
        raise RuntimeError(
            f"Could not find Claude Code CLI (tried '{resolved}'). "
            "Install Claude Code, make sure it is on PATH, and run `claude` once to log in."
        )

    system_prompt = (
        "你是一个把读书摘录转成 Anki 闪卡的助手。"
        "每条摘录生成一张中文问答卡。问题要具体、可回忆；答案要忠于摘录，不要编造摘录外的信息。"
        "tags 用英文逗号分隔，保持简短。"
        "只输出合法 JSON，不要 Markdown 代码块，不要解释文字。"
        "重要：答案和问题文本中不得包含 ASCII 双引号（\"），如需引用请用中文引号「」代替。"
    )
    user_prompt = json.dumps(
        {"task": "把这些摘录转成闪卡。", "highlights": highlights},
        ensure_ascii=False,
        indent=2,
    )

    command = [
        resolved, "-p",
        "--system-prompt", system_prompt,
        "--tools", "",
        "--no-session-persistence",
        "--output-format", "json",
        "--json-schema", json.dumps(CARD_SCHEMA, ensure_ascii=False),
    ]
    if claude_model:
        command.extend(["--model", claude_model])

    completed = subprocess.run(
        command,
        input=user_prompt,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
    )
    if completed.returncode != 0:
        raise RuntimeError(
            "Claude Code CLI request failed:\n"
            f"stdout:\n{completed.stdout}\n"
            f"stderr:\n{completed.stderr}"
        )

    return parse_cards_json(completed.stdout)

def generate_new_cards(raw_path: str, new_path: str, deck: str, source: str, model: str, batch_size: int, provider: str, claude_command: str, claude_model: str):
    ensure_master_exists()
    _migrate_master_if_needed()

    raw_text = read_raw_highlights(raw_path)
    all_highlights = extract_highlights(raw_text)
    if not all_highlights:
        raise RuntimeError(f"No highlights found in {raw_path}")

    existing_hh = load_existing_highlight_hashes()
    new_highlights = [
        {**h, "_hh": make_highlight_hash(h["text"], source)}
        for h in all_highlights
        if make_highlight_hash(h["text"], source) not in existing_hh
    ]

    if not new_highlights:
        print(f"No new highlights (all {len(all_highlights)} already processed).")
        return

    print(f"Processing {len(new_highlights)} new highlights (skipping {len(all_highlights) - len(new_highlights)} already done).")

    cards_with_hh = []
    for batch in chunked(new_highlights, batch_size):
        batch_for_llm = [{"chapter": h["chapter"], "text": h["text"]} for h in batch]
        if provider == "openai":
            batch_cards = request_cards_from_openai(batch_for_llm, model)
        elif provider == "claude-sdk":
            batch_cards = request_cards_from_claude_sdk(batch_for_llm, claude_model)
        elif provider == "claude-cli":
            batch_cards = request_cards_from_claude_cli(batch_for_llm, claude_command, claude_model)
        else:
            raise RuntimeError(f"Unknown provider: {provider}")
        for i, card in enumerate(batch_cards):
            cards_with_hh.append({**card, "_hh": batch[i]["_hh"] if i < len(batch) else ""})

    os.makedirs(os.path.dirname(new_path), exist_ok=True)
    with open(new_path, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDS)
        writer.writeheader()
        for card in cards_with_hh:
            writer.writerow({
                "id": "",
                "deck": deck,
                "source": source,
                "chapter": normalize_text(card.get("chapter", "")),
                "question": normalize_text(card.get("question", "")),
                "answer": normalize_text(card.get("answer", "")),
                "tags": normalize_text(card.get("tags", "")),
                "created_at": "",
                "hash": "",
                "highlight_hash": card["_hh"],
            })

    print(f"Generated {len(cards_with_hh)} cards into {new_path}.")

def append_new_cards(new_path: str = NEW_PATH):
    ensure_master_exists()
    _migrate_master_if_needed()
    existing_rows = load_master_rows()
    existing_hashes = load_existing_hashes()
    existing_hh = load_existing_highlight_hashes()

    if not os.path.exists(new_path):
        raise FileNotFoundError(f"Missing {new_path}")

    appended = 0
    skipped = 0

    with open(MASTER_PATH, "a", newline="", encoding="utf-8-sig") as master_f, \
         open(new_path, "r", newline="", encoding="utf-8-sig") as new_f:
        writer = csv.DictWriter(master_f, fieldnames=FIELDS)
        reader = csv.DictReader(new_f)

        for row in reader:
            q = normalize_text(row.get("question", ""))
            a = normalize_text(row.get("answer", ""))
            deck = normalize_text(row.get("deck", "General")) or "General"
            source = normalize_text(row.get("source", "Unknown"))
            chapter = normalize_text(row.get("chapter", ""))
            tags = normalize_text(row.get("tags", ""))
            hh = row.get("highlight_hash", "")

            if hh and hh in existing_hh:
                skipped += 1
                continue

            h = make_hash(q, a, source)
            if h in existing_hashes:
                skipped += 1
                continue

            card_id = next_id(existing_rows, deck)
            new_row = {
                "id": card_id,
                "deck": deck,
                "source": source,
                "chapter": chapter,
                "question": q,
                "answer": a,
                "tags": tags,
                "created_at": str(date.today()),
                "hash": h,
                "highlight_hash": hh,
            }
            writer.writerow(new_row)
            existing_rows.append(new_row)
            existing_hashes.add(h)
            if hh:
                existing_hh.add(hh)
            appended += 1

    print(f"Appended {appended} cards, skipped {skipped} duplicates.")

def parse_args():
    parser = argparse.ArgumentParser(description="Generate flashcards from WeRead highlights and append them to the master CSV.")
    parser.add_argument(
        "action",
        nargs="?",
        choices=["generate", "append", "all"],
        default="all",
        help="generate writes data/new_cards.csv, append merges it into data/cards_master.csv, all does both.",
    )
    parser.add_argument("--raw", default=RAW_PATH, help="Path to the raw WeRead highlights text file.")
    parser.add_argument("--new", default=NEW_PATH, help="Path to write generated cards CSV.")
    parser.add_argument("--deck", default=os.environ.get("CARD_DECK", "Reading"), help="Deck name for generated cards.")
    parser.add_argument("--source", default=os.environ.get("CARD_SOURCE", "WeRead"), help="Source name for generated cards.")
    parser.add_argument("--provider", choices=["openai", "claude-sdk", "claude-cli"], default=os.environ.get("CARD_PROVIDER", "openai"), help="LLM backend for generate/all. claude-sdk uses Anthropic SDK directly (recommended).")
    parser.add_argument("--model", default=os.environ.get("OPENAI_MODEL", DEFAULT_MODEL), help="OpenAI model to use.")
    parser.add_argument("--claude-command", default=os.environ.get("CLAUDE_COMMAND", "claude"), help="Claude Code CLI command name or path.")
    parser.add_argument("--claude-model", default=os.environ.get("CLAUDE_MODEL", ""), help="Optional Claude model passed to `claude --model`.")
    parser.add_argument("--batch-size", type=int, default=20, help="Number of highlights per API request.")
    return parser.parse_args()

if __name__ == "__main__":
    args = parse_args()
    if args.action in ("generate", "all"):
        generate_new_cards(args.raw, args.new, args.deck, args.source, args.model, args.batch_size, args.provider, args.claude_command, args.claude_model)
    if args.action in ("append", "all"):
        append_new_cards(args.new)
