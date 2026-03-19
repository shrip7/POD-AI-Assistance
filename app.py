import os
import json
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
import requests
from datetime import datetime
from flask import Flask, render_template, request, jsonify, session
from openai import OpenAI
from dotenv import load_dotenv
from urllib.parse import quote, quote_plus

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ENV_PATH = os.path.join(BASE_DIR, ".env")
load_dotenv(dotenv_path=ENV_PATH)

app = Flask(__name__)
app.secret_key = os.environ.get("FLASK_SECRET_KEY", "dev-secret-change-in-prod")

def get_bool_env(name: str, default: bool = False) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def get_int_env(name: str, default: int) -> int:
    value = os.environ.get(name)
    if value is None:
        return default

    try:
        return int(value.strip())
    except ValueError:
        return default


def get_config_value(name: str, placeholder: str = "") -> str:
    value = os.environ.get(name, "").strip()
    if not value or value == placeholder:
        return ""
    return value


# ── API Configuration ──────────────────────────────────────────────────────────
OPENAI_API_KEY = get_config_value("OPENAI_API_KEY", "sk-...your-key-here...")
N8N_WEBHOOK_URL = get_config_value("N8N_WEBHOOK_URL", "https://your-n8n-instance.com/webhook/your-id")
OPENCLOW_API_URL = get_config_value("OPENCLOW_API_URL")
OPENCLOW_API_KEY = get_config_value("OPENCLOW_API_KEY")
OPENAI_MODEL = get_config_value("OPENAI_MODEL") or "gpt-4o-mini"
POD_VOICE = get_config_value("POD_VOICE") or "Samantha"
POD_SPEECH_RATE = get_int_env("POD_SPEECH_RATE", 185)
POD_MAX_READ_ITEMS = get_int_env("POD_MAX_READ_ITEMS", 3)

client = OpenAI(api_key=OPENAI_API_KEY) if OPENAI_API_KEY else None

# ── System Prompt ──────────────────────────────────────────────────────────────
SYSTEM_PROMPT = """You are POD - AI ASSISTANCE BY PSPL.
You help users complete tasks efficiently and intelligently.
Respond in English unless the user explicitly asks for another language.

BEHAVIOR RULES:
1. If the user's request is conversational or informational, answer clearly and helpfully.
2. If the user's request is ACTION-BASED (send, schedule, email, create, run, trigger, post, notify, remind, book, automate), respond in this exact JSON structure:
   {"action": true, "task_type": "<type>", "summary": "<what you'll do>", "details": "<user-friendly explanation>"}
3. For all other responses, reply in plain natural language.
4. Be concise, smart, and professional. Show personality — you are not a boring bot.
5. You have memory of recent conversation context — use it.
"""

# ── Action Keywords ────────────────────────────────────────────────────────────
ACTION_KEYWORDS = [
    "send", "email", "schedule", "create", "run", "trigger", "post", "notify",
    "remind", "book", "automate", "deploy", "publish", "update", "delete",
    "execute", "start", "stop", "restart", "message", "tweet", "upload", "download",
    "generate report", "set alarm", "add task", "open", "close", "fetch", "genrate",
    "play", "pause", "resume", "next", "previous", "read", "search", "browse",
    "launch", "check", "speak"
]

TASK_TYPE_KEYWORDS = {
    "reading": ["read", "news", "speak"],
    "browser": ["search", "browser", "chrome", "safari", "web"],
    "email": ["email", "mail"],
    "schedule": ["schedule", "calendar", "meeting", "appointment", "book"],
    "reminder": ["remind", "alarm"],
    "notification": ["notify", "message", "ping"],
    "social": ["tweet", "post", "publish"],
    "file": ["upload", "download", "fetch"],
    "music": ["spotify", "music", "song"],
    "task": ["task", "todo"],
}

EMAIL_PATTERN = re.compile(r"[\w.\-+]+@[\w.\-]+\.\w+")
NUMBER_WORDS = {
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
}
LOCAL_APP_ALIASES = {
    "chrome": "Google Chrome",
    "google chrome": "Google Chrome",
    "safari": "Safari",
    "mail": "Mail",
    "apple mail": "Mail",
    "spotify": "Spotify",
    "notes": "Notes",
    "calendar": "Calendar",
    "finder": "Finder",
}
MAIL_ROW_DELIMITER = "|||POD_MAIL_ROW|||"
MAIL_FIELD_DELIMITER = "|||POD_MAIL_FIELD|||"

def is_action_request(text: str) -> bool:
    lower = text.lower()
    return any(re.search(rf"\b{re.escape(keyword).replace('\\ ', r'\\s+')}\b", lower) for keyword in ACTION_KEYWORDS)


def infer_task_type(text: str) -> str:
    lower = text.lower()
    for task_type, keywords in TASK_TYPE_KEYWORDS.items():
        if any(re.search(rf"\b{re.escape(keyword).replace('\\ ', r'\\s+')}\b", lower) for keyword in keywords):
            return task_type
    return "general"


def is_test_webhook_url(url: str) -> bool:
    return "webhook.site" in (url or "").lower()


def is_macos() -> bool:
    return sys.platform == "darwin"


def get_conversation_history() -> list:
    if "history" not in session:
        session["history"] = []
    return session["history"]


def update_history(role: str, content: str):
    history = get_conversation_history()
    history.append({"role": role, "content": content})
    # Keep last 10 messages for context window
    session["history"] = history[-10:]


def get_local_tasks() -> list:
    if "local_tasks" not in session:
        session["local_tasks"] = []
    return session["local_tasks"]


def save_local_task(task_text: str):
    tasks = get_local_tasks()
    tasks.append({
        "text": task_text,
        "created_at": datetime.utcnow().isoformat(timespec="seconds"),
    })
    session["local_tasks"] = tasks[-20:]


def clear_local_tasks():
    session.pop("local_tasks", None)


def extract_task_text(user_message: str) -> str:
    patterns = [
        r"^(?:create|add)\s+(?:a\s+)?task\s*[:\-]?\s*(.+)$",
        r"^remind me to\s+(.+)$",
        r"^add reminder\s*[:\-]?\s*(.+)$",
    ]

    for pattern in patterns:
        match = re.match(pattern, user_message.strip(), re.IGNORECASE)
        if match:
            return match.group(1).strip(" .")

    return ""


def build_local_action_data(user_message: str) -> dict:
    summary = user_message.strip()
    if len(summary) > 100:
        summary = summary[:97].rstrip() + "..."

    return {
        "action": True,
        "task_type": infer_task_type(user_message),
        "summary": summary,
        "details": "POD used local action routing for this request.",
    }


def extract_email_recipient(user_message: str) -> str:
    match = EMAIL_PATTERN.search(user_message)
    return match.group(0) if match else ""


def infer_email_subject(user_message: str) -> str:
    lower = user_message.lower()
    if "watch" in lower and any(term in lower for term in ("return", "back", "give")):
        return "Request for Return of My Watch"
    if "leave" in lower:
        return "Formal Leave Request"
    if "meeting" in lower:
        return "Meeting Request"
    if "reminder" in lower:
        return "Friendly Reminder"
    return "Formal Request"


def infer_email_body(user_message: str) -> str:
    lower = user_message.lower()

    if "watch" in lower and any(term in lower for term in ("return", "back", "give")):
        return (
            "Dear Sir/Madam,\n\n"
            "I hope you are doing well. I am writing to request the return of my watch at your earliest convenience. "
            "It is important to me, and I would appreciate it if you could arrange to hand it back as soon as possible.\n\n"
            "Please let me know a suitable time to return it.\n\n"
            "Thank you for your cooperation.\n\n"
            "Sincerely,\n"
            "[Your Name]"
        )

    return (
        "Dear Sir/Madam,\n\n"
        "I hope you are doing well. I am writing regarding the following request:\n\n"
        f"{user_message.strip()}\n\n"
        "Please let me know if you need any further details.\n\n"
        "Thank you.\n\n"
        "Sincerely,\n"
        "[Your Name]"
    )


def build_email_draft(user_message: str) -> str:
    recipient = extract_email_recipient(user_message) or "[recipient email]"
    subject = infer_email_subject(user_message)
    body = infer_email_body(user_message)

    return (
        "### Draft Email\n"
        f"To: `{recipient}`\n"
        f"Subject: `{subject}`\n\n"
        "```text\n"
        f"{body}\n"
        "```"
    )


def extract_requested_count(text: str, default: int = POD_MAX_READ_ITEMS, minimum: int = 1, maximum: int = 5) -> int:
    digit_match = re.search(r"\b(\d+)\b", text)
    if digit_match:
        return max(minimum, min(maximum, int(digit_match.group(1))))

    lower = text.lower()
    for word, value in NUMBER_WORDS.items():
        if re.search(rf"\b{word}\b", lower):
            return max(minimum, min(maximum, value))

    return max(minimum, min(maximum, default))


def normalize_whitespace(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def sanitize_for_speech(text: str, max_chars: int = 700) -> str:
    sanitized = normalize_whitespace(text)
    if len(sanitized) <= max_chars:
        return sanitized
    return sanitized[: max_chars - 3].rstrip() + "..."


def run_local_command(command: list[str]) -> dict:
    try:
        completed = subprocess.run(command, capture_output=True, text=True, check=True)
        output = (completed.stdout or completed.stderr or "").strip()
        return {"success": True, "output": output}
    except FileNotFoundError as e:
        return {"success": False, "error": str(e)}
    except subprocess.CalledProcessError as e:
        output = (e.stderr or e.stdout or str(e)).strip()
        return {"success": False, "error": output or str(e)}


def run_osascript(lines: list[str]) -> dict:
    if not is_macos():
        return {"success": False, "error": "Local desktop automation is currently implemented only for macOS."}

    command = ["osascript"]
    for line in lines:
        command.extend(["-e", line])
    return run_local_command(command)


def speak_text_locally(text: str) -> dict:
    speech_text = sanitize_for_speech(text)
    if not speech_text:
        return {"success": False, "error": "There was nothing to read aloud."}

    return run_local_command(["say", "-v", POD_VOICE, "-r", str(POD_SPEECH_RATE), speech_text])


def open_target_locally(app_name: str, target: str = "") -> dict:
    command = ["open", "-a", app_name]
    if target:
        command.append(target)
    return run_local_command(command)


def open_named_app_locally(user_message: str) -> dict:
    lower = user_message.lower()
    if not any(verb in lower for verb in ("open", "launch", "start")):
        return {"handled": False}

    for alias, app_name in LOCAL_APP_ALIASES.items():
        if re.search(rf"\b{re.escape(alias)}\b", lower):
            result = open_target_locally(app_name)
            if not result["success"]:
                return {
                    "handled": True,
                    "success": False,
                    "action_status": "failed",
                    "content": (
                        f"⚠️ **{app_name} could not be opened automatically.**\n\n"
                        + result["error"]
                    ),
                }

            return {
                "handled": True,
                "success": True,
                "action_status": "executed",
                "content": f"✅ **{app_name} opened successfully.**\n\nPOD launched it locally on your Mac.",
            }

    return {"handled": False}


def infer_recent_read_target() -> str:
    for entry in reversed(get_conversation_history()):
        lower = entry.get("content", "").lower()
        if any(term in lower for term in ("mail", "email", "inbox")):
            return "mail"
        if "news" in lower:
            return "news"
    return "mail"


def is_mail_read_request(user_message: str) -> bool:
    lower = user_message.lower()
    if lower in {"read them", "read it", "read those"}:
        return infer_recent_read_target() == "mail"

    if not any(term in lower for term in ("mail", "email", "inbox")):
        return False

    return any(term in lower for term in ("read", "check", "show", "latest", "new", "unread"))


def is_news_read_request(user_message: str) -> bool:
    lower = user_message.lower()
    if lower in {"read them", "read it", "read those"}:
        return infer_recent_read_target() == "news"

    news_match = re.search(r"\bnews?\b", lower)
    if not news_match:
        return False

    return any(term in lower for term in ("read", "current", "latest", "today", "search", "headline"))


def is_email_compose_request(user_message: str) -> bool:
    lower = user_message.lower()
    if is_mail_read_request(user_message):
        return False

    if not any(term in lower for term in ("mail", "email")):
        return False

    return any(term in lower for term in ("send", "write", "compose", "draft", "reply"))


def open_email_draft_locally(user_message: str) -> dict:
    recipient = extract_email_recipient(user_message)
    subject = infer_email_subject(user_message)
    body = infer_email_body(user_message)

    result = run_osascript([
        'tell application "Mail"',
        'activate',
        'set newMessage to make new outgoing message with properties {visible:true, subject:' + json.dumps(subject) + ', content:' + json.dumps(body + "\n\n") + '}',
        'tell newMessage',
        'make new to recipient at end of to recipients with properties {address:' + json.dumps(recipient) + '}',
        'end tell',
        'end tell',
    ])
    if not result["success"]:
        return {
            "handled": True,
            "success": False,
            "action_status": "failed",
            "content": (
                "⚠️ **Email draft could not be opened automatically.**\n\n"
                + result["error"]
                + "\n\n"
                + build_email_draft(user_message)
            ),
        }

    return {
        "handled": True,
        "success": True,
        "action_status": "executed",
        "content": (
            "✅ **Mail draft opened successfully.**\n\n"
            "POD opened your default mail app with a prefilled draft.\n\n"
            + build_email_draft(user_message)
        ),
    }


def fetch_mail_items(limit: int) -> dict:
    result = run_osascript([
        f'set rowDelimiter to {json.dumps(MAIL_ROW_DELIMITER)}',
        f'set fieldDelimiter to {json.dumps(MAIL_FIELD_DELIMITER)}',
        'tell application "Mail"',
        'activate',
        'set targetMessages to (messages of inbox whose read status is false)',
        'if (count of targetMessages) is 0 then set targetMessages to messages of inbox',
        'set totalMessages to count of targetMessages',
        'if totalMessages is 0 then return ""',
        'set messageRows to {}',
        f'set limitCount to {limit}',
        'repeat with messageIndex from 1 to limitCount',
        'if messageIndex is greater than totalMessages then exit repeat',
        'set currentMessage to item messageIndex of targetMessages',
        'set senderValue to sender of currentMessage as string',
        'set subjectValue to subject of currentMessage as string',
        'set previewValue to ""',
        'try',
        'set previewValue to content of currentMessage as string',
        'on error',
        'set previewValue to ""',
        'end try',
        'if (length of previewValue) > 220 then set previewValue to (text 1 thru 220 of previewValue) & "..."',
        'set end of messageRows to senderValue & fieldDelimiter & subjectValue & fieldDelimiter & previewValue',
        'end repeat',
        'set AppleScript\'s text item delimiters to rowDelimiter',
        'set outputText to messageRows as text',
        'set AppleScript\'s text item delimiters to ""',
        'return outputText',
        'end tell',
    ])

    if not result["success"]:
        return result

    output = result.get("output", "").strip()
    if not output:
        return {"success": True, "items": []}

    items = []
    for row in output.split(MAIL_ROW_DELIMITER):
        parts = [part.strip() for part in row.split(MAIL_FIELD_DELIMITER)]
        if not parts or not parts[0]:
            continue

        sender = parts[0]
        subject = parts[1] if len(parts) > 1 and parts[1] else "No subject"
        preview = parts[2] if len(parts) > 2 else ""
        items.append({"sender": sender, "subject": subject, "preview": preview})

    return {"success": True, "items": items}


def build_mail_reading_text(messages: list[dict]) -> str:
    segments = []
    for index, message in enumerate(messages, start=1):
        segment = f"Email {index}. From {message['sender']}. Subject {message['subject']}."
        if message["preview"]:
            segment += f" Preview: {message['preview']}"
        segments.append(segment)

    return "Here are your latest emails. " + " ".join(segments)


def read_mail_locally(user_message: str) -> dict:
    limit = extract_requested_count(user_message)
    mail_result = fetch_mail_items(limit)
    if not mail_result["success"]:
        return {
            "handled": True,
            "success": False,
            "action_status": "failed",
            "content": (
                "⚠️ **Mail could not be read automatically.**\n\n"
                + mail_result["error"]
                + "\n\nMake sure Mail is available and this app has the required macOS Automation permissions."
            ),
        }

    messages = mail_result.get("items", [])
    if not messages:
        return {
            "handled": True,
            "success": True,
            "action_status": "executed",
            "content": "✅ **Mail checked successfully.**\n\nI did not find any messages to read right now.",
        }

    speech_result = speak_text_locally(build_mail_reading_text(messages))
    if not speech_result["success"]:
        return {
            "handled": True,
            "success": False,
            "action_status": "failed",
            "content": (
                "⚠️ **Mail was found, but the read-aloud step failed.**\n\n"
                + speech_result["error"]
            ),
        }

    mail_lines = [
        f"{index}. **From:** {message['sender']}  \n**Subject:** {message['subject']}"
        for index, message in enumerate(messages, start=1)
    ]
    return {
        "handled": True,
        "success": True,
        "action_status": "executed",
        "content": (
            "✅ **Mail read aloud in English.**\n\n"
            "POD opened Mail, checked your newest messages, and started reading them.\n\n"
            + "\n".join(mail_lines)
        ),
    }


def extract_news_topic(user_message: str) -> str:
    lower = user_message.lower()
    patterns = [
        r"news(?:\s+about|\s+on|\s+for)\s+(.+)$",
        r"read(?:\s+me)?\s+(?:the\s+)?news(?:\s+about|\s+on|\s+for)?\s+(.+)$",
        r"search(?:\s+for)?\s+(?:current|latest)?\s*news(?:\s+about|\s+on|\s+for)?\s+(.+)$",
    ]

    for pattern in patterns:
        match = re.search(pattern, lower, re.IGNORECASE)
        if match:
            topic = match.group(1).strip(" .")
            topic = re.sub(r"\b(?:from|in)\s+(?:safari|chrome)\b", "", topic, flags=re.IGNORECASE)
            return normalize_whitespace(topic)

    if re.search(r"\bcurrent news\b|\blatest news\b|\btoday'?s news\b", lower):
        return "current news"

    return "current news"


def fetch_news_headlines(topic: str, limit: int) -> dict:
    query = topic if topic and topic != "current news" else "latest news"
    rss_url = (
        "https://news.google.com/rss/search?q="
        + quote_plus(query)
        + "&hl=en-US&gl=US&ceid=US:en"
    )
    headers = {
        "User-Agent": "POD/1.0 (+https://localhost)",
    }

    try:
        response = requests.get(rss_url, timeout=10, headers=headers)
        response.raise_for_status()
        root = ET.fromstring(response.content)
    except Exception as exc:
        return {"success": False, "error": str(exc)}

    items = []
    for item in root.findall("./channel/item"):
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        if not title:
            continue
        headline = title.rsplit(" - ", 1)[0].strip()
        items.append({"title": headline, "link": link})
        if len(items) >= limit:
            break

    return {"success": True, "items": items}


def build_news_reading_text(headlines: list[dict], topic: str) -> str:
    intro = "Here are the latest news headlines."
    if topic and topic != "current news":
        intro = f"Here are the latest news headlines about {topic}."

    body = " ".join(
        f"Headline {index}. {headline['title']}."
        for index, headline in enumerate(headlines, start=1)
    )
    return f"{intro} {body}"


def read_news_locally(user_message: str) -> dict:
    topic = extract_news_topic(user_message)
    limit = extract_requested_count(user_message)
    search_query = topic if topic and topic != "current news" else "current news"
    search_url = f"https://www.google.com/search?tbm=nws&q={quote_plus(search_query)}"

    browser_result = open_target_locally("Google Chrome", search_url)
    if not browser_result["success"]:
        return {
            "handled": True,
            "success": False,
            "action_status": "failed",
            "content": (
                "⚠️ **Chrome could not be opened for the news search.**\n\n"
                + browser_result["error"]
            ),
        }

    headlines_result = fetch_news_headlines(topic, limit)
    if not headlines_result["success"]:
        return {
            "handled": True,
            "success": False,
            "action_status": "failed",
            "content": (
                "⚠️ **Chrome opened, but live news headlines could not be fetched.**\n\n"
                + headlines_result["error"]
                + "\n\nChrome is already open on the news search page, so you can still read the results there."
            ),
        }

    headlines = headlines_result.get("items", [])
    if not headlines:
        return {
            "handled": True,
            "success": False,
            "action_status": "failed",
            "content": "⚠️ **Chrome opened, but no news headlines were available to read.**",
        }

    speech_result = speak_text_locally(build_news_reading_text(headlines, topic))
    if not speech_result["success"]:
        return {
            "handled": True,
            "success": False,
            "action_status": "failed",
            "content": (
                "⚠️ **The news search opened, but the read-aloud step failed.**\n\n"
                + speech_result["error"]
            ),
        }

    headline_lines = [
        f"{index}. {headline['title']}"
        for index, headline in enumerate(headlines, start=1)
    ]
    return {
        "handled": True,
        "success": True,
        "action_status": "executed",
        "content": (
            "✅ **Current news opened in Chrome and read aloud in English.**\n\n"
            f"POD searched Google News for `{search_query}` and started reading the top headlines.\n\n"
            + "\n".join(headline_lines)
        ),
    }


def extract_spotify_query(user_message: str) -> str:
    patterns = [
        r"play\s+(.+?)\s+on\s+spotify",
        r"spotify\s+(?:and\s+)?play\s+(.+)",
        r"play\s+(.+?)\s+in\s+spotify",
    ]

    for pattern in patterns:
        match = re.search(pattern, user_message, re.IGNORECASE)
        if match:
            query = match.group(1).strip(" .")
            if query.lower() in {"music", "some music", "a song", "songs", "something"}:
                return ""
            return query

    return ""


def control_spotify_locally(user_message: str) -> dict:
    query = extract_spotify_query(user_message)

    launch_result = open_target_locally("Spotify")
    if not launch_result["success"]:
        return {
            "handled": True,
            "success": False,
            "action_status": "failed",
            "content": (
                "⚠️ **Spotify could not be opened automatically.**\n\n"
                + launch_result["error"]
            ),
        }

    if query:
        result = run_local_command(["open", f"spotify:search:{quote(query)}"])
        if not result["success"]:
            return {
                "handled": True,
                "success": False,
                "action_status": "failed",
                "content": (
                    "⚠️ **Spotify search could not be opened automatically.**\n\n"
                    + result["error"]
                ),
            }

        return {
            "handled": True,
            "success": True,
            "action_status": "executed",
            "content": (
                f"✅ **Spotify opened for `{query}`.**\n\n"
                "POD opened Spotify search locally."
            ),
        }

    result = run_osascript([
        'tell application "Spotify"',
        'activate',
        'play',
        'end tell',
    ])

    if not result["success"]:
        return {
            "handled": True,
            "success": False,
            "action_status": "failed",
            "content": (
                "⚠️ **Spotify could not be controlled automatically.**\n\n"
                + result["error"]
            ),
        }

    return {
        "handled": True,
        "success": True,
        "action_status": "executed",
        "content": "✅ **Spotify playback started.**\n\nPOD opened Spotify and started or resumed playback.",
    }


def try_local_automation(user_message: str, action_data: dict) -> dict:
    lower = user_message.lower()
    task_type = action_data.get("task_type", "general")

    if is_mail_read_request(user_message):
        return read_mail_locally(user_message)

    if is_news_read_request(user_message):
        return read_news_locally(user_message)

    if is_email_compose_request(user_message) or task_type == "email":
        return open_email_draft_locally(user_message)

    if "spotify" in lower or ("music" in lower and any(word in lower for word in ("play", "start", "resume", "open"))):
        return control_spotify_locally(user_message)

    app_open_result = open_named_app_locally(user_message)
    if app_open_result.get("handled"):
        return app_open_result

    return {"handled": False}


def should_run_local_first(user_message: str) -> bool:
    lower = user_message.lower()
    app_command = (
        any(re.search(rf"\b{verb}\b", lower) for verb in ("open", "launch", "start"))
        and any(re.search(rf"\b{re.escape(alias)}\b", lower) for alias in LOCAL_APP_ALIASES)
    )
    music_command = (
        re.search(r"\bspotify\b", lower) is not None
        or (
            re.search(r"\bmusic\b", lower) is not None
            and any(re.search(rf"\b{word}\b", lower) for word in ("play", "start", "resume", "open"))
        )
    )
    return (
        is_mail_read_request(user_message)
        or is_news_read_request(user_message)
        or music_command
        or app_command
    )


def build_local_action_response(action_data: dict, local_result: dict):
    update_history("assistant", local_result["content"])
    meta = {**action_data, "action_status": local_result["action_status"]}
    return jsonify({"type": "action", "content": local_result["content"], "meta": meta})


def get_local_assistant_response(user_message: str, backend_issue: str = "") -> dict:
    lower = user_message.lower().strip()
    task_text = extract_task_text(user_message)

    if task_text:
        save_local_task(task_text)
        return {
            "type": "chat",
            "content": (
                f"Task saved locally: `{task_text}`.\n\n"
                "I can keep simple tasks in this session even when OpenAI automation is unavailable."
            ),
        }

    if any(phrase in lower for phrase in ("show tasks", "list tasks", "my tasks", "what tasks")):
        tasks = get_local_tasks()
        if not tasks:
            return {
                "type": "chat",
                "content": "You do not have any locally saved tasks yet.",
            }

        task_lines = [f"{index}. {task['text']}" for index, task in enumerate(tasks, start=1)]
        return {
            "type": "chat",
            "content": "Your locally saved tasks:\n\n" + "\n".join(task_lines),
        }

    if any(phrase in lower for phrase in ("clear tasks", "delete tasks", "remove tasks")):
        clear_local_tasks()
        return {
            "type": "chat",
            "content": "Local task list cleared.",
        }

    if any(phrase in lower for phrase in ("what can you do", "what can you help", "help me automate", "capabilities")):
        return {
            "type": "chat",
            "content": (
                "POD is running in local assistant mode right now.\n\n"
                "I can greet users, explain capabilities, save simple tasks in this session, list saved tasks, open "
                "common Mac apps, draft emails, control Spotify, read recent Mail messages aloud, and open Chrome to "
                "search and read current news in English. When OpenAI is available, I can also handle richer AI conversations."
            ),
        }

    if is_action_request(user_message):
        return {
            "type": "chat",
            "content": (
                "I understood that as an automation request.\n\n"
                "Right now I can handle several local Mac actions directly, and richer workflow execution still needs a "
                "working `N8N_WEBHOOK_URL` plus an available OpenAI backend."
            ),
        }

    if lower in {"hi", "hello", "hey", "ok", "okay"}:
        return {
            "type": "chat",
            "content": (
                "Hi. POD is online and running in local mode right now. You can chat, ask what I can do, or say "
                "`create a task: ...`, `read my latest emails`, or `read current news`."
            ),
        }

    if "n8n" in lower:
        return {
            "type": "chat",
            "content": (
                "n8n is the workflow engine this app uses for automation. Once `N8N_WEBHOOK_URL` is configured, "
                "POD can send tasks to your workflows."
            ),
        }

    fallback_note = ""
    if backend_issue:
        fallback_note = "\n\nOpenAI is temporarily unavailable, so I answered in local mode instead."

    return {
        "type": "chat",
        "content": (
            "POD is available in local mode. I can help with simple guidance, locally saved tasks, Mail reading, "
            "Chrome news reading, app launching, and Spotify control. Try `what can you do`, `show tasks`, "
            "`read my latest emails`, or `create a task: review report`."
            + fallback_note
        ),
    }


def call_openai(user_message: str) -> dict:
    if not client:
        return get_local_assistant_response(user_message)

    history = get_conversation_history()
    messages = [{"role": "system", "content": SYSTEM_PROMPT}] + history + [{"role": "user", "content": user_message}]

    try:
        response = client.chat.completions.create(
            model=OPENAI_MODEL,
            messages=messages,
            temperature=0.7,
            max_tokens=800,
        )
        reply = response.choices[0].message.content.strip()

        # Try to parse as action JSON
        try:
            parsed = json.loads(reply)
            if isinstance(parsed, dict) and parsed.get("action") is True:
                return {"type": "action", "data": parsed, "raw": reply}
        except (json.JSONDecodeError, ValueError):
            pass

        return {"type": "chat", "content": reply}

    except Exception as e:
        return get_local_assistant_response(user_message, backend_issue=str(e))


def call_n8n(task: str, task_type: str = "general", extra: dict = None) -> dict:
    if not N8N_WEBHOOK_URL:
        return {"success": False, "error": "n8n not configured. Set N8N_WEBHOOK_URL in .env."}

    payload = {
        "task": task,
        "task_type": task_type,
        "timestamp": datetime.utcnow().isoformat(),
        "source": "pod-assistant",
        **(extra or {})
    }
    try:
        resp = requests.post(N8N_WEBHOOK_URL, json=payload, timeout=10)
        if resp.status_code in (200, 201):
            response_text = (resp.text or "").strip()

            if is_test_webhook_url(N8N_WEBHOOK_URL):
                return {
                    "success": False,
                    "captured": True,
                    "error": (
                        "Request reached webhook.site, but webhook.site only records the payload. "
                        "It does not execute an email or workflow. Replace `N8N_WEBHOOK_URL` with a real n8n webhook URL."
                    ),
                    "data": {"message": response_text},
                }

            try:
                return {"success": True, "data": resp.json()}
            except Exception:
                return {"success": True, "data": {"message": response_text}}
        return {"success": False, "error": f"n8n returned status {resp.status_code}"}
    except requests.exceptions.ConnectionError:
        return {"success": False, "error": "Could not connect to n8n. Check N8N_WEBHOOK_URL."}
    except requests.exceptions.Timeout:
        return {"success": False, "error": "n8n request timed out."}
    except Exception as e:
        return {"success": False, "error": str(e)}


def call_openclow(action: str, params: dict = None) -> dict:
    if not OPENCLOW_API_URL:
        return {"success": False, "error": "OpenClow not configured."}
    if not OPENCLOW_API_KEY:
        return {"success": False, "error": "OpenClow API key not configured."}
    try:
        headers = {"Authorization": f"Bearer {OPENCLOW_API_KEY}", "Content-Type": "application/json"}
        payload = {"action": action, "params": params or {}, "timestamp": datetime.utcnow().isoformat()}
        resp = requests.post(f"{OPENCLOW_API_URL}/execute", json=payload, headers=headers, timeout=10)
        return {"success": resp.status_code == 200, "data": resp.json()}
    except Exception as e:
        return {"success": False, "error": str(e)}


def dispatch_action_request(user_message: str, action_data: dict):
    local_result = try_local_automation(user_message, action_data)
    if local_result.get("handled"):
        return build_local_action_response(action_data, local_result)

    n8n_result = call_n8n(
        task=user_message,
        task_type=action_data.get("task_type", "general"),
        extra={"ai_summary": action_data.get("summary", "")},
    )

    openclow_result = None
    if OPENCLOW_API_URL or OPENCLOW_API_KEY:
        openclow_result = call_openclow(action_data.get("task_type", "general"), {"task": user_message})

    executed = bool(n8n_result.get("success")) or bool(openclow_result and openclow_result.get("success"))
    captured_only = bool(n8n_result.get("captured"))

    if executed:
        headline = f"✅ **Automation sent:** {action_data.get('summary', user_message)}"
        action_status = "executed"
    elif captured_only:
        headline = f"⚠️ **Automation not executed yet:** {action_data.get('summary', user_message)}"
        action_status = "captured"
    else:
        headline = f"⚠️ **Automation failed:** {action_data.get('summary', user_message)}"
        action_status = "failed"

    reply_parts = [
        headline,
        action_data.get("details", ""),
        '🔗 n8n: ' + (
            n8n_result.get("data", {}).get("message", "Workflow triggered")
            if n8n_result.get("success")
            else '⚠️ n8n: ' + n8n_result.get("error", "Unknown error")
        ),
    ]

    if openclow_result:
        reply_parts.append(
            '🔌 OpenClow: OK' if openclow_result['success'] else '⚠️ OpenClow: ' + openclow_result.get('error', '')
        )

    if action_data.get("task_type") == "email" and not executed:
        reply_parts.append(
            "No real email service completed this request, so POD created a draft you can use right now.\n\n"
            + build_email_draft(user_message)
        )

    reply_text = "\n\n".join(part for part in reply_parts if part)

    update_history("assistant", reply_text)
    meta = {**action_data, "action_status": action_status}
    return jsonify({"type": "action", "content": reply_text, "meta": meta})


# ── Routes ─────────────────────────────────────────────────────────────────────

@app.route("/")
def index():
    return render_template("index.html")


@app.route("/chat", methods=["POST"])
def chat():
    data = request.get_json()
    user_message = (data or {}).get("message", "").strip()

    if not user_message:
        return jsonify({"type": "error", "content": "Empty message."}), 400

    update_history("user", user_message)

    # Step 1: Pre-classify locally for speed
    if is_action_request(user_message):
        local_action_data = build_local_action_data(user_message)
        if should_run_local_first(user_message):
            local_result = try_local_automation(user_message, local_action_data)
            if local_result.get("handled"):
                return build_local_action_response(local_action_data, local_result)

        # Step 2: Still ask OpenAI to parse + structure it
        ai_result = call_openai(user_message)

        if ai_result["type"] == "action":
            return dispatch_action_request(user_message, ai_result["data"])

        # Fall back to local action routing when OpenAI is unavailable or does not return structured JSON
        return dispatch_action_request(user_message, local_action_data)

    # Pure chat path
    ai_result = call_openai(user_message)
    content   = ai_result.get("content", "I'm not sure how to respond to that.")
    update_history("assistant", content)
    return jsonify({"type": ai_result["type"], "content": content})


@app.route("/trigger", methods=["POST"])
def trigger():
    """Direct n8n webhook trigger endpoint."""
    data        = request.get_json() or {}
    task        = data.get("task", "manual trigger")
    task_type   = data.get("task_type", "manual")
    result      = call_n8n(task, task_type, data.get("extra"))
    return jsonify(result)


@app.route("/clear", methods=["POST"])
def clear():
    session.pop("history", None)
    return jsonify({"status": "cleared"})


@app.route("/history", methods=["GET"])
def history():
    return jsonify({"history": get_conversation_history()})


@app.route("/status", methods=["GET"])
def status():
    return jsonify({
        "openai":   bool(OPENAI_API_KEY),
        "n8n":      bool(N8N_WEBHOOK_URL and "your-n8n" not in N8N_WEBHOOK_URL),
        "openclow": bool(OPENCLOW_API_URL and OPENCLOW_API_KEY),
    })


if __name__ == "__main__":
    host = os.environ.get("FLASK_HOST", "127.0.0.1")
    port = int(os.environ.get("FLASK_PORT", "5000"))
    debug = get_bool_env("FLASK_DEBUG", default=False)

    print(f"POD Assistant starting on http://{host}:{port}")
    app.run(debug=debug, host=host, port=port)
