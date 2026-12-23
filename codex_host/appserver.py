"""Client JSON-RPC cho `codex app-server` qua stdio.

Giao thức: mỗi dòng stdout/stdin là một thông điệp JSON (JSON-RPC 2.0 nhưng
không có trường "jsonrpc"). Có ba loại thông điệp từ server:

* response      – có "id" và "result"/"error", trả lời request của mình.
* notification  – có "method", không có "id" (vd. item/agentMessage/delta).
* server request– có "method" và "id": server hỏi ngược lại client
                  (vd. xin phép chạy lệnh) và chờ mình trả lời.

Đọc stdout bằng thread riêng rồi đẩy về event loop, để chạy được với mọi
loại event loop trên Windows (Selector không hỗ trợ subprocess bất đồng bộ).
"""

from __future__ import annotations

import asyncio
import glob
import itertools
import json
import logging
import os
import shutil
import subprocess
import threading
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

log = logging.getLogger("codex_host.appserver")

NotificationHandler = Callable[[str, dict[str, Any]], Awaitable[None] | None]
ServerRequestHandler = Callable[[Any, str, dict[str, Any]], Awaitable[None] | None]
ExitHandler = Callable[[int | None], Awaitable[None] | None]


class AppServerError(RuntimeError):
    """Lỗi do app-server trả về (trường "error" của response)."""

    def __init__(self, method: str, error: dict[str, Any]):
        self.code = error.get("code")
        self.data = error.get("data")
        super().__init__(f"{method}: {error.get('message', error)}")


class AppServerExited(RuntimeError):
    """Tiến trình app-server đã dừng trước khi trả lời."""


def find_codex_binary(explicit: str | None = None) -> str:
    """Tìm codex: tham số > biến CODEX_BIN > PATH > bản đi kèm extension VS Code."""
    for candidate in (explicit, os.environ.get("CODEX_BIN")):
        if candidate:
            if Path(candidate).is_file():
                return candidate
            raise FileNotFoundError(f"Không thấy codex tại: {candidate}")

    on_path = shutil.which("codex")
    if on_path:
        return on_path

    exe = "codex.exe" if os.name == "nt" else "codex"
    home = Path.home()
    patterns = [
        str(home / ".vscode" / "extensions" / "openai.chatgpt-*" / "bin" / "*" / exe),
        str(home / ".vscode-insiders" / "extensions" / "openai.chatgpt-*" / "bin" / "*" / exe),
        str(home / ".cursor" / "extensions" / "openai.chatgpt-*" / "bin" / "*" / exe),
    ]
    found = [p for pat in patterns for p in glob.glob(pat)]
    if found:
        # Bản extension mới nhất được sửa gần nhất.
        return max(found, key=os.path.getmtime)

    raise FileNotFoundError(
        "Không tìm thấy codex. Cài bằng `npm i -g @openai/codex` "
        "hoặc đặt biến môi trường CODEX_BIN trỏ tới codex(.exe)."
    )


class AppServer:
    """Một tiến trình `codex app-server` và kênh JSON-RPC tới nó."""

    def __init__(
        self,
        binary: str,
        *,
        client_name: str = "codex_host",
        client_version: str = "0.1.0",
        extra_args: list[str] | None = None,
    ) -> None:
        self.binary = binary
        self.client_name = client_name
        self.client_version = client_version
        self.extra_args = extra_args or []

        self._proc: subprocess.Popen[bytes] | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._ids = itertools.count(1)
        self._pending: dict[Any, tuple[str, asyncio.Future[Any]]] = {}
        self._write_lock = threading.Lock()

        self.on_notification: NotificationHandler | None = None
        self.on_server_request: ServerRequestHandler | None = None
        self.on_exit: ExitHandler | None = None
        self.user_agent: str | None = None

    # ------------------------------------------------------------------ vòng đời

    @property
    def running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    async def start(self) -> dict[str, Any]:
        """Khởi động tiến trình và bắt tay `initialize` / `initialized`."""
        if self.running:
            raise RuntimeError("app-server đang chạy")
        self._loop = asyncio.get_running_loop()

        flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        self._proc = subprocess.Popen(
            [self.binary, "app-server", *self.extra_args],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=flags,
        )
        proc = self._proc
        threading.Thread(target=self._read_stdout, args=(proc,), daemon=True).start()
        threading.Thread(target=self._read_stderr, args=(proc,), daemon=True).start()

        result = await self.request(
            "initialize",
            {
                "clientInfo": {
                    "name": self.client_name,
                    "title": "Codex Host",
                    "version": self.client_version,
                },
                "capabilities": {"experimentalApi": False, "requestAttestation": False},
            },
            timeout=30,
        )
        self.notify("initialized")
        self.user_agent = (result or {}).get("userAgent")
        log.info("app-server sẵn sàng (pid %s) %s", proc.pid, self.user_agent or "")
        return result

    async def stop(self) -> None:
        proc, self._proc = self._proc, None
        if proc is None:
            return
        try:
            if proc.stdin:
                proc.stdin.close()
            await asyncio.to_thread(proc.wait, 5)
        except (subprocess.TimeoutExpired, OSError):
            proc.kill()
        self._fail_pending(AppServerExited("app-server đã dừng"))

    # ------------------------------------------------------------------ gửi

    def _send(self, message: dict[str, Any]) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None or proc.poll() is not None:
            raise AppServerExited("app-server không chạy")
        data = (json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8")
        with self._write_lock:
            proc.stdin.write(data)
            proc.stdin.flush()

    async def request(self, method: str, params: dict[str, Any] | None = None, *, timeout: float | None = 120) -> Any:
        assert self._loop is not None
        req_id = next(self._ids)
        fut: asyncio.Future[Any] = self._loop.create_future()
        self._pending[req_id] = (method, fut)
        try:
            self._send({"id": req_id, "method": method, "params": params or {}})
            return await asyncio.wait_for(fut, timeout)
        finally:
            self._pending.pop(req_id, None)

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        msg: dict[str, Any] = {"method": method}
        if params is not None:
            msg["params"] = params
        self._send(msg)

    def respond(self, req_id: Any, result: Any) -> None:
        self._send({"id": req_id, "result": result})

    def respond_error(self, req_id: Any, message: str, code: int = -32000) -> None:
        self._send({"id": req_id, "error": {"code": code, "message": message}})

    # ------------------------------------------------------------------ nhận

    def _read_stdout(self, proc: subprocess.Popen[bytes]) -> None:
        assert proc.stdout is not None and self._loop is not None
        loop = self._loop
        for raw in proc.stdout:
            line = raw.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                log.warning("Dòng không phải JSON từ app-server: %.200r", line)
                continue
            loop.call_soon_threadsafe(self._dispatch, msg)
        code = proc.wait()
        loop.call_soon_threadsafe(self._on_proc_exit, proc, code)

    def _read_stderr(self, proc: subprocess.Popen[bytes]) -> None:
        assert proc.stderr is not None
        for raw in proc.stderr:
            text = raw.decode("utf-8", "replace").rstrip()
            if text:
                log.debug("[app-server] %s", text)

    def _dispatch(self, msg: dict[str, Any]) -> None:
        method = msg.get("method")
        if method is None:  # response
            entry = self._pending.get(msg.get("id"))
            if entry is None:
                return
            req_method, fut = entry
            if fut.done():
                return
            if "error" in msg:
                fut.set_exception(AppServerError(req_method, msg["error"] or {}))
            else:
                fut.set_result(msg.get("result"))
            return

        params = msg.get("params") or {}
        if "id" in msg:  # server request
            if self.on_server_request is None:
                self.respond_error(msg["id"], "Client không hỗ trợ yêu cầu này", -32601)
            else:
                self._run(self.on_server_request(msg["id"], method, params))
        elif self.on_notification is not None:
            self._run(self.on_notification(method, params))

    def _on_proc_exit(self, proc: subprocess.Popen[bytes], code: int | None) -> None:
        if self._proc is proc:
            self._proc = None
        log.warning("app-server đã thoát (mã %s)", code)
        self._fail_pending(AppServerExited(f"app-server đã thoát (mã {code})"))
        if self.on_exit is not None:
            self._run(self.on_exit(code))

    def _fail_pending(self, exc: Exception) -> None:
        for _, fut in list(self._pending.values()):
            if not fut.done():
                fut.set_exception(exc)
        self._pending.clear()

    @staticmethod
    def _run(result: Awaitable[None] | None) -> None:
        if asyncio.iscoroutine(result) or isinstance(result, asyncio.Future):
            task = asyncio.ensure_future(result)
            task.add_done_callback(_log_task_error)


def _log_task_error(task: asyncio.Future[Any]) -> None:
    if not task.cancelled() and task.exception() is not None:
        log.error("Lỗi khi xử lý thông điệp app-server", exc_info=task.exception())
