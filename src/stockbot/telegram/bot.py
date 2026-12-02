"""Minimal Telegram Bot API client over httpx: send messages with inline buttons, long-poll updates."""
from __future__ import annotations

import logging
import hashlib
import json
import threading
from collections import deque
from datetime import datetime, timezone, timedelta

import httpx
from stockbot.secrets_filter import redact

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
        payload = {"chat_id": chat_id, "text": redact(text)[:4096]}
        kb = _keyboard(buttons)
        if kb:
            payload["reply_markup"] = kb
        try:
            resp = self._call("sendMessage", payload)
        except (httpx.HTTPError, ValueError) as e:
            log.warning("telegram send failed: %s", type(e).__name__)
            return False
        if not (isinstance(resp, dict) and resp.get("ok") is True):
            log.warning("telegram send not confirmed")
            return False
        return True

    def send(self, text: str, buttons: list[tuple[str, str]] | None = None) -> bool:
        """Send to every chat. Returns False when no chat got it (callers that must not lose a message, such as
        the stop-loss notices, keep it and retry). Never raises."""
        delivered = False
        for cid in self.chat_ids:
            delivered = self.send_to(cid, text, buttons) or delivered
        return delivered

    def send_photo_to(self, chat_id: int, png: bytes, caption: str = "") -> bool:
        """A chart image (C48). True only when Telegram confirmed it. Never raises."""
        try:
            r = self.client.post(API.format(token=self.token, method="sendPhoto"),
                                 data={"chat_id": str(chat_id), "caption": redact(caption)[:1024]},
                                 files={"photo": ("chart.png", png, "image/png")}, timeout=60)
            return bool((r.json() if r.content else {}).get("ok"))
        except (httpx.HTTPError, ValueError) as e:
            log.warning("telegram photo failed: %s", type(e).__name__)
            return False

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

    def last_received(self):
        from stockbot.settings_store import get_kv
        with self._sf() as s:
            value = get_kv(s, "telegram_last_received")
        return datetime.fromisoformat(value) if value else None

    def claim(self, identity: str, now: datetime) -> str:
        """Persist BEFORE side effects. No message text or PIN is stored. Duplicate claims never execute twice."""
        from sqlalchemy.exc import IntegrityError
        from stockbot.models import RuntimeSetting
        key = "tg_receipt:" + identity
        with self._sf() as s:
            row = s.get(RuntimeSetting, key)
            if row is not None:
                return row.value["state"]
            s.add(RuntimeSetting(key=key, value={"state": "started", "at": now.isoformat()}))
            try:
                s.commit()
                return "new"
            except IntegrityError:
                s.rollback()
                return s.get(RuntimeSetting, key).value["state"]

    def finish(self, identity: str, offset: int, now: datetime) -> None:
        from stockbot.models import RuntimeSetting
        from stockbot.settings_store import set_kv
        with self._sf() as s:
            row = s.get(RuntimeSetting, "tg_receipt:" + identity)
            row.value = {"state": "done", "at": now.isoformat()}
            set_kv(s, "telegram_offset", offset)
            set_kv(s, "telegram_last_received", now.isoformat())
            s.commit()


SEEN_MAX = 1000  # update ids remembered in memory (on top of the persisted offset)


class TelegramPoller:
    """Long-polls getUpdates and routes messages / button presses to a CommandService.

    Each update is handled at most once: an update_id among the last SEEN_MAX handled ids is dropped (Telegram
    may deliver the same update again after a network error). Ids below the persisted offset that were never
    handled are a new sequence (Telegram restarts ids randomly after a week of silence) and are handled."""

    def __init__(self, token: str, service, client: httpx.Client | None = None, poll_timeout: int = 25,
                 offset_store=None, now_fn=None):
        self.notifier = TelegramNotifier(token, [], client)
        self.service = service
        self.offset_store = offset_store  # object with load() -> int and save(int); survives restarts
        self.offset = offset_store.load() if offset_store else 0
        self.poll_timeout = poll_timeout
        self._stop = threading.Event()
        self._seen: deque[str] = deque()
        self._seen_set: set[str] = set()
        self._now = now_fn or (lambda: datetime.now(timezone.utc))
        self._last_received = (offset_store.last_received() if hasattr(offset_store, "last_received") else None)

    def _remember(self, update_id: str) -> None:
        self._seen.append(update_id)
        self._seen_set.add(update_id)
        while len(self._seen) > SEEN_MAX:
            self._seen_set.discard(self._seen.popleft())

    def poll_once(self) -> int:
        now = self._now()
        payload = {"timeout": self.poll_timeout, "allowed_updates": ["message", "callback_query"]}
        # After silence/startup do not send an old high offset which could confirm unseen lower IDs.
        # Durable receipts, not a numerical high-water mark, suppress replay after an offset-free fetch.
        if self._last_received is not None and now - self._last_received < timedelta(days=6):
            payload["offset"] = self.offset
        resp = self.notifier._call("getUpdates", payload)
        updates = resp.get("result", []) if isinstance(resp, dict) else []
        for u in updates:
            uid = u.get("update_id") if isinstance(u, dict) else None
            if not isinstance(uid, int) or isinstance(uid, bool):
                log.warning("telegram update without a valid update_id dropped")
                continue
            identity = hashlib.sha256(json.dumps(u, sort_keys=True, ensure_ascii=True).encode()).hexdigest()
            message = u.get("message", {})
            callback = u.get("callback_query", {})
            chat = (message.get("chat", {}).get("id") if message else
                    callback.get("message", {}).get("chat", {}).get("id", callback.get("from", {}).get("id")))
            is_stop = message.get("text", "").strip().split(" ")[0].split("@")[0].lower() == "/stop"
            durable = hasattr(self.offset_store, "claim")
            reply = None
            try:
                state = self.offset_store.claim(identity, now) if durable else "new"
                if identity in self._seen_set or state == "done":
                    pass
                elif state == "started" and not is_stop:
                    # The previous process may have sent an order before losing its DB acknowledgement.
                    # Never blindly replay money actions. Re-authentication + /orders is the recovery path.
                    from stockbot.telegram.commands import Reply
                    reply = Reply("⚠️ 이전 명령의 완료 여부를 확인하지 못했습니다. 중복 실행하지 않습니다. "
                                  "/status·/orders로 확인하고 필요하면 명령과 PIN 확인을 다시 진행하세요.")
                elif "message" in u:
                    m = u["message"]
                    chat = m["chat"]["id"]
                    reply = self.service.handle_text(chat, m.get("text", ""), now)
                elif "callback_query" in u:
                    cq = u["callback_query"]
                    chat = cq["message"]["chat"]["id"] if cq.get("message") else cq["from"]["id"]
                    reply = self.service.handle_callback(chat, cq.get("data", ""), now)
                    try:
                        self.notifier._call("answerCallbackQuery", {"callback_query_id": cq["id"]})
                    except Exception:
                        log.warning("telegram callback acknowledgement failed")
                else:
                    pass
                self._remember(identity)
                if durable:
                    self.offset_store.finish(identity, uid + 1, now)
                elif self.offset_store:
                    self.offset_store.save(uid + 1)
                # Never advance the in-memory acknowledgement before durable completion.
                self.offset, self._last_received = uid + 1, now
            except Exception as e:
                if is_stop:
                    # A DB error may have occurred before the command handler was reached.
                    latch = getattr(self.service, "latch_stop", None)
                    if callable(latch):
                        try:
                            latch(chat)
                        except Exception:
                            log.error("emergency stop marker could not be persisted; memory latch remains")
                    self._seen_set.discard(identity)  # retry the idempotent stop until it is persisted
                log.error("telegram command not acknowledged: %s", type(e).__name__)
                if chat is not None:
                    self.notifier.send_to(chat, "⚠️ 명령 저장/처리가 완료되지 않았습니다. 수신 확인을 보류합니다. "
                                         "긴급 정지 요청은 현재 프로세스에서 차단하며 복구 후 다시 저장합니다."
                                         if is_stop else "⚠️ 명령 처리 확인 실패. 중복 실행을 방지하므로 /orders로 확인하세요.")
                break  # don't acknowledge this failed update by fetching with a later offset
            if reply is not None and chat is not None:
                if getattr(reply, "photo", None):
                    self.notifier.send_photo_to(chat, reply.photo)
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
