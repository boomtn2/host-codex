"""Web host cho Codex: FastAPI + WebSocket, cầu nối tới một `codex app-server`.

Trình duyệt <-> WebSocket /ws <-> Hub <-> AppServer (stdio JSON-RPC) <-> Codex

Thông điệp trình duyệt gửi lên (JSON):
  {"type": "list"}                         liệt kê thread gần đây
  {"type": "start"}                        tạo thread mới trong workspace
  {"type": "resume", "threadId": "..."}    mở lại thread cũ
  {"type": "send", "text": "..."}          gửi tin nhắn (bắt đầu một turn)
  {"type": "interrupt"}                    dừng turn đang chạy
  {"type": "approval", "requestId": ..., "decision": "accept|acceptForSession|decline|cancel"}

Host gửi xuống:
  {"type": "status", ...}                  thông tin codex/tài khoản/workspace
  {"type": "threads", "threads": [...]}
  {"type": "thread", "thread": {...}, "turns": [...]}
  {"type": "event", "method": "...", "params": {...}}   notification của thread
  {"type": "approval", "requestId": ..., "method": "...", "params": {...}}
  {"type": "error", "message": "..."}
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from fastapi import FastAPI, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse

from .appserver import AppServer, AppServerError, AppServerExited, find_codex_binary

log = logging.getLogger("codex_host")
STATIC = Path(__file__).parent / "static"

# Các yêu cầu ngược từ Codex mà giao diện web xử lý được.
APPROVAL_METHODS = {
    "item/commandExecution/requestApproval",
    "item/fileChange/requestApproval",
}
DECISIONS = {"accept", "acceptForSession", "decline", "cancel"}

TRANSLATOR_INSTRUCTIONS = (
    "You are a literary translation engine used by a novel reader app. "
    "Never use tools, never run commands, never read or write files. "
    "Follow the user's instructions about the target language and style exactly. "
    "Output only the translated/edited text, keeping one paragraph per line, "
    "with no preface, notes, headings or code fences."
)
COMIC_INSTRUCTIONS = (
    "You are a comic/manga translation engine used by a reader app. "
    "Never use tools, never run commands, never read or write files. "
    "The user message lists speech-bubble texts recognized by OCR, each with an id, and may attach "
    "cropped images of bubbles whose OCR is unreliable: read those images to correct the text before "
    "translating. Follow the user's instructions about the target language, style and output format "
    "exactly. Output only the requested lines, with no preface, notes or code fences."
)
TRANSLATE_MAX_CHARS = 60_000
# Ảnh cắt các bóng thoại khó đọc (truyện tranh), dạng data URL.
TRANSLATE_MAX_IMAGES = 24
TRANSLATE_MAX_IMAGE_CHARS = 2_000_000
_IMAGE_PREFIXES = ("data:image/png;base64,", "data:image/jpeg;base64,", "data:image/webp;base64,")
TRANSLATE_IDLE_TIMEOUT = 180  # giây không có sự kiện nào thì coi như treo

# Chống dò token: sai quá AUTH_MAX_FAILS lần trong AUTH_WINDOW giây thì khoá IP đó AUTH_LOCKOUT giây.
AUTH_MAX_FAILS = 10
AUTH_WINDOW = 600
AUTH_LOCKOUT = 900

SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
}


@dataclass
class Settings:
    workspace: Path
    token: str | None = None
    sandbox: str = "workspace-write"
    approval_policy: str = "on-request"
    model: str | None = None
    codex_bin: str | None = None
    translate_model: str | None = None
    translate_effort: str | None = "low"
    # Chế độ public: host nằm sau tunnel (cùng máy) nên tin header IP của proxy.
    trust_proxy: bool = False
    # Origin được phép ngoài chính Host, ví dụ https://may.tailnet.ts.net
    allowed_origins: set[str] = field(default_factory=set)


class AuthGuard:
    """Kiểm tra token, khoá tạm IP đoán sai nhiều lần."""

    def __init__(self, token: str | None) -> None:
        self.token = token
        self.fails: dict[str, list[float]] = {}
        self.locked: dict[str, float] = {}

    def check(self, ip: str, given: str) -> str | None:
        """None nếu hợp lệ, ngược lại là lý do: 'locked' hoặc 'token'."""
        if not self.token:
            return None
        now = time.monotonic()
        until = self.locked.get(ip)
        if until and until > now:
            return "locked"
        self.locked.pop(ip, None)
        if hmac.compare_digest(given.encode(), self.token.encode()):
            self.fails.pop(ip, None)
            return None
        recent = [t for t in self.fails.get(ip, []) if now - t < AUTH_WINDOW]
        recent.append(now)
        self.fails[ip] = recent
        if len(recent) >= AUTH_MAX_FAILS:
            self.locked[ip] = now + AUTH_LOCKOUT
            self.fails.pop(ip, None)
            log.warning("Khoá %s trong %d phút vì sai token %d lần", ip, AUTH_LOCKOUT // 60, AUTH_MAX_FAILS)
        if len(self.fails) > 10_000:  # không để bảng phình vô hạn
            self.fails.clear()
        return "token"


@dataclass(eq=False)  # so sánh theo đối tượng để dùng được trong set
class Session:
    ws: WebSocket
    thread_id: str | None = None
    send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    async def send(self, payload: dict[str, Any]) -> None:
        async with self.send_lock:
            try:
                await self.ws.send_json(payload)
            except (RuntimeError, WebSocketDisconnect):
                pass  # trình duyệt đã đóng; vòng nhận sẽ dọn dẹp


class Hub:
    """Một app-server dùng chung, chia sự kiện theo thread cho các trình duyệt."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.binary = find_codex_binary(settings.codex_bin)
        self.server = AppServer(self.binary)
        self.server.on_notification = self._on_notification
        self.server.on_server_request = self._on_server_request
        self.server.on_exit = self._on_exit

        self.sessions: set[Session] = set()
        self.active_turn: dict[str, str] = {}  # threadId -> turnId đang chạy
        # Yêu cầu duyệt chưa trả lời: giữ lại để gửi cho trình duyệt mở sau.
        self.pending: dict[Any, dict[str, Any]] = {}
        # Thread dịch (API /api/translate) -> hàng đợi sự kiện của nó.
        self.listeners: dict[str, asyncio.Queue[tuple[str, dict[str, Any]]]] = {}
        self._closing = False
        self._restart_lock = asyncio.Lock()

    # ------------------------------------------------------------- vòng đời

    async def start(self) -> None:
        log.info("Dùng codex: %s", self.binary)
        await self.server.start()

    async def stop(self) -> None:
        self._closing = True
        await self.server.stop()

    async def _on_exit(self, code: int | None) -> None:
        if self._closing:
            return
        self.active_turn.clear()
        self.pending.clear()
        await self._broadcast({"type": "error", "message": "Codex app-server bị dừng, đang khởi động lại…"})
        async with self._restart_lock:
            if self.server.running:
                return
            for delay in (1, 3, 10):
                await asyncio.sleep(delay)
                try:
                    await self.server.start()
                    break
                except Exception as exc:  # noqa: BLE001
                    log.error("Khởi động lại app-server thất bại: %s", exc)
            else:
                await self._broadcast({"type": "error", "message": "Không khởi động lại được Codex. Hãy chạy lại host."})
                return
        # Nạp lại các thread đang mở để tiếp tục nhận sự kiện.
        for thread_id in {s.thread_id for s in self.sessions if s.thread_id}:
            try:
                await self._resume(thread_id, exclude_turns=True)
            except Exception as exc:  # noqa: BLE001
                log.warning("Không nạp lại được thread %s: %s", thread_id, exc)
        await self._broadcast({"type": "status", **await self.status()})

    # ------------------------------------------------------------- từ Codex

    async def _on_notification(self, method: str, params: dict[str, Any]) -> None:
        thread_id = params.get("threadId") or (params.get("thread") or {}).get("id")

        if method == "turn/started" and thread_id:
            self.active_turn[thread_id] = params["turn"]["id"]
        elif method == "turn/completed" and thread_id:
            self.active_turn.pop(thread_id, None)
        elif method == "serverRequest/resolved":
            self.pending.pop(params.get("requestId"), None)

        queue = self.listeners.get(thread_id) if thread_id else None
        if queue is not None:
            queue.put_nowait((method, params))
        elif thread_id:
            await self._to_thread(thread_id, {"type": "event", "method": method, "params": params})
        elif method in ("account/updated", "account/login/completed"):
            await self._broadcast({"type": "status", **await self.status()})

    async def _on_server_request(self, req_id: Any, method: str, params: dict[str, Any]) -> None:
        if method not in APPROVAL_METHODS:
            # Không hỗ trợ trên web: từ chối rõ ràng để Codex không chờ mãi.
            log.info("Từ chối yêu cầu không hỗ trợ: %s", method)
            self.server.respond_error(req_id, f"Codex Host chưa hỗ trợ {method}", -32601)
            return
        thread_id = params.get("threadId")
        if thread_id in self.listeners:
            # Thread dịch không được chạy lệnh hay sửa file.
            self.server.respond(req_id, {"decision": "decline"})
            return
        self.pending[req_id] ={"threadId": thread_id, "method": method, "params": params}
        await self._to_thread(thread_id, {"type": "approval", "requestId": req_id, "method": method, "params": params})

    # ------------------------------------------------------------- phát tin

    async def _to_thread(self, thread_id: str | None, payload: dict[str, Any]) -> None:
        targets = [s for s in self.sessions if s.thread_id == thread_id]
        await asyncio.gather(*(s.send(payload) for s in targets))

    async def _broadcast(self, payload: dict[str, Any]) -> None:
        await asyncio.gather(*(s.send(payload) for s in list(self.sessions)))

    # ------------------------------------------------------------- thao tác

    async def status(self) -> dict[str, Any]:
        account: dict[str, Any] | None = None
        needs_login = False
        try:
            res = await self.server.request("account/read", {}, timeout=15)
            account = res.get("account")
            needs_login = bool(res.get("requiresOpenaiAuth")) and account is None
        except Exception as exc:  # noqa: BLE001
            log.warning("account/read lỗi: %s", exc)
        return {
            "codex": self.server.user_agent,
            "running": self.server.running,
            "account": account,
            "needsLogin": needs_login,
            "workspace": str(self.settings.workspace),
            "sandbox": self.settings.sandbox,
            "approvalPolicy": self.settings.approval_policy,
        }

    def _thread_options(self) -> dict[str, Any]:
        opts: dict[str, Any] = {
            "cwd": str(self.settings.workspace),
            "sandbox": self.settings.sandbox,
            "approvalPolicy": self.settings.approval_policy,
        }
        if self.settings.model:
            opts["model"] = self.settings.model
        return opts

    async def list_threads(self) -> list[dict[str, Any]]:
        res = await self.server.request("thread/list", {"limit": 30, "cwd": str(self.settings.workspace)})
        return [
            {
                "id": t["id"],
                "name": t.get("name"),
                "preview": t.get("preview") or "",
                "updatedAt": t.get("updatedAt"),
            }
            for t in res.get("data", [])
        ]

    async def start_thread(self) -> dict[str, Any]:
        return await self.server.request("thread/start", self._thread_options())

    async def _resume(self, thread_id: str, *, exclude_turns: bool = False) -> dict[str, Any]:
        params = {"threadId": thread_id, **self._thread_options()}
        if exclude_turns:
            params["excludeTurns"] = True
        return await self.server.request("thread/resume", params)

    async def send_text(self, thread_id: str, text: str) -> None:
        if thread_id in self.active_turn:
            # Đang chạy: chèn thêm chỉ dẫn vào turn hiện tại.
            await self.server.request(
                "turn/steer",
                {"threadId": thread_id, "expectedTurnId": self.active_turn[thread_id],
                 "input": [{"type": "text", "text": text, "text_elements": []}]},
            )
            return
        res = await self.server.request(
            "turn/start",
            {"threadId": thread_id, "input": [{"type": "text", "text": text, "text_elements": []}]},
        )
        self.active_turn[thread_id] = res["turn"]["id"]

    async def interrupt(self, thread_id: str) -> None:
        turn_id = self.active_turn.get(thread_id)
        if turn_id:
            await self.server.request("turn/interrupt", {"threadId": thread_id, "turnId": turn_id})

    async def translate_stream(
        self,
        text: str,
        *,
        model: str | None = None,
        effort: str | None = None,
        images: list[str] | None = None,
        instructions: str = TRANSLATOR_INSTRUCTIONS,
    ) -> AsyncIterator[dict[str, Any]]:
        """Một lượt dịch trên thread tạm (không lưu, chỉ đọc, không hỏi duyệt).

        Phát ra: {"t":"reset"} khi Codex bắt đầu một câu trả lời mới (bỏ phần
        đã nhận), {"t":"delta","d":...}, rồi {"t":"done","text":...} hoặc
        {"t":"error","message":...}.
        """
        start: dict[str, Any] = {
            "cwd": str(self.settings.workspace),
            "sandbox": "read-only",
            "approvalPolicy": "never",
            "ephemeral": True,
            "developerInstructions": instructions,
        }
        if model or self.settings.translate_model:
            start["model"] = model or self.settings.translate_model
        res = await self.server.request("thread/start", start)
        thread_id: str = res["thread"]["id"]
        queue: asyncio.Queue[tuple[str, dict[str, Any]]] = asyncio.Queue()
        self.listeners[thread_id] = queue
        turn_id: str | None = None
        finished = False
        try:
            turn: dict[str, Any] = {
                "threadId": thread_id,
                "input": [
                    {"type": "text", "text": text, "text_elements": []},
                    *({"type": "image", "url": url} for url in images or ()),
                ],
            }
            if effort or self.settings.translate_effort:
                turn["effort"] = effort or self.settings.translate_effort
            turn_id = (await self.server.request("turn/start", turn))["turn"]["id"]

            current: str | None = None
            final_text: str | None = None
            last_error: str | None = None
            while True:
                try:
                    method, p = await asyncio.wait_for(queue.get(), TRANSLATE_IDLE_TIMEOUT)
                except TimeoutError:
                    yield {"t": "error", "message": "Codex không phản hồi quá lâu, đã dừng."}
                    return
                item = p.get("item") or {}
                if method == "item/started" and item.get("type") == "agentMessage":
                    current = item["id"]
                    yield {"t": "reset"}
                elif method == "item/agentMessage/delta" and p.get("itemId") == current:
                    yield {"t": "delta", "d": p["delta"]}
                elif method == "item/completed" and item.get("type") == "agentMessage":
                    if final_text is None or item.get("phase") != "commentary":
                        final_text = item.get("text", "")
                elif method == "error" and not p.get("willRetry"):
                    last_error = (p.get("error") or {}).get("message")
                elif method == "turn/completed":
                    finished = True
                    t = p["turn"]
                    if t["status"] == "completed" and final_text:
                        yield {"t": "done", "text": final_text}
                    else:
                        msg = (t.get("error") or {}).get("message") or last_error or "Codex không trả về bản dịch."
                        yield {"t": "error", "message": msg}
                    return
        finally:
            self.listeners.pop(thread_id, None)
            # Client ngắt giữa chừng: dừng turn để không tốn quota. Chạy nền vì
            # generator có thể đang bị huỷ.
            asyncio.ensure_future(self._cleanup_translation(thread_id, None if finished else turn_id))

    async def _cleanup_translation(self, thread_id: str, turn_id: str | None) -> None:
        try:
            if turn_id:
                await self.server.request("turn/interrupt", {"threadId": thread_id, "turnId": turn_id}, timeout=15)
            await self.server.request("thread/unsubscribe", {"threadId": thread_id}, timeout=15)
        except Exception as exc:  # noqa: BLE001
            log.debug("Dọn thread dịch %s: %s", thread_id, exc)

    def answer(self, req_id: Any, decision: str) -> bool:
        if decision not in DECISIONS or self.pending.pop(req_id, None) is None:
            return False
        self.server.respond(req_id, {"decision": decision})
        return True


# ===================================================================== app


def summarize_thread(res: dict[str, Any]) -> dict[str, Any]:
    t = res["thread"]
    return {
        "id": t["id"],
        "name": t.get("name"),
        "preview": t.get("preview"),
        "cwd": res.get("cwd") or t.get("cwd"),
        "model": res.get("model") or t.get("model"),
    }


def create_app(settings: Settings) -> FastAPI:
    hub = Hub(settings)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        await hub.start()
        try:
            yield
        finally:
            await hub.stop()

    app = FastAPI(title="Codex Host", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.hub = hub
    guard = AuthGuard(settings.token)

    @app.middleware("http")
    async def security_headers(request: Request, call_next) -> Response:
        response = await call_next(request)
        for k, v in SECURITY_HEADERS.items():
            response.headers.setdefault(k, v)
        if request.headers.get("x-forwarded-proto") == "https" or request.url.scheme == "https":
            response.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
        return response

    @app.get("/")
    async def index() -> FileResponse:
        return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-store"})

    @app.post("/")
    async def wrong_post() -> JSONResponse:
        # Hay gặp khi dán nguyên link `https://…/?token=…` làm địa chỉ API.
        return _api_error(
            405,
            "Địa chỉ Codex Host chỉ gồm https://tên-miền (không kèm /?token=…); "
            "token nhập riêng hoặc gửi qua header Authorization.",
        )

    @app.get("/api/health")
    async def health() -> JSONResponse:
        return JSONResponse({"ok": hub.server.running, "codex": hub.server.user_agent})

    @app.post("/api/translate")
    async def translate(request: Request):
        """Dịch văn bản, trả về NDJSON từng dòng (xem Hub.translate_stream).

        Body: {"text": "...", "model"?: "...", "effort"?: "low|medium|high",
               "mode"?: "comic", "images"?: ["data:image/png;base64,..."]}
        mode "comic": dịch bóng thoại truyện tranh; images là ảnh cắt các bóng thoại khó đọc.
        Header: Authorization: Bearer <token> (khi host có token).
        """
        auth = request.headers.get("authorization", "")
        given = auth[7:] if auth.lower().startswith("bearer ") else ""
        denied = guard.check(_client_ip(settings, request.headers, request.client), given)
        if denied == "locked":
            return _api_error(429, "Sai token quá nhiều lần. Thử lại sau 15 phút.")
        if denied:
            return _api_error(401, "Sai hoặc thiếu mã truy cập (token) của Codex Host.")
        try:
            body = await request.json()
        except ValueError:
            return _api_error(400, "Body phải là JSON.")
        text = str(body.get("text") or "").strip()
        if not text:
            return _api_error(400, "Không có nội dung cần dịch.")
        if len(text) > TRANSLATE_MAX_CHARS:
            return _api_error(413, f"Văn bản quá dài (tối đa {TRANSLATE_MAX_CHARS} ký tự mỗi lần).")
        raw_images = body.get("images") or []
        if not isinstance(raw_images, list) or len(raw_images) > TRANSLATE_MAX_IMAGES:
            return _api_error(413, f"Tối đa {TRANSLATE_MAX_IMAGES} ảnh mỗi lần.")
        images = [str(x) for x in raw_images]
        if any(len(x) > TRANSLATE_MAX_IMAGE_CHARS or not x.startswith(_IMAGE_PREFIXES) for x in images):
            return _api_error(400, "Ảnh phải là data URL png/jpeg/webp base64, mỗi ảnh tối đa ~1.5 MB.")
        instructions = COMIC_INSTRUCTIONS if body.get("mode") == "comic" else TRANSLATOR_INSTRUCTIONS
        if not hub.server.running:
            return _api_error(503, "Codex app-server đang khởi động lại, thử lại sau vài giây.")

        async def lines() -> AsyncIterator[bytes]:
            yield _ndjson({"t": "start"})
            try:
                async for event in hub.translate_stream(
                    text,
                    model=body.get("model") or None,
                    effort=body.get("effort") or None,
                    images=images,
                    instructions=instructions,
                ):
                    yield _ndjson(event)
            except (AppServerError, AppServerExited, TimeoutError) as exc:
                yield _ndjson({"t": "error", "message": _friendly(exc)})

        return StreamingResponse(
            lines(), media_type="application/x-ndjson", headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"}
        )

    @app.websocket("/ws")
    async def ws_endpoint(ws: WebSocket) -> None:
        # Đóng sau khi accept để trình duyệt nhận được mã lỗi (4401/4403/4429);
        # đóng trước accept thì trình duyệt chỉ thấy 1006 và tự kết nối lại mãi.
        if not _origin_ok(ws, settings):
            await ws.accept()
            await ws.close(code=4403, reason="origin")
            return
        denied = guard.check(_client_ip(settings, ws.headers, ws.client), ws.query_params.get("token", ""))
        await ws.accept()
        if denied:
            await ws.close(code=4429 if denied == "locked" else 4401, reason=denied)
            return

        session = Session(ws)
        hub.sessions.add(session)
        try:
            await session.send({"type": "status", **await hub.status()})
            while True:
                msg = await ws.receive_json()
                try:
                    await _handle(hub, session, msg)
                except (AppServerError, AppServerExited, TimeoutError, KeyError, ValueError) as exc:
                    await session.send({"type": "error", "message": _friendly(exc)})
        except WebSocketDisconnect:
            pass
        finally:
            hub.sessions.discard(session)

    return app


async def _handle(hub: Hub, session: Session, msg: dict[str, Any]) -> None:
    kind = msg.get("type")

    if kind == "list":
        await session.send({"type": "threads", "threads": await hub.list_threads()})

    elif kind == "start":
        res = await hub.start_thread()
        session.thread_id = res["thread"]["id"]
        await session.send({"type": "thread", "thread": summarize_thread(res), "turns": []})

    elif kind == "resume":
        thread_id = str(msg["threadId"])
        res = await hub._resume(thread_id)
        session.thread_id = thread_id
        await session.send({
            "type": "thread",
            "thread": summarize_thread(res),
            "turns": res["thread"].get("turns", []),
            "activeTurn": hub.active_turn.get(thread_id),
        })
        # Gửi lại các yêu cầu duyệt còn treo của thread này.
        for req_id, p in list(hub.pending.items()):
            if p["threadId"] == thread_id:
                await session.send({"type": "approval", "requestId": req_id, "method": p["method"], "params": p["params"]})

    elif kind == "send":
        text = str(msg.get("text", "")).strip()
        if not text:
            return
        if not session.thread_id:
            res = await hub.start_thread()
            session.thread_id = res["thread"]["id"]
            await session.send({"type": "thread", "thread": summarize_thread(res), "turns": []})
        await hub.send_text(session.thread_id, text)

    elif kind == "interrupt":
        if session.thread_id:
            await hub.interrupt(session.thread_id)

    elif kind == "approval":
        if not hub.answer(msg.get("requestId"), str(msg.get("decision"))):
            await session.send({"type": "error", "message": "Yêu cầu duyệt này đã hết hạn hoặc đã được trả lời."})

    else:
        raise ValueError(f"Lệnh không hợp lệ: {kind!r}")


def _ndjson(obj: dict[str, Any]) -> bytes:
    return (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")


def _api_error(status: int, message: str) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status)


def _origin_ok(ws: WebSocket, settings: Settings) -> bool:
    """Chặn trang web lạ mở WebSocket tới host (cross-site WebSocket hijacking)."""
    origin = ws.headers.get("origin")
    if not origin:
        return True  # client không phải trình duyệt
    netloc = urlsplit(origin).netloc
    if netloc == ws.headers.get("host"):
        return True
    if settings.trust_proxy and netloc == ws.headers.get("x-forwarded-host"):
        return True
    return origin.rstrip("/") in settings.allowed_origins


def _client_ip(settings: Settings, headers: Any, client: Any) -> str:
    if settings.trust_proxy:
        ip = headers.get("cf-connecting-ip") or (headers.get("x-forwarded-for") or "").split(",")[0].strip()
        if ip:
            return ip
    return client.host if client else "?"


def _friendly(exc: Exception) -> str:
    if isinstance(exc, AppServerExited):
        return "Codex app-server không chạy. Đang thử khởi động lại, vui lòng đợi vài giây."
    if isinstance(exc, TimeoutError):
        return "Codex không phản hồi kịp. Thử lại sau."
    if isinstance(exc, AppServerError):
        return f"Codex báo lỗi: {exc}"
    return str(exc)
