"""Chạy: python -m codex_host [--host 127.0.0.1] [--port 8787] [--workspace .] [--public]"""

from __future__ import annotations

import argparse
import ipaddress
import logging
import os
import secrets
import socket
import sys
from pathlib import Path

import uvicorn

from .server import Settings, create_app
from .tunnel import PROVIDERS, Tunnel, TunnelError


def _is_loopback(host: str) -> bool:
    if host in ("localhost", ""):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _lan_ip() -> str | None:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))  # không gửi gói nào, chỉ để chọn card mạng
            return s.getsockname()[0]
    except OSError:
        return None


def _port_busy(host: str, port: int) -> bool:
    bind_host = "127.0.0.1" if host in ("localhost", "") else host
    family = socket.AF_INET6 if ":" in bind_host else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as s:
        try:
            s.bind((bind_host, port))
        except OSError:
            return True
    return False


def main() -> None:
    p = argparse.ArgumentParser(prog="codex_host", description="Host giao diện web cho Codex qua codex app-server.")
    p.add_argument("--host", default=os.environ.get("CODEX_HOST_HOST", "127.0.0.1"),
                   help="Địa chỉ lắng nghe. 0.0.0.0 để máy khác trong mạng truy cập (bắt buộc có token).")
    p.add_argument("--port", type=int, default=int(os.environ.get("CODEX_HOST_PORT", "8787")))
    p.add_argument("--workspace", default=os.environ.get("CODEX_HOST_WORKSPACE", "."),
                   help="Thư mục Codex làm việc (cwd của thread).")
    p.add_argument("--token", default=os.environ.get("CODEX_HOST_TOKEN"),
                   help="Mã truy cập. Tự sinh khi lắng nghe ngoài localhost.")
    p.add_argument("--sandbox", default="workspace-write",
                   choices=["read-only", "workspace-write", "danger-full-access"])
    p.add_argument("--approval", default="on-request",
                   choices=["untrusted", "on-request", "never"],
                   help="Khi nào Codex phải xin phép trước khi chạy lệnh.")
    p.add_argument("--model", default=os.environ.get("CODEX_HOST_MODEL"))
    p.add_argument("--translate-model", default=os.environ.get("CODEX_HOST_TRANSLATE_MODEL"),
                   help="Model cho API dịch /api/translate. Mặc định theo cấu hình Codex.")
    p.add_argument("--translate-effort", default=os.environ.get("CODEX_HOST_TRANSLATE_EFFORT", "low"),
                   help="Mức suy luận khi dịch (low nhanh, rẻ; medium/high kỹ hơn).")
    p.add_argument("--codex-bin", default=None, help="Đường dẫn codex(.exe). Mặc định tự tìm.")
    p.add_argument("--public", nargs="?", const="cloudflare", choices=PROVIDERS, default=None,
                   help="Mở ra Internet qua HTTPS tunnel: cloudflare (mặc định) hoặc tailscale (Funnel).")
    p.add_argument("--allow-unsafe-public", action="store_true",
                   help="Cho phép --public cùng danger-full-access hoặc --approval never (không khuyến nghị).")
    p.add_argument("--verbose", action="store_true", help="In cả log stderr của app-server.")
    args = p.parse_args()

    # Console Windows cũ (cp1252) không in được tiếng Việt: thay ký tự lỗi thay vì crash.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )

    workspace = Path(args.workspace).expanduser().resolve()
    if not workspace.is_dir():
        p.error(f"Workspace không tồn tại: {workspace}")

    token = args.token
    if args.public:
        unsafe = args.sandbox == "danger-full-access" or args.approval == "never"
        if unsafe and not args.allow_unsafe_public:
            p.error("--public không đi cùng danger-full-access hoặc --approval never "
                    "(thêm --allow-unsafe-public nếu thật sự muốn).")
        if token and len(token) < 24:
            p.error("Khi --public, token phải dài ít nhất 24 ký tự (bỏ --token để host tự sinh).")
        if not _is_loopback(args.host):
            p.error("Khi --public, host chỉ nghe ở 127.0.0.1; tunnel lo phần Internet. Bỏ --host.")
        token = token or secrets.token_urlsafe(32)
    elif not token and not _is_loopback(args.host):
        token = secrets.token_urlsafe(18)

    if _port_busy(args.host, args.port):
        p.exit(1, f"\n  Cổng {args.port} đang bị chiếm (có thể Codex Host khác đang chạy). "
                  f"Tắt nó đi hoặc chạy với --port khác, ví dụ --port {args.port + 1}.\n")

    settings = Settings(
        workspace=workspace,
        token=token,
        sandbox=args.sandbox,
        approval_policy=args.approval,
        model=args.model,
        codex_bin=args.codex_bin,
        translate_model=args.translate_model,
        translate_effort=args.translate_effort or None,
        trust_proxy=bool(args.public),
    )
    app = create_app(settings)

    tunnel: Tunnel | None = None
    if args.public:
        try:
            tunnel = Tunnel(args.public, args.port)
            public_url = tunnel.start().rstrip("/")
        except TunnelError as exc:
            p.exit(1, f"\n  Không mở được tunnel {args.public}: {exc}\n")
        settings.allowed_origins.add(public_url)
        url = f"{public_url}/?token={token}"
    else:
        shown_host = "127.0.0.1" if _is_loopback(args.host) else (_lan_ip() if args.host == "0.0.0.0" else args.host)
        url = f"http://{shown_host}:{args.port}/" + (f"?token={token}" if token else "")
    print(f"\n  Codex Host  →  {url}\n  Workspace   →  {workspace}\n  Sandbox     →  {args.sandbox}, duyệt lệnh: {args.approval}\n")
    if args.public:
        if args.public == "cloudflare":
            print("  Link mới có thể mất 1–3 phút mới mở được (chờ DNS của Cloudflare).")
        print("  PUBLIC: ai có đường link trên đều điều khiển được Codex trên máy này. Đừng chia sẻ token.\n")
    if args.sandbox == "danger-full-access" or args.approval == "never":
        print("  CẢNH BÁO: Codex có thể chạy lệnh mà không hỏi. Chỉ dùng trên máy/mạng tin cậy.\n")

    try:
        uvicorn.run(app, host=args.host, port=args.port, log_level="warning", ws_ping_interval=20)
    finally:
        if tunnel:
            tunnel.stop()


if __name__ == "__main__":
    main()
