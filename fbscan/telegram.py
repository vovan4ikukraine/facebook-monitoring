from __future__ import annotations

import json
import logging
import threading
import urllib.error
import urllib.request
import uuid

log = logging.getLogger("fbscan")


class Telegram:
    def __init__(self, token: str, chat_id: str, on_label, status_provider, on_text=None, on_taken=None, db=None):
        self.token = token
        self.chat_id = str(chat_id)
        self._on_label = on_label
        self._status_provider = status_provider
        self._on_text = on_text
        self._on_taken = on_taken
        self._db = db
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        try:
            self._offset = max(0, int(db.get_state("telegram_update_offset", "0") or "0")) if db else 0
        except (TypeError, ValueError):
            self._offset = 0

    def start(self) -> None:
        try:
            self._call("deleteWebhook", {})
        except Exception:
            log.exception("telegram deleteWebhook")
        self._thread = threading.Thread(target=self._loop, name="telegram", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            # getUpdates has a bounded HTTP timeout; join before the caller closes SQLite.
            thread.join(timeout=45)
            if thread.is_alive():
                log.error("telegram poll thread did not stop within 45 seconds")
        self._thread = None

    def send_text(self, text: str) -> bool:
        try:
            self._call("sendMessage", {"chat_id": self.chat_id, "text": text})
            return True
        except Exception:
            log.exception("telegram send")
            return False

    def send_alert(self, text: str, photos: list[bytes], item_id: str) -> int | None:
        keyboard = {
            "inline_keyboard": [[
                {"text": "Мусор", "callback_data": f"junk:{item_id}"},
                {"text": "Взял", "callback_data": f"taken:{item_id}"},
            ]]
        }
        try:
            if not photos:
                result = self._call(
                    "sendMessage",
                    {
                        "chat_id": self.chat_id,
                        "text": text,
                        "reply_markup": keyboard,
                    },
                )
                return int(result["result"]["message_id"])
            if len(text) <= 1000:
                result = self._send_photo(photos[0], caption=text, keyboard=keyboard, reply_to=None)
                message_id = int(result["result"]["message_id"])
                for blob in photos[1:]:
                    self._send_photo(blob, caption=None, keyboard=None, reply_to=message_id)
                return message_id
            result = self._call(
                "sendMessage",
                {"chat_id": self.chat_id, "text": text, "reply_markup": keyboard},
            )
            message_id = int(result["result"]["message_id"])
            for blob in photos:
                self._send_photo(blob, caption=None, keyboard=None, reply_to=message_id)
            return message_id
        except Exception:
            log.exception("telegram alert %s", item_id)
            return None

    def _loop(self) -> None:
        failures = 0
        while not self._stop.is_set():
            try:
                payload = self._call(
                    "getUpdates",
                    {
                        "offset": self._offset,
                        "timeout": 25,
                        "allowed_updates": ["message", "callback_query"],
                    },
                    timeout=40,
                )
            except Exception as exc:
                if self._stop.is_set():
                    return
                failures += 1
                delay = min(60, 5 * (2 ** min(failures - 1, 4)))
                log.warning(
                    "telegram poll failed type=%s consecutive_failures=%d retry_in_seconds=%d",
                    type(exc).__name__, failures, delay,
                )
                self._stop.wait(delay)
                continue
            if failures:
                log.info("telegram polling recovered after %d consecutive failures", failures)
            failures = 0
            for update in payload.get("result", []):
                self._process_update(update)

    def _process_update(self, update: dict) -> None:
        update_id = int(update.get("update_id", -1))
        if update_id < 0:
            return
        if self._db is not None and not self._db.claim_telegram_update(update_id):
            # Telegram may replay an update if the process stopped before polling again.
            self._offset = max(self._offset, update_id + 1)
            self._db.set_state("telegram_update_offset", str(self._offset))
            return
        try:
            self._handle(update)
        except Exception:
            log.exception("telegram update")
        finally:
            self._offset = max(self._offset, update_id + 1)
            if self._db is not None:
                self._db.set_state("telegram_update_offset", str(self._offset))

    def _handle(self, update: dict) -> None:
        if "callback_query" in update:
            self._handle_callback(update["callback_query"])
            return
        message = update.get("message") or {}
        chat = str((message.get("chat") or {}).get("id", ""))
        if chat != self.chat_id:
            return
        text = (message.get("text") or "").strip()
        if text == "/status" or text.startswith("/status@"):
            try:
                body = self._status_provider()
            except Exception:
                log.exception("status")
                body = "Не удалось собрать статус."
            self.send_text(body)
            return
        if self._on_text is None:
            return
        reply_to = _reply_to_id(message)
        try:
            reply = self._on_text(text, reply_to)
        except Exception:
            log.exception("ledger")
            self.send_text("Не удалось записать сделку.")
            return
        if reply:
            self.send_text(reply)

    def _handle_callback(self, callback: dict) -> None:
        message = callback.get("message") or {}
        chat = str((message.get("chat") or {}).get("id", ""))
        callback_id = callback.get("id", "")
        if chat != self.chat_id:
            self._answer(callback_id, "Не тот чат")
            return
        data = callback.get("data") or ""
        kind, _, item_id = data.partition(":")
        if kind not in {"junk", "taken"} or not item_id.isdigit():
            self._answer(callback_id, "Не понял кнопку")
            return
        try:
            ok = bool(self._on_label(item_id, kind))
        except Exception:
            log.exception("label")
            self._answer(callback_id, "Ошибка записи")
            return
        if kind == "junk":
            note = "Записано: мусор" if ok else "Лот не найден"
        else:
            note = "Записано: взял" if ok else "Лот не найден"
        self._answer(callback_id, note)
        if ok and kind == "taken" and self._on_taken is not None:
            try:
                prompt = self._on_taken(item_id)
            except Exception:
                log.exception("taken prompt")
                return
            if prompt:
                self.send_text(prompt)

    def _answer(self, callback_id: str, text: str) -> None:
        if not callback_id:
            return
        try:
            self._call(
                "answerCallbackQuery",
                {"callback_query_id": callback_id, "text": text},
            )
        except Exception:
            log.exception("answer callback")

    def _send_photo(
        self,
        blob: bytes,
        *,
        caption: str | None,
        keyboard: dict | None,
        reply_to: int | None,
    ) -> dict:
        fields = {"chat_id": self.chat_id}
        if caption:
            fields["caption"] = caption
        if keyboard is not None:
            fields["reply_markup"] = json.dumps(keyboard, ensure_ascii=False)
        if reply_to is not None:
            fields["reply_to_message_id"] = str(reply_to)
        return self._multipart(
            "sendPhoto",
            fields,
            {"photo": ("listing.jpg", blob, "image/jpeg")},
        )

    def _call(self, method: str, payload: dict, timeout: float = 30) -> dict:
        data = json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(
            self._url(method),
            data=data,
            headers={"Content-Type": "application/json"},
        )
        return self._read(request, timeout)

    def _multipart(self, method: str, fields: dict, files: dict) -> dict:
        boundary = "----fbscan" + uuid.uuid4().hex
        chunks: list[bytes] = []
        for key, value in fields.items():
            chunks.append(f"--{boundary}\r\n".encode())
            chunks.append(f'Content-Disposition: form-data; name="{key}"\r\n\r\n'.encode())
            chunks.append(str(value).encode("utf-8"))
            chunks.append(b"\r\n")
        for key, (filename, blob, content_type) in files.items():
            chunks.append(f"--{boundary}\r\n".encode())
            chunks.append(
                (
                    f'Content-Disposition: form-data; name="{key}"; filename="{filename}"\r\n'
                    f"Content-Type: {content_type}\r\n\r\n"
                ).encode()
            )
            chunks.append(blob)
            chunks.append(b"\r\n")
        chunks.append(f"--{boundary}--\r\n".encode())
        request = urllib.request.Request(
            self._url(method),
            data=b"".join(chunks),
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        )
        return self._read(request, 60)

    def _read(self, request: urllib.request.Request, timeout: float) -> dict:
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                body = response.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"telegram {exc.code}: {detail[:300]}") from exc
        payload = json.loads(body)
        if not payload.get("ok", False):
            raise RuntimeError(f"telegram error: {payload}")
        return payload

    def _url(self, method: str) -> str:
        return f"https://api.telegram.org/bot{self.token}/{method}"


def _reply_to_id(message: dict) -> int | None:
    reply = message.get("reply_to_message") or {}
    raw_id = reply.get("message_id")
    if isinstance(raw_id, int):
        return raw_id
    return None
