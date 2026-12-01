"""Minimal Telegram Bot API client over httpx: send messages with inline buttons, long-poll updates."""
from __future__ import annotations

import logging
import threading
from collections import deque
from datetime import datetime, timezone

import httpx

log = logging.getLogger(__name__)
API = "https://api.telegram.org/bot{token}/{method}"


def _keyboard(buttons: list[tuple[str, str]] | None) -> dict | None:
    if not buttons:
        return None
    rows = [buttons[i:i + 3] for i in range(0, len(buttons), 3)]
    return {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in row] for row in rows]}


class TelegramNotifier:
    def __init__(self, token: str, chat_ids: list[int], client: httpx.Client | None = None):
        self.token, self.chat_ids = token, chat_ids
        self.client = client or httpx.Client(timeout=40)

    def _call(self, method: str, payload: dict) -> dict:
        r = self.client.post(API.format(token=self.token, method=method), json=payload)
        return r.json() if r.content else {}

    def send_to(self, chat_id: int, text: str, buttons: list[tuple[str, str]] | None = None) -> bool:
        """True only when Telegram confirmed the message ({"ok": true}). Never raises."""
        payload = {"chat_id": chat_id, "text": text[:4096]}
        kb = _keyboard(buttons)
        if kb:
            payload["reply_markup"] = kb
        try:
            resp = self._call("sendMessage", payload)
        except (httpx.HTTPError, ValueError) as e:
            log.warning("telegram send failed: %s", type(e).__name__)
            return False
        if not (isinstance(resp, dict) and resp.get("ok") is True):
            log.warning("telegram send not confirmed: %s", resp.get("description") if isinstance(resp, dict) else "")
            return False
        return True

    def send(self, text: str, buttons: list[tuple[str, str]] | None = None) -> bool:
        """Send to every chat. Returns False when no chat got it (callers that must not lose a message, such as
        the stop-loss notices, keep it and retry). Never raises."""
        delivered = False
        for cid in self.chat_ids:
            delivered = self.send_to(cid, text, buttons) or delivered
        return delivered

    def send_document(self, path, caption: str = "") -> None:
        """Upload a file (backup fallback when Google Drive is not set up). Raises if every chat failed."""
        errors = []
        for cid in self.chat_ids:
            with open(path, "rb") as f:
                r = self.client.post(API.format(token=self.token, method="sendDocument"),
                                     data={"chat_id": str(cid), "caption": caption[:1024]},
                                     files={"document": (path.name, f, "application/gzip")}, timeout=300)
            if r.status_code != 200 or not (r.json() if r.content else {}).get("ok"):
                errors.append(f"{cid}: {r.status_code}")
        if errors and len(errors) == len(self.chat_ids):
            raise RuntimeError("텔레그램 파일 전송 실패 (" + ", ".join(errors) + ")")


def register_commands(token: str, client: httpx.Client | None = None) -> bool:
    """Publish the command menu for private chats only, so a shared bot's channel use is unaffected."""
    from stockbot.telegram.commands import BOT_COMMANDS

    http = client or httpx.Client(timeout=20)
    payload = {"commands": [{"command": c, "description": d} for c, d in BOT_COMMANDS],
               "scope": {"type": "all_private_chats"}}
    try:
        r = http.post(API.format(token=token, method="setMyCommands"), json=payload)
        return bool(r.json().get("ok"))
    except (httpx.HTTPError, ValueError):
        log.warning("telegram setMyCommands failed")
        return False


class KVOffsetStore:
    def __init__(self, session_factory):
        self._sf = session_factory

    def load(self) -> int:
        from stockbot.settings_store import get_kv

        with self._sf() as s:
            return int(get_kv(s, "telegram_offset", 0) or 0)

    def save(self, offset: int) -> None:
        from stockbot.settings_store import set_kv

        with self._sf() as s:
            set_kv(s, "telegram_offset", offset)
            s.commit()


SEEN_MAX = 1000  # update ids remembered in memory (on top of the persisted offset)


class TelegramPoller:
    """Long-polls getUpdates and routes messages / button presses to a CommandService.

    Each update is handled at most once: an update_id among the last SEEN_MAX handled ids is dropped (Telegram
    may deliver the same update again after a network error). Ids below the persisted offset that were never
    handled are a new sequence (Telegram restarts ids randomly after a week of silence) and are handled."""

    def __init__(self, token: str, service, client: httpx.Client | None = None, poll_timeout: int = 25,
                 offset_store=None):
        self.notifier = TelegramNotifier(token, [], client)
        self.service = service
        self.offset_store = offset_store  # object with load() -> int and save(int); survives restarts
        self.offset = offset_store.load() if offset_store else 0
        self.poll_timeout = poll_timeout
        self._stop = threading.Event()
        self._seen: deque[int] = deque()
        self._seen_set: set[int] = set()

    def _remember(self, update_id: int) -> None:
        self._seen.append(update_id)
        self._seen_set.add(update_id)
        while len(self._seen) > SEEN_MAX:
            self._seen_set.discard(self._seen.popleft())

    def poll_once(self) -> int:
        resp = self.notifier._call("getUpdates", {"offset": self.offset, "timeout": self.poll_timeout,
                                                  "allowed_updates": ["message", "callback_query"]})
        updates = resp.get("result", []) if isinstance(resp, dict) else []
        now = datetime.now(timezone.utc)
        for u in updates:
            uid = u.get("update_id") if isinstance(u, dict) else None
            if not isinstance(uid, int) or isinstance(uid, bool):
                log.warning("telegram update without a valid update_id dropped")
                continue
            if uid in self._seen_set:  # the only duplicate test: ids are not monotonic forever (see below)
                self.offset = max(self.offset, uid + 1)
                if self.offset_store:
                    self.offset_store.save(self.offset)
                log.info("telegram update %s already handled; dropped", uid)
                continue
            if uid < self.offset:
                # Telegram picks a random next update_id after a week or more without updates. A lower id we
                # never handled is a new sequence: handle it and continue from it (never drop a /stop).
                log.warning("telegram update_id went back (%s < offset %s): new sequence, offset reset", uid,
                            self.offset)
            self.offset = uid + 1
            if self.offset_store:
                self.offset_store.save(self.offset)
            self._remember(uid)
            try:
                if "message" in u:
                    m = u["message"]
                    chat = m["chat"]["id"]
                    reply = self.service.handle_text(chat, m.get("text", ""), now)
                elif "callback_query" in u:
                    cq = u["callback_query"]
                    chat = cq["message"]["chat"]["id"] if cq.get("message") else cq["from"]["id"]
                    self.notifier._call("answerCallbackQuery", {"callback_query_id": cq["id"]})
                    reply = self.service.handle_callback(chat, cq.get("data", ""), now)
                else:
                    continue
            except Exception as e:  # never let one update kill the loop
                log.exception("telegram handler failed")
                reply = None
                chat = None
            if reply is not None and chat is not None:
                self.notifier.send_to(chat, reply.text, reply.buttons)
        return len(updates)

    def run_forever(self) -> None:
        while not self._stop.is_set():
            try:
                self.poll_once()
            except Exception:
                log.exception("telegram poll failed")
                self._stop.wait(10)

    def start(self) -> threading.Thread:
        t = threading.Thread(target=self.run_forever, name="telegram-poller", daemon=True)
        t.start()
        return t

    def stop(self) -> None:
        self._stop.set()
