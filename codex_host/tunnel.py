"""Mở host ra Internet qua tunnel HTTPS: Tailscale Funnel hoặc Cloudflare quick tunnel.

Host vẫn chỉ nghe ở 127.0.0.1; tunnel chạy như tiến trình con, nhận HTTPS từ
Internet rồi chuyển về cổng local. Dừng host là tunnel đóng theo.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import threading
from pathlib import Path

log = logging.getLogger("codex_host.tunnel")

PROVIDERS = ("cloudflare", "tailscale")
_URL_RE = {
    "tailscale": re.compile(r"https://[a-z0-9.-]+\.ts\.net\S*", re.I),
    "cloudflare": re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com", re.I),
}
_WINDOWS_PATHS = {
    "tailscale": [r"C:\Program Files\Tailscale\tailscale.exe"],
    "cloudflare": [
        r"C:\Program Files (x86)\cloudflared\cloudflared.exe",
        r"C:\Program Files\cloudflared\cloudflared.exe",
        os.path.expandvars(r"%LOCALAPPDATA%\cloudflared\cloudflared.exe"),
    ],
}
_INSTALL_HINT = {
    "tailscale": "Cài Tailscale (https://tailscale.com/download) và đăng nhập.",
    "cloudflare": (
        "Tải cloudflared-windows-amd64.exe tại https://github.com/cloudflare/cloudflared/releases/latest, "
        "đổi tên thành cloudflared.exe, đặt vào %LOCALAPPDATA%\\cloudflared\\ hoặc thư mục gốc của project, "
        "hoặc chỉ đường dẫn bằng biến CLOUDFLARED_BIN."
    ),
}


class TunnelError(RuntimeError):
    pass


def _find(provider: str) -> str:
    name = "tailscale" if provider == "tailscale" else "cloudflared"
    env = os.environ.get(f"{name.upper()}_BIN")
    if env and Path(env).is_file():
        return env
    local = Path(__file__).resolve().parent.parent / f"{name}.exe"  # đặt cạnh run.ps1
    found = shutil.which(name) or (str(local) if local.is_file() else None)
    if found:
        return found
    if os.name == "nt":
        for p in _WINDOWS_PATHS[provider]:
            if Path(p).is_file():
                return p
    raise TunnelError(f"Không tìm thấy {name}. {_INSTALL_HINT[provider]}")


def _tailscale_url(binary: str) -> str:
    """Tên miền HTTPS của máy này trong tailnet, biết trước khi mở Funnel."""
    try:
        out = subprocess.run([binary, "status", "--json"], capture_output=True, timeout=15, check=True).stdout
        info = json.loads(out)
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise TunnelError(f"Không đọc được trạng thái Tailscale: {exc}") from exc
    if info.get("BackendState") != "Running":
        raise TunnelError("Tailscale chưa kết nối. Mở Tailscale và đăng nhập trước.")
    dns = ((info.get("Self") or {}).get("DNSName") or "").rstrip(".")
    if not dns:
        raise TunnelError("Tailscale chưa có tên miền MagicDNS. Bật MagicDNS và HTTPS trong trang quản trị Tailscale.")
    return f"https://{dns}"


class Tunnel:
    def __init__(self, provider: str, port: int) -> None:
        if provider not in PROVIDERS:
            raise TunnelError(f"Tunnel không hỗ trợ: {provider}")
        self.provider = provider
        self.port = port
        self.binary = _find(provider)
        self.url: str | None = None
        self.proc: subprocess.Popen[str] | None = None
        self._ready = threading.Event()

    def start(self, timeout: float = 300) -> str:
        # 5 phút: đủ để bấm link bật Funnel/HTTPS mà Tailscale in ra lần đầu.
        """Chạy tunnel, trả về URL public. Báo lỗi nếu không lên kịp."""
        target = f"http://127.0.0.1:{self.port}"
        if self.provider == "tailscale":
            self.url = _tailscale_url(self.binary)
            cmd = [self.binary, "funnel", target]
        else:
            cmd = [self.binary, "tunnel", "--no-autoupdate", "--url", target]

        flags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
        self.proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
            text=True, encoding="utf-8", errors="replace", creationflags=flags,
        )
        threading.Thread(target=self._pump, daemon=True, name="tunnel-output").start()

        if not self._ready.wait(timeout):
            alive = self.proc.poll() is None
            self.stop()
            raise TunnelError(
                "Tunnel không mở được trong thời gian chờ." if alive else "Tunnel đã thoát. Xem log phía trên."
            )
        if self.proc.poll() is not None:
            raise TunnelError("Tunnel đã thoát. Xem log phía trên.")
        assert self.url
        return self.url

    def _pump(self) -> None:
        assert self.proc and self.proc.stdout
        for raw in self.proc.stdout:
            line = raw.rstrip()
            if not line:
                continue
            # Trước khi có URL: in hết (Tailscale có thể in link bật Funnel, phải cho người dùng thấy).
            # Sau đó chỉ in cảnh báo/lỗi; còn lại để --verbose.
            noisy = self._ready.is_set() and not re.search(r"\b(ERR|WRN|error|warn)", line, re.I)
            log.log(logging.DEBUG if noisy else logging.INFO, "[%s] %s", self.provider, line)
            m = _URL_RE[self.provider].search(line)
            if m and not self._ready.is_set():
                if self.provider == "cloudflare":
                    self.url = m.group(0)
                    self._ready.set()
                elif "login.tailscale.com" not in line:
                    self._ready.set()
        self._ready.set()  # tiến trình thoát: đánh thức start() để báo lỗi

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
