# POD — AI Assistant

A personal AI assistant built with Flask + OpenAI GPT that classifies user messages as chat or automation tasks, and routes action-based requests to n8n workflows or OpenClow plugins.

---

## Quick Start

```bash
# 1. Clone / enter the project folder
cd ai_assistant

# 2. Create a virtual environment
python -m venv venv
source venv/bin/activate   # Windows: venv\Scripts\activate

# 3. Install dependencies
pip install -r requirements.txt

# 4. Configure environment
cp .env.example .env
# → Open .env and fill in OPENAI_API_KEY (and optionally N8N_WEBHOOK_URL)

# 5. Run
python app.py
# → Open http://127.0.0.1:5000
```

---

## Project Structure

```
ai_assistant/
├── app.py                  # Flask backend
├── requirements.txt        # Python dependencies
├── .env.example            # Environment variable template
├── templates/
│   └── index.html          # Chat UI
└── static/
    ├── style.css           # Dark luxury theme
    └── script.js           # Chat logic + API calls
```

---

## Environment Variables

| Variable           | Required | Description                                 |
|--------------------|----------|---------------------------------------------|
| `FLASK_SECRET_KEY` | Yes      | Random string for session security          |
| `OPENAI_API_KEY`   | Yes      | OpenAI API key (platform.openai.com)        |
| `OPENAI_MODEL`     | No       | Chat model to use (default: `gpt-4o-mini`)  |
| `N8N_WEBHOOK_URL`  | No       | n8n Webhook URL for task automation         |
| `OPENCLOW_API_URL` | No       | OpenClow base URL for plugin execution      |
| `OPENCLOW_API_KEY` | No       | OpenClow API key                            |
| `POD_VOICE`        | No       | macOS `say` voice for read-aloud            |
| `POD_SPEECH_RATE`  | No       | macOS `say` speech rate                     |
| `POD_MAX_READ_ITEMS` | No     | Default number of mail/news items to read   |

---

## API Routes

| Route        | Method | Description                                      |
|--------------|--------|--------------------------------------------------|
| `/`          | GET    | Serves the chat UI                               |
| `/chat`      | POST   | Main message handler (OpenAI + routing logic)    |
| `/trigger`   | POST   | Direct n8n webhook trigger                       |
| `/clear`     | POST   | Clears conversation history from session         |
| `/history`   | GET    | Returns current session conversation history     |
| `/status`    | GET    | Returns connection status for all integrations   |

---

## How the Task Classification Works

1. **Local keyword scan** — checks for action words (`send`, `schedule`, `email`, `create`, `run`, `trigger`, etc.)
2. **OpenAI classification** — sends the message to GPT with a system prompt that asks it to return structured JSON for action tasks
3. **Routing decision:**
   - Action → POST to n8n webhook + (optional) OpenClow
   - Chat → return GPT reply directly

---

## Setting Up n8n

1. Install n8n: `npm install -g n8n` or use [n8n.cloud](https://n8n.cloud)
2. Start n8n: `n8n start`
3. Create a new workflow → add a **Webhook** trigger node
4. Copy the webhook URL and paste it into `.env` as `N8N_WEBHOOK_URL`
5. Add downstream nodes (send email, create Notion task, post to Slack, etc.)

The payload sent to n8n looks like:
```json
{
  "task": "Send an email to the team about tomorrow's standup",
  "task_type": "email",
  "timestamp": "2024-01-15T10:30:00",
  "source": "pod-assistant",
  "ai_summary": "Schedule and send a team email"
}
```

---

## Setting Up OpenClow (Optional)

OpenClow is an agent/plugin platform. To integrate:

1. Set `OPENCLOW_API_URL` to your OpenClow instance base URL
2. Set `OPENCLOW_API_KEY` to your API key
3. POD will POST to `{OPENCLOW_API_URL}/execute` for action tasks

---

## Memory

POD stores the last 10 messages in Flask's server-side session and includes them as context in every OpenAI request. Use `/clear` or the trash icon to reset.

---

## Local Mac Commands

POD now handles several commands locally before calling OpenAI, which keeps common desktop actions faster and cheaper:

- `read my latest emails`
- `read current news`
- `read news about ai`
- `open chrome`
- `open mail`
- `play chill music on spotify`

Mail and read-aloud actions rely on macOS Automation / Accessibility permissions and the built-in `say` command.

---

## Customization

- **System prompt**: Edit `SYSTEM_PROMPT` in `app.py`
- **Action keywords**: Edit `ACTION_KEYWORDS` list in `app.py`
- **GPT model**: Change `OPENAI_MODEL` or edit `call_openai()`
- **Memory size**: Change the `-10` slice in `update_history()`
- **Theme colors**: Edit CSS variables in `static/style.css` `:root` block
