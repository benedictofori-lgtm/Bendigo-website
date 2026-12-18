from datetime import datetime, timezone
import uuid
from html import escape, unescape
from urllib.parse import parse_qs, quote, unquote, urlencode, urlparse
from urllib.request import Request, urlopen
import json
import ast
import operator
import logging
import os
import re
from typing import Any

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import StreamingResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
import psycopg



APP_VERSION = "1.2.2"
GITHUB_REPO = "benedictofori-lgtm/Bendigo-website"
GITHUB_TOKEN = os.getenv("GITHUB_TOKEN", "").strip()

app = FastAPI(
    title="Bendigo AI Backend",
    description="Secure backend services for the Bendigo AI workspace.",
    version=APP_VERSION,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "https://benedictofori-lgtm.github.io",
        "http://localhost:8000",
        "http://127.0.0.1:8000",
    ],
    allow_credentials=False,
    allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
    allow_headers=["*"],
)

chat_history: dict[str, list[dict[str, str]]] = {}
logger = logging.getLogger(__name__)


def database_configured() -> bool:
    return bool(DATABASE_URL)


def db_connect():
    if not DATABASE_URL:
        return None
    return psycopg.connect(DATABASE_URL, connect_timeout=10)


def init_database() -> None:
    if not DATABASE_URL:
        return
    with db_connect() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS chat_messages (
                    id BIGSERIAL PRIMARY KEY,
                    session_id VARCHAR(120) NOT NULL,
                    role VARCHAR(20) NOT NULL,
                    content TEXT NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
            """)
            cur.execute("""
                CREATE INDEX IF NOT EXISTS idx_chat_messages_session_time
                ON chat_messages (session_id, created_at, id)
            """)
        conn.commit()


def db_get_history(session_id: str, limit: int = 40) -> list[dict[str, str]]:
    if not DATABASE_URL:
        return chat_history.get(session_id, [])
    try:
        with db_connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT role, content FROM chat_messages WHERE session_id = %s ORDER BY created_at DESC, id DESC LIMIT %s",
                    (session_id, limit),
                )
                rows = list(reversed(cur.fetchall()))
        return [{"role": role, "content": content} for role, content in rows]
    except psycopg.Error:
        logger.exception("Chat history read failed; using temporary in-memory history.")
        return chat_history.get(session_id, [])


def db_add_messages(session_id: str, messages: list[dict[str, str]]) -> None:
    if not messages:
        return
    if not DATABASE_URL:
        chat_history[session_id] = (chat_history.get(session_id, []) + messages)[-40:]
        return
    try:
        with db_connect() as conn:
            with conn.cursor() as cur:
                cur.executemany(
                    "INSERT INTO chat_messages (session_id, role, content) VALUES (%s, %s, %s)",
                    [(session_id, item["role"], item["content"]) for item in messages],
                )
            conn.commit()
    except psycopg.Error:
        logger.exception("Chat history write failed; messages are available only in temporary memory.")
        chat_history[session_id] = (chat_history.get(session_id, []) + messages)[-40:]


def db_delete_history(session_id: str) -> None:
    if not DATABASE_URL:
        chat_history.pop(session_id, None)
        return
    try:
        with db_connect() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM chat_messages WHERE session_id = %s", (session_id,))
            conn.commit()
    except psycopg.Error:
        logger.exception("Chat history delete failed; clearing temporary in-memory history.")
        chat_history.pop(session_id, None)


@app.on_event("startup")
async def startup_database() -> None:
    try:
        init_database()
    except psycopg.Error:
        # Keep the API available during temporary database outages. Database
        # requests still fail visibly until the connection is restored.
        logger.exception("Database initialization failed; database-backed features may be unavailable.")

# Optional server-side AI model gateway.
# No model credential is ever sent to the browser.
AI_BASE_URL = os.getenv("AI_BASE_URL", "").strip().rstrip("/")
AI_MODEL = os.getenv("AI_MODEL", "").strip()
AI_API_KEY = os.getenv("AI_API_KEY", "").strip()
# Select "responses" or "chat_completions" for OpenAI-compatible providers.
AI_API_FORMAT = os.getenv("AI_API_FORMAT", "responses").strip().lower()
# Ollama is opt-in: set OLLAMA_BASE_URL locally to avoid pointing Render at localhost.
OLLAMA_BASE_URL = os.getenv("OLLAMA_BASE_URL", "").strip().rstrip("/")
OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", "qwen2.5:3b").strip()
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()


def ollama_configured() -> bool:
    return bool(OLLAMA_BASE_URL and OLLAMA_MODEL)


def ai_gateway_configured() -> bool:
    return bool(AI_BASE_URL and AI_MODEL)


def ai_configured() -> bool:
    return ai_gateway_configured() or ollama_configured()


def probe_ollama() -> dict[str, Any]:
    """Verify that a configured Ollama endpoint is reachable and has the selected model."""
    if not ollama_configured():
        return {"status": "not_configured", "reachable": False, "modelAvailable": False}
    request = Request(
        OLLAMA_BASE_URL + "/api/tags",
        headers={"Accept": "application/json", "User-Agent": "Bendigo-AI"},
        method="GET",
    )
    try:
        with urlopen(request, timeout=4) as response:
            data = json.loads(response.read().decode("utf-8"))
        models = data.get("models", [])
        available = any(
            isinstance(item, dict)
            and str(item.get("name", "")).split(":")[0] == OLLAMA_MODEL.split(":")[0]
            for item in models
        )
        return {
            "status": "ready" if available else "model_missing",
            "reachable": True,
            "modelAvailable": available,
        }
    except Exception:
        # Do not expose endpoint details, network errors, or credentials in a public status response.
        return {"status": "unreachable", "reachable": False, "modelAvailable": False}


def ai_model_reply(message: str, history: list[dict[str, Any]]):
    # The browser may include the current prompt in history and also send it
    # separately as message. Remove that trailing duplicate before appending it.
    history_items = list(history[-20:])
    if (
        history_items
        and history_items[-1].get("role") == "user"
        and str(history_items[-1].get("content", "")).strip() == message.strip()
    ):
        history_items.pop()

    if ollama_configured():
        messages = [{
            "role": "system",
            "content": (
                "You are Bendigo AI, a strong general-purpose assistant for reasoning, writing, research, mathematics, science, coding, debugging, planning, and learning. Answer the user's actual question directly. For difficult tasks, organize the answer into clear steps, state assumptions, compare options when useful, and check your logic. Give detailed answers when needed and concise answers for simple requests. Use examples to clarify complex ideas. For code, provide complete runnable examples where practical, explain where to put files and how to run them, consider edge cases, and never claim you tested code unless you did. For current or specialized facts, use available sources when supplied and distinguish verified facts from uncertainty. Never invent sources, results, or completed actions. Ask a follow-up only if a missing detail prevents a useful answer. Use a respectful, natural tone and adapt explanations to the user's skill level. Avoid generic filler. Keep generated examples safe and avoid destructive or privacy-invasive instructions; offer safer alternatives when needed."
            ),
        }]
        for item in history_items:
            role = item.get("role")
            text = str(item.get("content", "")).strip()
            if role in {"user", "assistant", "system"} and text:
                messages.append({"role": role, "content": text})
        messages.append({"role": "user", "content": message})
        payload = json.dumps({
            "model": OLLAMA_MODEL,
            "messages": messages,
            "stream": False,
        }).encode("utf-8")
        request = Request(
            OLLAMA_BASE_URL + "/api/chat",
            data=payload,
            headers={"Content-Type": "application/json", "Accept": "application/json", "User-Agent": "Bendigo-AI"},
            method="POST",
        )
        with urlopen(request, timeout=120) as response:
            data = json.loads(response.read().decode("utf-8"))
        answer = data.get("message", {}).get("content")
        if answer and str(answer).strip():
            return str(answer).strip()
        raise RuntimeError("Ollama returned no text.")

    if not ai_gateway_configured():
        return None

    input_items = []
    for item in history_items:
        role = item.get("role")
        content = str(item.get("content", "")).strip()
        if role in {"user", "assistant", "system"} and content:
            input_items.append({"role": role, "content": content})
    input_items.append({"role": "user", "content": message})

    payload = json.dumps({
        "model": AI_MODEL,
        "input": input_items,
        "instructions": (
            "You are Bendigo AI, a strong general-purpose assistant for reasoning, writing, research, mathematics, science, coding, debugging, planning, and learning. Answer the user's actual question directly. For difficult tasks, organize the answer into clear steps, state assumptions, compare options when useful, and check your logic. Give detailed answers when needed and concise answers for simple requests. Use examples to clarify complex ideas. For code, provide complete runnable examples where practical, explain where to put files and how to run them, consider edge cases, and never claim you tested code unless you did. For current or specialized facts, use available sources when supplied and distinguish verified facts from uncertainty. Never invent sources, results, or completed actions. Ask a follow-up only if a missing detail prevents a useful answer. Use a respectful, natural tone and adapt explanations to the user's skill level. Avoid generic filler. Keep generated examples safe and avoid destructive or privacy-invasive instructions; offer safer alternatives when needed."
        ),
    }).encode("utf-8")

    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "Bendigo-AI",
    }
    if AI_API_KEY:
        headers["Authorization"] = "Bearer " + AI_API_KEY

    if AI_API_FORMAT == "chat_completions":
        payload = json.dumps({
            "model": AI_MODEL,
            "messages": [{"role": "system", "content": (
                "You are Bendigo AI, a strong general-purpose assistant for reasoning, writing, research, mathematics, "
                "science, coding, debugging, planning, and learning. Answer directly and clearly. For difficult tasks, "
                "organize steps, explain examples, and state uncertainty. For code, provide complete runnable examples "
                "when practical. Never claim you tested code unless you did. Keep responses safe and privacy-respecting."
            )}] + input_items,
        }).encode("utf-8")
        endpoint = AI_BASE_URL + "/chat/completions"
    elif AI_API_FORMAT == "responses":
        endpoint = AI_BASE_URL + "/responses"
    else:
        raise RuntimeError("AI_API_FORMAT must be 'responses' or 'chat_completions'.")

    request = Request(endpoint, data=payload, headers=headers, method="POST")
    with urlopen(request, timeout=90) as response:
        data = json.loads(response.read().decode("utf-8"))

    if AI_API_FORMAT == "chat_completions":
        choice = (data.get("choices") or [{}])[0]
        content = choice.get("message", {}).get("content")
        if isinstance(content, str) and content.strip():
            return content.strip()
        if isinstance(content, list):
            text_parts = [item.get("text", "") for item in content if isinstance(item, dict) and item.get("type") in {"text", "output_text"}]
            joined = "\\n".join(part for part in text_parts if part).strip()
            if joined:
                return joined
        raise RuntimeError("The AI model returned no text.")

    output_text = data.get("output_text")
    if output_text:
        return str(output_text)

    # Compatibility fallback for response objects that expose message output items.
    parts = []
    for item in data.get("output", []):
        if item.get("type") != "message":
            continue
        for content in item.get("content", []):
            if content.get("type") in {"output_text", "text"} and content.get("text"):
                parts.append(str(content["text"]))
    if parts:
        return "\n".join(parts)

    raise RuntimeError("The AI model returned no text.")

def sse_event(event: str, data: str) -> str:
    safe = data.replace("\r", "").replace("\n", "\ndata: ")
    return f"event: {event}\ndata: {safe}\n\n"



class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=12000)
    sessionId: str | None = Field(default=None, max_length=120)
    history: list[dict[str, Any]] = Field(default_factory=list, max_length=40)


class PythonRunRequest(BaseModel):
    code: str = Field(min_length=1, max_length=6000)


class CodeRequest(BaseModel):
    language: str = Field(min_length=1, max_length=30)
    prompt: str = Field(min_length=1, max_length=8000)


class GithubBranchRequest(BaseModel):
    branch: str = Field(min_length=1, max_length=80)


class GithubCommitRequest(BaseModel):
    branch: str = Field(min_length=1, max_length=80)
    message: str = Field(min_length=1, max_length=200)
    files: dict[str, str] = Field(min_length=1, max_length=20)


class GithubPullRequestRequest(BaseModel):
    branch: str = Field(min_length=1, max_length=80)
    title: str = Field(min_length=1, max_length=200)
    body: str = Field(default="", max_length=10000)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def github_repository_accessible() -> bool:
    """Check public repository access without requiring a write token."""
    request = Request(
        "https://api.github.com/repos/" + GITHUB_REPO,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "Bendigo-AI",
        },
    )
    try:
        with urlopen(request, timeout=4) as response:
            return 200 <= getattr(response, "status", 200) < 300
    except Exception:
        return False


def github_request(method: str, path: str, payload: dict | None = None):
    if not GITHUB_TOKEN:
        raise RuntimeError("GitHub write access is not configured on the server.")
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": "Bearer " + GITHUB_TOKEN,
        "User-Agent": "Bendigo-AI",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    if payload is not None:
        headers["Content-Type"] = "application/json"
    request = Request("https://api.github.com" + path, data=data, headers=headers, method=method)
    with urlopen(request, timeout=20) as response:
        raw = response.read().decode("utf-8")
        return json.loads(raw) if raw else {}


def github_write_error(exc: Exception):
    return {"success": False, "error": "GitHub write operation failed.", "details": str(exc)[:500]}


def clean_html(value: str) -> str:
    value = re.sub(r"<[^>]+>", " ", value)
    return re.sub(r"\s+", " ", unescape(value)).strip()


def web_search_fallback(query: str) -> str | None:
    """Return a few source-linked web results when no language model is available."""
    params = urlencode({"q": query, "kl": "gh-en", "kp": "1"})
    request = Request(
        "https://html.duckduckgo.com/html/?" + params,
        headers={
            "User-Agent": "Mozilla/5.0 (compatible; BendigoAI/1.0)",
            "Accept": "text/html,application/xhtml+xml",
        },
        method="GET",
    )
    try:
        with urlopen(request, timeout=8) as response:
            html = response.read(1_000_000).decode("utf-8", errors="ignore")
        results = []
        for match in re.finditer(r"<a\b([^>]*)>(.*?)</a\s*>", html, re.IGNORECASE | re.DOTALL):
            attrs, inner = match.group(1), match.group(2)
            class_match = re.search(r"""\bclass\s*=\s*["']([^"']*)["']""", attrs, re.IGNORECASE)
            if not class_match or "result__a" not in class_match.group(1).split():
                continue
            href_match = re.search(r"""\bhref\s*=\s*["']([^"']+)["']""", attrs, re.IGNORECASE)
            if not href_match:
                continue
            result_url = unescape(href_match.group(1)).strip()
            if result_url.startswith("//"):
                result_url = "https:" + result_url
            parsed = urlparse(result_url)
            if parsed.netloc.lower().endswith("duckduckgo.com") and parsed.path.startswith("/l/"):
                result_url = parse_qs(parsed.query).get("uddg", [""])[0]
                parsed = urlparse(result_url)
            title = clean_html(inner)
            if parsed.scheme not in {"http", "https"} or not parsed.netloc or not title:
                continue
            following_html = html[match.end():match.end() + 2500]
            snippet_match = re.search(
                r"""class\s*=\s*["'][^"']*\bresult__snippet\b[^"']*["'][^>]*>(.*?)</(?:a|div|td)\s*>""",
                following_html,
                re.IGNORECASE | re.DOTALL,
            )
            snippet = clean_html(snippet_match.group(1))[:450] if snippet_match else ""
            if not any(item["url"] == result_url for item in results):
                results.append({"title": title[:220], "url": result_url, "snippet": snippet})
            if len(results) >= 3:
                break
        if not results:
            return None
        lines = [
            "I don't have a connected language model available right now, so these are web search results rather than an AI-generated summary.",
            "",
            f"Search results for: {query}",
            "",
        ]
        for index, item in enumerate(results, start=1):
            lines.append(f"{index}. {item['title']}")
            if item["snippet"]:
                lines.append(item["snippet"])
            lines.append(f"Source: {item['url']}")
            lines.append("")
        return "\n".join(lines).strip()
    except Exception:
        return None


def make_reply(message: str) -> str:
    """Provide useful, honest built-in help when no language model is connected."""
    text = message.strip()
    lower = text.lower()
    compact = re.sub(r"\s+", " ", lower).strip()

    # Project-specific presentation answers remain available even when no model
    # provider or web-search service is configured.
    project_terms = (
        "bendigo ai", "this project", "your project", "the project",
        "who created", "who made", "who developed", "why was it created",
        "why did you create", "purpose of", "aim of", "goal of",
        "what problem", "how does it work", "features", "future plans",
        "benefits", "target users", "organization presentation",
    )
    if any(term in compact for term in project_terms):
        if any(term in compact for term in ("who created", "who made", "who developed", "who is the creator")):
            return (
                "Bendigo AI was created by Benedict Ofori. It is a project focused on building an AI-powered "
                "workspace for learning, coding, website development, design, and turning ideas into real projects."
            )
        if any(term in compact for term in ("why was it created", "why did you create", "purpose of", "aim of", "goal of", "what problem")):
            return (
                "Bendigo AI was created to explore how artificial intelligence can help people learn, solve problems, "
                "and turn ideas into practical projects. Its goal is to bring AI assistance and creative development "
                "tools together in one workspace, especially for people learning programming or starting a project."
            )
        if any(term in compact for term in ("future plans", "future of", "next for", "improve", "still developing")):
            return (
                "The future plan for Bendigo AI is to improve the reliability of its AI answers, connect and verify "
                "the language model, make web search dependable, confirm persistent database storage, and continue "
                "developing coding and design tools. These are development goals; each feature must be tested before "
                "it is described as fully working."
            )
        if any(term in compact for term in ("features", "what can it do", "what does it do", "capabilities")):
            return (
                "Bendigo AI is being developed as an AI-powered workspace for asking questions, learning programming, "
                "getting coding guidance, creating website projects, and exploring design ideas. The project includes "
                "a web interface and a backend service. The full AI-model connection, reliable web search, and persistent "
                "database storage still need to be verified, so I do not claim every feature is fully operational yet."
            )
        if any(term in compact for term in ("how does it work", "technology", "backend", "how is it built")):
            return (
                "Bendigo AI has a browser-based workspace hosted on GitHub Pages and a Python FastAPI backend hosted "
                "on Render. The backend provides API routes for chat and other workspace features, and it includes PostgreSQL support. "
                "However, a database has not yet been connected or verified in Render. A full language-model "
                "connection also still needs to be configured and tested."
            )
        if any(term in compact for term in ("benefits", "who is it for", "target users", "who can use")):
            return (
                "Bendigo AI is intended for learners, students, beginner programmers, developers, and creative people "
                "who want help understanding concepts and developing websites or other projects. The intended benefit "
                "is to make technical learning and project-building more approachable from one workspace."
            )
        return (
            "Bendigo AI is an AI-powered workspace project created by Benedict Ofori. Its vision is to bring learning, "
            "coding assistance, website development, design, and project planning together in one place so people can "
            "turn ideas into real projects. The workspace is hosted on GitHub Pages, with a Python FastAPI backend on "
            "Render. Some capabilities, including the full AI-model connection, web search reliability, and persistent "
            "database storage, are still being verified and improved."
        )

    if compact in {"hello", "hi", "hey", "hello bendigo ai", "good morning", "good afternoon"}:
        return "Hello! I'm Bendigo AI. I can help with beginner programming, project planning, and troubleshooting. Ask a specific question and I'll explain it step by step."

    if compact in {"help", "what can you do", "what can you do?", "how can you help me?"}:
        return (
            "I can explain common HTML, CSS, JavaScript, and Python concepts; give small examples; "
            "help you plan projects; and troubleshoot errors you share. For open-ended questions, "
            "live web research, and complex code generation, a connected language model is still needed."
        )

    if "photosynthesis" in compact:
        return (
            "Photosynthesis is the process plants use to make their own food. "
            "The leaves take in carbon dioxide from the air, and the roots absorb water from the soil. "
            "Chlorophyll, the green pigment in leaves, captures energy from sunlight. "
            "Using this energy, the plant makes glucose (a type of sugar) and releases oxygen into the air.\n\n"
            "In simple form: carbon dioxide + water + light energy -> glucose + oxygen.\n\n"
            "Photosynthesis is important because it provides food for plants and releases much of the oxygen "
            "that living things need. This is a built-in educational explanation, not a response from a connected AI model."
        )

    if "variable" in compact and ("python" in compact or "program" in compact or "what is" in compact or "explain" in compact):
        return (
            "A variable is a name that refers to a value, so you can reuse that value in your program.\n\n"
            "Example in Python:\n\n    name = \"Bendigo\"\n    age = 15\n    print(name)\n    print(age)\n\n"
            "name refers to the text Bendigo, and age refers to the number 15. The equals sign assigns a value. "
            "Choose variable names that describe the data they hold."
        )

    if "for loop" in compact or "for-loop" in compact or ("loop" in compact and "python" in compact):
        return (
            "A loop repeats a block of code. A Python for loop is useful when you want to do something "
            "for each item in a sequence.\n\nExample:\n\n    for number in range(1, 4):\n        print(number)\n\n"
            "Output: 1, 2, 3. The stop value 4 is not included in range(1, 4)."
        )

    if "function" in compact and ("python" in compact or "program" in compact or "what is" in compact or "explain" in compact):
        return (
            "A function is a reusable block of code that performs a task. In Python, define one with def.\n\n"
            "    def greet(name):\n        return f\"Hello, {name}!\"\n\n    print(greet(\"Bendigo\"))\n\n"
            "Here, name is a parameter, return sends the result back, and calling greet with Bendigo prints Hello, Bendigo!"
        )

    if "if statement" in compact or "conditional" in compact or ("if" in compact and "python" in compact and ("explain" in compact or "what is" in compact)):
        return (
            "An if statement lets a program choose what to do based on a condition.\n\n"
            "    score = 75\n    if score >= 50:\n        print(\"Pass\")\n    else:\n        print(\"Try again\")\n\n"
            "Python checks whether score is at least 50. Indentation shows which statements belong to each branch."
        )

    if "list" in compact and ("python" in compact or "what is" in compact or "explain" in compact):
        return (
            "A Python list stores multiple items in one ordered, changeable collection.\n\n"
            "    subjects = [\"Maths\", \"English\", \"Computing\"]\n"
            "    print(subjects[0])  # Maths\n    subjects.append(\"Science\")\n    print(subjects)\n\n"
            "List indexes start at 0, so subjects[0] is the first item. append() adds an item to the end."
        )

    if "html" in compact and ("what is" in compact or "explain" in compact):
        return (
            "HTML defines the structure and meaning of a web page. Tags describe elements such as headings, "
            "paragraphs, links, and buttons.\n\n"
            "    <!doctype html>\n    <html lang=\"en\">\n    <head><meta charset=\"UTF-8\"><title>My page</title></head>\n"
            "    <body>\n      <h1>Hello, Bendigo AI!</h1>\n      <p>This is my first web page.</p>\n    </body>\n    </html>\n\n"
            "CSS controls appearance, while JavaScript adds behaviour."
        )

    if "css" in compact and ("what is" in compact or "explain" in compact):
        return (
            "CSS controls how HTML elements look and are laid out. For example:\n\n"
            "    body {\n      font-family: Arial, sans-serif;\n      background: #f4f4f4;\n    }\n"
            "    h1 {\n      color: #2457c5;\n    }\n\n"
            "The body rule styles the page, and the h1 rule styles headings. CSS can live in a separate .css file."
        )

    if "javascript" in compact and ("what is" in compact or "explain" in compact):
        return (
            "JavaScript adds behaviour to web pages, such as responding to button clicks.\n\n"
            "    document.getElementById(\"helloButton\").addEventListener(\"click\", () => {\n"
            "        document.getElementById(\"message\").textContent = \"Hello from Bendigo AI!\";\n    });\n\n"
            "This event listener runs the function when the button is clicked; the button and message elements must exist in the HTML."
        )

    if "error" in compact or "bug" in compact or "not working" in compact or "traceback" in compact:
        return (
            "I can help troubleshoot that. Please share the exact error message and the smallest relevant part of your code, "
            "and tell me what you expected to happen. Remove passwords, API keys, and other private details first. "
            "I'll help you check the likely cause step by step."
        )

    if any(word in compact for word in ("python", "html", "css", "javascript", "coding", "code", "program")):
        return (
            "I can help with this programming topic, but the full AI model is not connected right now, so I can't reliably "
            "generate a complete custom solution from that request alone. Please tell me the exact goal, language, and any "
            "error you see. For example: Write a Python calculator using two numbers."
        )

    # For general non-coding requests, attempt web search even when the user
    # writes a prompt without a trailing question mark (for example, "Tell me about Japan").
    search_reply = web_search_fallback(text)
    if search_reply:
        return search_reply

    return (
        "I couldn't retrieve web results for that request, and a full language model is not connected yet. "
        "I can still explain common beginner programming topics and help debug code. Please try a more specific "
        "search phrase or connect a reachable language-model service for broader AI-generated answers."
    )


def code_template(language: str, prompt: str) -> str:
    lang = language.lower().strip()
    safe_prompt = prompt.replace("*/", "* /")[:300]
    html_prompt = escape(safe_prompt)
    if lang in {"html", "html5"}:
        return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Bendigo Project</title>
</head>
<body>
  <main>
    <h1>Bendigo AI</h1>
    <p>{html_prompt}</p>
  </main>
</body>
</html>"""
    if lang == "css":
        return f"""/* Bendigo AI starter styles */
/* Request: {safe_prompt} */
:root {{ font-family: Arial, sans-serif; }}
body {{ margin: 0; min-height: 100vh; background: #050505; color: #fff; }}
main {{ max-width: 900px; margin: 0 auto; padding: 32px; }}"""
    if lang in {"javascript", "js"}:
        return f"""// Bendigo AI starter JavaScript
// Request: {safe_prompt}
document.addEventListener("DOMContentLoaded", () => {{
  console.log("Bendigo project ready");
}});"""
    if lang in {"python", "py"}:
        return f'''"""Bendigo AI Python starter.
Request: {safe_prompt}
"""

def main():
    print("Bendigo project ready")


if __name__ == "__main__":
    main()
'''
    return f"// Bendigo AI starter for {language}\n// Request: {safe_prompt}\n"


@app.api_route("/", methods=["GET", "HEAD"])
async def root():
    return {
        "name": "Bendigo AI",
        "service": "backend",
        "status": "online",
        "version": APP_VERSION,
        "time": now_iso(),
    }


@app.get("/api/health")
async def health():
    return {
        "status": "healthy",
        "service": "bendigo-ai-backend",
        "version": APP_VERSION,
        "aiConfigured": ai_configured(),
        "aiModel": OLLAMA_MODEL if ollama_configured() else (AI_MODEL or "not configured"),
        "database": {
            "configured": database_configured(),
            "type": "postgresql" if database_configured() else "memory-fallback",
        },
        "github": {
            "connected": github_repository_accessible(),
            "writeEnabled": bool(GITHUB_TOKEN),
            "repository": GITHUB_REPO,
        },
        "features": {
            "chat": True,
            "webSearch": True,
            "codeGeneration": True,
            "githubRead": True,
            "githubWrite": bool(GITHUB_TOKEN),
        },
    }


@app.get("/api/db/status")
async def db_status():
    if not DATABASE_URL:
        return {"configured": False, "type": "memory-fallback", "persistent": False}
    try:
        with db_connect() as conn:
            with conn.cursor() as cur:
                # Check the table used by chat-history persistence, not just
                # whether PostgreSQL accepts a generic SELECT 1 query.
                cur.execute("SELECT 1 FROM chat_messages LIMIT 1")
                cur.fetchone()
        return {
            "configured": True,
            "type": "postgresql",
            "persistent": True,
            "status": "connected",
            "chatHistoryTable": "available",
        }
    except Exception:
        # Do not expose database hostnames, credentials, or raw driver errors
        # through this public endpoint. The full details remain in server logs.
        logger.exception("Database health check failed.")
        return {
            "configured": True,
            "type": "postgresql",
            "persistent": False,
            "status": "error",
            "error": "Database connection or chat-history table is unavailable.",
        }


@app.get("/api/ai/status")
async def ai_status():
    ollama_status = probe_ollama() if ollama_configured() else {
        "status": "not_configured", "reachable": False, "modelAvailable": False
    }
    if ollama_configured():
        connection_status = ollama_status["status"]
    elif ai_gateway_configured():
        connection_status = "configured_not_verified"
    else:
        connection_status = "not_configured"
    return {
        "configured": ai_configured(),
        "connectionStatus": connection_status,
        "ollama": ollama_status,
        "provider": "ollama" if ollama_configured() else (("openai-compatible-" + AI_API_FORMAT) if ai_gateway_configured() else None),
        "apiFormat": AI_API_FORMAT if ai_gateway_configured() else None,
        "model": OLLAMA_MODEL if ollama_configured() else (AI_MODEL or None),
        "baseUrlConfigured": bool(OLLAMA_BASE_URL or AI_BASE_URL),
        "credentialConfigured": bool(AI_API_KEY),
        "browserSecretExposure": False,
        "note": (
            "A reachable Ollama server with the selected model is required."
            if not ai_configured() or (ollama_configured() and ollama_status["status"] != "ready")
            else "Configuration is present; successful generation is confirmed only by a chat request."
        ),
    }


@app.get("/api/test")
async def api_test():
    return {
        "success": True,
        "timestamp": now_iso(),
        "services": {
            "fastapi": True,
            "chat": True,
            "streaming": True,
            "webSearch": True,
            "codeGeneration": True,
            "githubRead": True,
            "githubWrite": bool(GITHUB_TOKEN),
            "aiModel": ai_configured(),
        },
    }


@app.get("/api/status")
async def status():
    return {
        "service": "Bendigo AI Backend",
        "status": "connected",
        "version": APP_VERSION,
        "time": now_iso(),
        "aiModel": OLLAMA_MODEL if ollama_configured() else (AI_MODEL or "not configured"),
        "aiConfigured": ai_configured(),
        "githubWrite": bool(GITHUB_TOKEN),
    }


@app.post("/api/chat")
async def chat(request: ChatRequest):
    message = request.message.strip()
    session_id = (request.sessionId or uuid.uuid4().hex).strip()[:120]

    messages = db_get_history(session_id)
    model_reply = None
    model_error = False
    if ai_configured():
        try:
            model_reply = ai_model_reply(message, request.history or messages[:-1])
        except Exception:
            # Keep credentials and provider response details out of the public response,
            # but log the traceback so deployment issues can be diagnosed.
            logger.exception("AI model request failed.")
            model_error = True

    reply = model_reply or make_reply(message)
    db_add_messages(session_id, [
        {"role": "user", "content": message},
        {"role": "assistant", "content": reply},
    ])

    return {
        "success": True,
        "reply": reply,
        "sessionId": session_id,
        "timestamp": now_iso(),
        "model": (OLLAMA_MODEL if ollama_configured() else AI_MODEL) if model_reply else "bendigo-backend",
        "aiConfigured": ai_configured(),
        "modelUsed": bool(model_reply),
        "fallback": not bool(model_reply),
        "modelError": model_error,
        "notice": (
            "The AI model could not be reached; a basic fallback reply was used."
            if model_error else (
                "No AI model is configured; a basic fallback reply was used."
                if not ai_configured() else None
            )
        ),
    }


@app.post("/api/chat/stream")
async def chat_stream(request: ChatRequest):
    message = request.message.strip()
    session_id = (request.sessionId or uuid.uuid4().hex).strip()[:120]

    async def events():
        messages = db_get_history(session_id)
        yield sse_event("start", json.dumps({
            "sessionId": session_id,
            "model": (OLLAMA_MODEL if ollama_configured() else AI_MODEL) if ai_configured() else "bendigo-backend",
        }))

        reply = None
        model_error = False
        if ai_configured():
            try:
                reply = ai_model_reply(message, request.history or messages[:-1])
            except Exception:
                logger.exception("Streaming AI model request failed.")
                model_error = True

        model_used = bool(reply)
        reply = reply or make_reply(message)
        db_add_messages(session_id, [
            {"role": "user", "content": message},
            {"role": "assistant", "content": reply},
        ])

        # Stream in small chunks so the UI can render an assistant-style response.
        for match in re.findall(r".{1,80}(?:\s+|$)", reply):
            if match:
                yield sse_event("token", match)
        yield sse_event("done", json.dumps({
            "success": True,
            "sessionId": session_id,
            "model": (OLLAMA_MODEL if ollama_configured() else AI_MODEL) if model_used else "bendigo-backend",
            "aiConfigured": ai_configured(),
            "modelUsed": model_used,
            "fallback": not model_used,
            "modelError": model_error,
            "notice": (
                "The AI model could not be reached; a basic fallback reply was used."
                if model_error else (
                    "No AI model is configured; a basic fallback reply was used."
                    if not ai_configured() else None
                )
            ),
        }))

    return StreamingResponse(events(), media_type="text/event-stream", headers={
        "Cache-Control": "no-cache",
        "X-Accel-Buffering": "no",
    })


@app.get("/api/chat/history")
async def get_chat_history(sessionId: str = Query(default="default", max_length=120)):
    return {"success": True, "sessionId": sessionId, "messages": db_get_history(sessionId)}


@app.delete("/api/chat/history")
async def delete_chat_history(sessionId: str = Query(default="default", max_length=120)):
    db_delete_history(sessionId)
    return {"success": True, "sessionId": sessionId}


# This is a deliberately restricted interpreter, not unrestricted Python exec.
# It supports beginner snippets while preventing file, network, process, and import access.
_SAFE_BINOPS = {
    ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
    ast.Div: operator.truediv, ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod, ast.Pow: operator.pow,
}
_SAFE_UNARYOPS = {ast.UAdd: operator.pos, ast.USub: operator.neg, ast.Not: operator.not_}
_SAFE_COMPARE = {
    ast.Eq: operator.eq, ast.NotEq: operator.ne, ast.Lt: operator.lt,
    ast.LtE: operator.le, ast.Gt: operator.gt, ast.GtE: operator.ge,
}


class SafePythonRunner:
    def __init__(self):
        self.variables = {}
        self.output = []
        self.steps = 0

    def tick(self):
        self.steps += 1
        if self.steps > 1000:
            raise ValueError("Execution limit reached (1,000 steps). Simplify the program.")

    def expr(self, node):
        self.tick()
        if isinstance(node, ast.Constant):
            if isinstance(node.value, (str, int, float, bool, type(None))):
                return node.value
            raise ValueError("This value type is not supported.")
        if isinstance(node, ast.Name):
            if node.id in self.variables:
                return self.variables[node.id]
            raise ValueError("Name '" + node.id + "' is not defined.")
        if isinstance(node, ast.List):
            return [self.expr(item) for item in node.elts]
        if isinstance(node, ast.Tuple):
            return tuple(self.expr(item) for item in node.elts)
        if isinstance(node, ast.BinOp) and type(node.op) in _SAFE_BINOPS:
            left, right = self.expr(node.left), self.expr(node.right)
            if isinstance(node.op, ast.Pow) and (abs(float(right)) > 8 or (isinstance(left, (int, float)) and abs(float(left)) > 1e6)):
                raise ValueError("Exponent is too large for this learning runner.")
            if isinstance(node.op, ast.Mult):
                if isinstance(left, (str, list, tuple)) and isinstance(right, int) and len(left) * max(0, right) > 10000:
                    raise ValueError("Text and list results are limited to 10,000 items.")
                if isinstance(right, (str, list, tuple)) and isinstance(left, int) and len(right) * max(0, left) > 10000:
                    raise ValueError("Text and list results are limited to 10,000 items.")
            if isinstance(node.op, ast.Add) and isinstance(left, (str, list, tuple)) and isinstance(right, type(left)) and len(left) + len(right) > 10000:
                raise ValueError("Text and list results are limited to 10,000 items.")
            value = _SAFE_BINOPS[type(node.op)](left, right)
            if isinstance(value, (int, float)) and abs(value) > 1e100:
                raise ValueError("Result is too large.")
            return value
        if isinstance(node, ast.UnaryOp) and type(node.op) in _SAFE_UNARYOPS:
            return _SAFE_UNARYOPS[type(node.op)](self.expr(node.operand))
        if isinstance(node, ast.BoolOp):
            # Match Python's short-circuit behaviour: do not evaluate later
            # expressions when the result is already determined.
            if isinstance(node.op, ast.And):
                for item in node.values:
                    value = self.expr(item)
                    if not value:
                        return value
                return value
            if isinstance(node.op, ast.Or):
                for item in node.values:
                    value = self.expr(item)
                    if value:
                        return value
                return value
            raise ValueError("This boolean operator is not supported.")
        if isinstance(node, ast.Compare):
            left = self.expr(node.left)
            for op_node, comparator in zip(node.ops, node.comparators):
                right = self.expr(comparator)
                fn = _SAFE_COMPARE.get(type(op_node))
                if not fn or not fn(left, right):
                    return False
                left = right
            return True
        if isinstance(node, ast.IfExp):
            return self.expr(node.body if self.expr(node.test) else node.orelse)
        if isinstance(node, ast.Subscript):
            value, index = self.expr(node.value), self.expr(node.slice)
            if not isinstance(value, (list, tuple, str)) or not isinstance(index, (int, slice)):
                raise ValueError("Only list, tuple, and string indexing is supported.")
            return value[index]
        if isinstance(node, ast.Slice):
            return slice(
                self.expr(node.lower) if node.lower else None,
                self.expr(node.upper) if node.upper else None,
                self.expr(node.step) if node.step else None,
            )
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            name = node.func.id
            args = [self.expr(arg) for arg in node.args]
            if node.keywords:
                raise ValueError("Keyword arguments are not supported in this runner.")
            if name == "range":
                if not 1 <= len(args) <= 3 or not all(isinstance(x, int) for x in args):
                    raise ValueError("range() needs one to three whole-number arguments.")
                result = range(*args)
                if len(result) > 200:
                    raise ValueError("range() is limited to 200 items.")
                return result
            if name == "len" and len(args) == 1 and isinstance(args[0], (str, list, tuple)):
                return len(args[0])
            if name == "str" and len(args) == 1:
                return str(args[0])
            if name == "int" and len(args) == 1:
                return int(args[0])
            if name == "float" and len(args) == 1:
                return float(args[0])
            if name == "print":
                text = " ".join(str(arg) for arg in args)
                self.output.append(text)
                if sum(len(line) for line in self.output) > 12000:
                    raise ValueError("Output limit reached (12,000 characters).")
                return None
            raise ValueError("Only print(), range(), len(), str(), int(), and float() are available.")
        raise ValueError("Unsupported Python expression: " + type(node).__name__ + ".")

    def statement(self, node):
        self.tick()
        if isinstance(node, ast.Assign):
            if len(node.targets) != 1 or not isinstance(node.targets[0], ast.Name):
                raise ValueError("Assign values to one variable at a time.")
            self.variables[node.targets[0].id] = self.expr(node.value)
        elif isinstance(node, ast.AugAssign) and isinstance(node.target, ast.Name) and type(node.op) in _SAFE_BINOPS:
            current = self.variables.get(node.target.id)
            if current is None and node.target.id not in self.variables:
                raise ValueError("Name '" + node.target.id + "' is not defined.")
            right = self.expr(node.value)
            if isinstance(node.op, ast.Pow) and (abs(float(right)) > 8 or (isinstance(current, (int, float)) and abs(float(current)) > 1e6)):
                raise ValueError("Exponent is too large for this learning runner.")
            if isinstance(node.op, ast.Mult):
                if isinstance(current, (str, list, tuple)) and isinstance(right, int) and len(current) * max(0, right) > 10000:
                    raise ValueError("Text and list results are limited to 10,000 items.")
                if isinstance(right, (str, list, tuple)) and isinstance(current, int) and len(right) * max(0, current) > 10000:
                    raise ValueError("Text and list results are limited to 10,000 items.")
            if isinstance(node.op, ast.Add) and isinstance(current, (str, list, tuple)) and isinstance(right, type(current)) and len(current) + len(right) > 10000:
                raise ValueError("Text and list results are limited to 10,000 items.")
            result = _SAFE_BINOPS[type(node.op)](current, right)
            if isinstance(result, (int, float)) and abs(result) > 1e100:
                raise ValueError("Result is too large.")
            self.variables[node.target.id] = result
        elif isinstance(node, ast.Expr):
            # Only print calls are allowed as standalone statements.
            if not (isinstance(node.value, ast.Call) and isinstance(node.value.func, ast.Name) and node.value.func.id == "print"):
                raise ValueError("Only print(...) may be used as a standalone statement.")
            self.expr(node.value)
        elif isinstance(node, ast.If):
            branch = node.body if self.expr(node.test) else node.orelse
            for item in branch:
                self.statement(item)
        elif isinstance(node, ast.For) and isinstance(node.target, ast.Name):
            iterable = self.expr(node.iter)
            if not isinstance(iterable, (range, list, tuple, str)):
                raise ValueError("for loops can iterate over range(), lists, tuples, or strings.")
            if len(iterable) > 200:
                raise ValueError("Loops are limited to 200 iterations.")
            for item in iterable:
                self.variables[node.target.id] = item
                for child in node.body:
                    self.statement(child)
            if node.orelse:
                for child in node.orelse:
                    self.statement(child)
        elif isinstance(node, ast.Pass):
            return
        else:
            raise ValueError("Unsupported Python statement: " + type(node).__name__ + ".")

    def run(self, source):
        if not source.strip():
            raise ValueError("Enter some Python code first.")
        tree = ast.parse(source, mode="exec")
        for statement in tree.body:
            self.statement(statement)
        return "\n".join(self.output) if self.output else "Program finished with no printed output."


@app.post("/api/python/run")
async def run_python(request: PythonRunRequest):
    try:
        runner = SafePythonRunner()
        output = runner.run(request.code)
        return {"success": True, "output": output, "steps": runner.steps, "runner": "restricted-learning-interpreter"}
    except (SyntaxError, ValueError, TypeError, ArithmeticError, IndexError, KeyError) as exc:
        if isinstance(exc, SyntaxError):
            message = "Syntax error on line " + str(exc.lineno or "?") + ": " + (exc.msg or "invalid syntax")
        else:
            message = str(exc) or "The code could not be run."
        return {"success": False, "output": message, "runner": "restricted-learning-interpreter"}


@app.post("/api/code")
async def code(request: CodeRequest):
    language = request.language.strip()
    prompt = request.prompt.strip()
    generated_code = None
    model_name = "bendigo-template-engine"

    if ai_configured():
        code_request = (
            f"Generate working {language} code for this request:\n{prompt}\n\n"
            "Return only the code, without Markdown fences or a long explanation. "
            "Use safe, non-destructive defaults and include brief comments where useful."
        )
        try:
            generated_code = ai_model_reply(code_request, [])
            if generated_code:
                generated_code = generated_code.strip()
                generated_code = re.sub(r"^\s*```[A-Za-z0-9_+-]*\s*\n", "", generated_code)
                generated_code = re.sub(r"\n```\s*$", "", generated_code).strip()
                model_name = OLLAMA_MODEL if ollama_configured() else AI_MODEL
        except Exception:
            generated_code = None

    used_model = bool(generated_code)
    return {
        "success": True,
        "language": language,
        "prompt": prompt,
        "code": generated_code or code_template(language, prompt),
        "status": "model_generated" if used_model else "template_fallback",
        "model": model_name,
        "modelUsed": used_model,
        "fallback": not used_model,
        "notice": (
            None if used_model else (
                "The configured AI model could not be reached; a starter template was returned."
                if ai_configured() else
                "No AI model is configured; a starter template was returned."
            )
        ),
    }


@app.get("/api/github/status")
async def github_status():
    connected = github_repository_accessible()
    return {
        "connected": connected,
        "repository": GITHUB_REPO,
        "branch": "main",
        "readAccess": connected,
        "writeEnabled": bool(GITHUB_TOKEN),
        "writeAccessConfigured": bool(GITHUB_TOKEN),
    }


@app.post("/api/github/branch")
async def github_branch(request: GithubBranchRequest):
    branch = request.branch.strip()
    if not re.fullmatch(r"[A-Za-z0-9._/-]{1,80}", branch) or branch in {"main", "master"}:
        return {"success": False, "error": "Choose a valid non-default branch name."}
    try:
        main_ref = github_request("GET", f"/repos/{GITHUB_REPO}/git/ref/heads/main")
        github_request(
            "POST",
            f"/repos/{GITHUB_REPO}/git/refs",
            {"ref": "refs/heads/" + branch, "sha": main_ref["object"]["sha"]},
        )
        return {"success": True, "branch": branch}
    except Exception as exc:
        return github_write_error(exc)


@app.post("/api/github/commit")
async def github_commit(request: GithubCommitRequest):
    branch = request.branch.strip()
    message = request.message.strip()
    files = {path.strip(): content for path, content in request.files.items() if path.strip()}

    if not branch or not message or not files:
        return {"success": False, "error": "Branch, commit message, and at least one file are required."}

    if any(not re.fullmatch(r"[A-Za-z0-9._/@+ -]{1,240}", path) for path in files):
        return {"success": False, "error": "One or more file paths are invalid."}

    try:
        ref = github_request("GET", f"/repos/{GITHUB_REPO}/git/ref/heads/{quote(branch, safe='')}")
        parent_sha = ref["object"]["sha"]
        parent = github_request("GET", f"/repos/{GITHUB_REPO}/git/commits/{parent_sha}")

        tree_items = []
        for path, content in files.items():
            if len(content.encode("utf-8")) > 1_000_000:
                return {"success": False, "error": f"{path} is too large for this operation."}
            blob = github_request(
                "POST",
                f"/repos/{GITHUB_REPO}/git/blobs",
                {"content": content, "encoding": "utf-8"},
            )
            tree_items.append({"path": path, "mode": "100644", "type": "blob", "sha": blob["sha"]})

        tree = github_request(
            "POST",
            f"/repos/{GITHUB_REPO}/git/trees",
            {"base_tree": parent["tree"]["sha"], "tree": tree_items},
        )
        commit = github_request(
            "POST",
            f"/repos/{GITHUB_REPO}/git/commits",
            {"message": message, "tree": tree["sha"], "parents": [parent_sha]},
        )
        github_request(
            "PATCH",
            f"/repos/{GITHUB_REPO}/git/refs/heads/{quote(branch, safe='')}",
            {"sha": commit["sha"], "force": False},
        )
        return {"success": True, "branch": branch, "commit": commit["sha"], "files": list(files.keys())}
    except Exception as exc:
        return github_write_error(exc)


@app.post("/api/github/pr")
async def github_pr(request: GithubPullRequestRequest):
    branch = request.branch.strip()
    title = request.title.strip()
    if not branch or not title:
        return {"success": False, "error": "Branch and pull request title are required."}
    try:
        pr = github_request(
            "POST",
            f"/repos/{GITHUB_REPO}/pulls",
            {"title": title, "head": branch, "base": "main", "body": request.body.strip()},
        )
        return {"success": True, "number": pr.get("number"), "url": pr.get("html_url"), "title": pr.get("title")}
    except Exception as exc:
        return github_write_error(exc)


@app.get("/api/github/files")
async def github_files():
    url = f"https://api.github.com/repos/{GITHUB_REPO}/contents"
    request = Request(url, headers={"User-Agent": "Bendigo-AI", "Accept": "application/vnd.github+json"})
    try:
        with urlopen(request, timeout=10) as response:
            data = json.loads(response.read().decode("utf-8"))
        files = [
            {"name": item.get("name"), "type": item.get("type"), "url": item.get("html_url")}
            for item in data
        ]
        return {"success": True, "repository": GITHUB_REPO, "files": files}
    except Exception as exc:
        return {"success": False, "error": "GitHub repository could not be read.", "details": str(exc)[:500]}


@app.get("/api/search")
async def search(
    q: str = Query(min_length=1, max_length=500),
    limit: int = Query(default=10, ge=1, le=15),
    region: str = Query(default="gh-en", pattern=r"^[a-zA-Z-]{2,12}$"),
    safe_search: str = Query(default="strict", pattern=r"^(strict|moderate|off)$"),
):
    """Search the public web through DuckDuckGo HTML results (no API key required)."""
    query = re.sub(r"\s+", " ", q).strip()
    if not query:
        raise HTTPException(status_code=422, detail="Search query cannot be blank.")

    # DuckDuckGo's HTML endpoint accepts region and Safe Search settings.
    safe_codes = {"strict": "1", "moderate": "-1", "off": "-2"}
    # Direct unit tests call this endpoint function without FastAPI resolving Query defaults.
    safe_value = safe_search if isinstance(safe_search, str) else "strict"
    region_value = region if isinstance(region, str) else "gh-en"
    limit_value = limit if isinstance(limit, int) and not isinstance(limit, bool) else 10
    params = urlencode({"q": query, "kl": region_value, "kp": safe_codes.get(safe_value, "1")})
    url = "https://html.duckduckgo.com/html/?" + params
    request = Request(url, headers={
        "User-Agent": "Mozilla/5.0 (compatible; BendigoAI/1.0; +https://github.com/benedictofori-lgtm/Bendigo-website)",
        "Accept": "text/html,application/xhtml+xml",
        "Accept-Language": "en-US,en;q=0.8",
    })

    try:
        with urlopen(request, timeout=10) as response:
            status = getattr(response, "status", 200)
            if status < 200 or status >= 300:
                raise RuntimeError("Search provider returned an unsuccessful response.")
            html = response.read(1_500_001).decode("utf-8", errors="ignore")

        if not html.strip():
            raise RuntimeError("Search provider returned an empty response.")

        results = []
        # Parse anchors independent of the order of HTML attributes.
        for match in re.finditer(r"<a\b([^>]*)>(.*?)</a\s*>", html, re.IGNORECASE | re.DOTALL):
            attrs, inner = match.group(1), match.group(2)
            class_match = re.search(r"""\bclass\s*=\s*["']([^"']*)["']""", attrs, re.IGNORECASE)
            if not class_match or "result__a" not in class_match.group(1).split():
                continue
            href_match = re.search(r"""\bhref\s*=\s*["']([^"']+)["']""", attrs, re.IGNORECASE)
            if not href_match:
                continue
            result_url = unescape(href_match.group(1)).strip()
            title = clean_html(inner)
            if result_url.startswith("//"):
                result_url = "https:" + result_url
            parsed_url = urlparse(result_url)
            if parsed_url.netloc.lower().endswith("duckduckgo.com") and parsed_url.path.startswith("/l/"):
                destination = parse_qs(parsed_url.query).get("uddg", [""])[0]
                result_url = destination if destination else ""
                parsed_url = urlparse(result_url)
            if parsed_url.scheme not in {"http", "https"} or not parsed_url.netloc or not title:
                continue
            if parsed_url.username or parsed_url.password:
                continue

            following_html = html[match.end():match.end() + 2500]
            snippet_match = re.search(
                r"""class\s*=\s*["'][^"']*\bresult__snippet\b[^"']*["'][^>]*>(.*?)</(?:a|div|td)\s*>""",
                following_html,
                re.IGNORECASE | re.DOTALL,
            )
            snippet = clean_html(snippet_match.group(1))[:700] if snippet_match else ""
            host = parsed_url.netloc.lower()
            if host.startswith("www."):
                host = host[4:]
            item = {"title": title[:300], "url": result_url, "snippet": snippet, "domain": host}
            if not any(existing["url"] == result_url for existing in results):
                results.append(item)
            if len(results) >= limit_value:
                break

        return {
            "success": True,
            "query": query,
            "results": results,
            "resultCount": len(results),
            "limit": limit_value,
            "region": region_value,
            "safeSearch": safe_value,
            "provider": "DuckDuckGo",
            "notice": None if results else "No usable search results were found. Try different keywords or change the Safe Search setting.",
            "timestamp": now_iso(),
        }
    except HTTPException:
        raise
    except Exception:
        return {
            "success": False,
            "query": query,
            "results": [],
            "resultCount": 0,
            "error": "Web search is temporarily unavailable. Please try again in a moment.",
            "provider": "DuckDuckGo",
            "timestamp": now_iso(),
        }
