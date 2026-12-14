"""Minimal Telegram Bot API client (sendMessage + getUpdates)."""
import html
import json
import logging
import os
import urllib.parse
import urllib.request

log = logging.getLogger("radar")
LIMIT = 4000  # Telegram caps messages at 4096 characters


def _token() -> str:
    tok = os.environ.get("TELEGRAM_BOT_TOKEN")
    if not tok:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is not set")
    return tok


def chat_id() -> str:
    cid = os.environ.get("TELEGRAM_CHAT_ID")
    if not cid:
        raise RuntimeError("TELEGRAM_CHAT_ID is not set (run: python -m radar whoami)")
    return cid


def _call(method: str, params: dict, timeout: int = 60) -> dict:
    data = urllib.parse.urlencode(params).encode()
    req = urllib.request.Request(f"https://api.telegram.org/bot{_token()}/{method}", data=data)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = json.loads(resp.read())
    if not body.get("ok"):
        raise RuntimeError(f"Telegram {method} failed: {body.get('description')}")
    return body


def esc(text) -> str:
    return html.escape(str(text or ""), quote=False)


# The menu that sits under the message box in Telegram.
MENU = {"keyboard": [["🎯 Today", "⏰ Deadlines", "📋 My applications"],
                     ["🔎 Search", "📄 Docs", "📊 Progress"]],
        "resize_keyboard": True, "is_persistent": True,
        "input_field_placeholder": "Ask me anything… e.g. what's due this week?"}


def send(text: str, buttons: list[list[dict]] | None = None, menu: bool = False):
    """Send HTML-formatted text, split on paragraph boundaries if too long.
    buttons: rows of {"text", "callback_data"} or {"text", "url"}; attached to the last chunk.
    menu: show the persistent menu keyboard (only when there are no inline buttons)."""
    chunks, cur = [], ""
    for para in text.split("\n\n"):
        if len(cur) + len(para) + 2 > LIMIT and cur:
            chunks.append(cur)
            cur = ""
        cur = f"{cur}\n\n{para}" if cur else para
    if cur:
        chunks.append(cur)
    for i, chunk in enumerate(chunks):
        params = {"chat_id": chat_id(), "text": chunk[:LIMIT], "parse_mode": "HTML",
                  "disable_web_page_preview": "true"}
        if i == len(chunks) - 1:
            if buttons:
                params["reply_markup"] = json.dumps({"inline_keyboard": buttons})
            elif menu:
                params["reply_markup"] = json.dumps(MENU)
        _call("sendMessage", params)


def answer_callback(callback_id: str, text: str = ""):
    """Stop the button's loading spinner. Fails harmlessly if the tap is too old to answer."""
    try:
        _call("answerCallbackQuery", {"callback_query_id": callback_id, "text": text[:190]})
    except Exception as e:
        log.info("callback answer skipped: %s", e)


def typing():
    """Show "typing…" while something slow (like a web search) runs."""
    try:
        _call("sendChatAction", {"chat_id": chat_id(), "action": "typing"})
    except Exception:
        pass


def updates(offset: int, wait: int = 0) -> list[dict]:
    """wait > 0 long-polls: Telegram holds the request until a message arrives (instant replies)."""
    return _call("getUpdates", {"offset": offset, "timeout": wait,
                                "allowed_updates": json.dumps(["message", "callback_query"])},
                 timeout=wait + 30).get("result", [])
