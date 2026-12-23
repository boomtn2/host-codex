# Codex Host

Giao diện web để dùng Codex từ trình duyệt (máy tính hoặc điện thoại cùng mạng).
Server Python (FastAPI) chạy `codex app-server` rồi chuyển tiếp hội thoại qua WebSocket.

```
Trình duyệt ⇄ WebSocket /ws ⇄ FastAPI (Hub) ⇄ stdio JSON-RPC ⇄ codex app-server ⇄ OpenAI
```

## Yêu cầu

- Python 3.10 trở lên
- Codex CLI. Host tự tìm theo thứ tự: `--codex-bin`, biến `CODEX_BIN`, `codex` trên PATH, rồi bản đi kèm extension VS Code của OpenAI.
- Đã đăng nhập Codex (`codex login`, hoặc đã đăng nhập trong extension VS Code).

## Chạy

```powershell
.\run.ps1 --workspace D:\code\webview
```

Lần đầu, script tự tạo `.venv` và cài thư viện. Sau đó mở http://127.0.0.1:8787/.

Muốn điện thoại hoặc máy khác trong mạng LAN truy cập:

```powershell
.\run.ps1 --host 0.0.0.0 --workspace D:\code\webview
```

Host sẽ in ra một đường link có `?token=...`. Chỉ ai có token mới kết nối được. Nếu Windows Firewall hỏi, hãy cho phép Python.

### Mở ra Internet (`--public`)

```powershell
.\run.ps1 --public --workspace D:\code\webview             # Cloudflare quick tunnel (mặc định)
.\run.ps1 --public tailscale --workspace D:\code\webview   # Tailscale Funnel
```

Host vẫn chỉ nghe ở `127.0.0.1`. Tunnel HTTPS chạy như tiến trình con và đóng lại khi bạn dừng host. Host in ra link kèm `?token=...`; mở link đó từ bất kỳ đâu.

- **Cloudflare** (mặc định): không cần tài khoản. Cần `cloudflared.exe`: tải `cloudflared-windows-amd64.exe` ở https://github.com/cloudflare/cloudflared/releases/latest, đổi tên thành `cloudflared.exe`, rồi đặt cạnh `run.ps1`, hoặc vào `%LOCALAPPDATA%\cloudflared\`, hoặc vào PATH, hoặc chỉ đường dẫn bằng biến `CLOUDFLARED_BIN`. URL `*.trycloudflare.com` đổi sau mỗi lần chạy.
- **Tailscale Funnel**: cần Tailscale đã đăng nhập, bật MagicDNS, HTTPS và quyền Funnel cho tailnet. Lần đầu, Tailscale in ra link `login.tailscale.com/...` để bật. URL cố định theo tên máy.

Khi `--public`:
- Token tự sinh dài 43 ký tự. Nếu tự đặt `--token`, token phải dài ít nhất 24 ký tự.
- Một IP sai token 10 lần trong 10 phút bị khoá 15 phút (áp dụng cho cả WebSocket và `/api/translate`).
- Không cho chạy cùng `danger-full-access` hoặc `--approval never`, trừ khi thêm `--allow-unsafe-public`.

| Tham số | Mặc định | Ý nghĩa |
|---|---|---|
| `--host` | `127.0.0.1` | Địa chỉ lắng nghe |
| `--port` | `8787` | Cổng |
| `--workspace` | thư mục hiện tại | Thư mục Codex làm việc |
| `--token` | tự sinh khi không phải localhost | Mã truy cập |
| `--sandbox` | `workspace-write` | `read-only` / `workspace-write` / `danger-full-access` |
| `--approval` | `on-request` | `untrusted` (hỏi gần như mọi lệnh) / `on-request` / `never` |
| `--model` | theo cấu hình Codex | Model dùng cho thread mới |
| `--public` | tắt | Mở ra Internet qua tunnel: `cloudflare` (mặc định) hoặc `tailscale` |
| `--allow-unsafe-public` | tắt | Cho phép `--public` cùng chế độ không hỏi duyệt |
| `--verbose` | tắt | In cả log của app-server |

## Tính năng

- Nhiều cuộc trò chuyện: danh sách thread của workspace, mở lại thread cũ kèm lịch sử.
- Câu trả lời hiện dần theo thời gian thực. Lệnh shell hiện kèm output, mã thoát và thời gian chạy. Thay đổi file hiện dạng diff.
- Duyệt lệnh và sửa file ngay trên web với các lựa chọn: Cho phép, Luôn cho phép trong phiên, Từ chối, Từ chối và dừng. Yêu cầu duyệt còn treo được gửi lại khi mở lại trang.
- Trong lúc Codex đang chạy, có thể gửi thêm chỉ dẫn (`turn/steer`) hoặc bấm **Dừng** (`turn/interrupt`).
- Tự kết nối lại WebSocket. Nếu app-server bị dừng, host tự khởi động lại và nạp lại thread đang mở.
- Thông báo lỗi bằng tiếng Việt: chưa đăng nhập, mất kết nối, sai token, Codex lỗi hoặc đang thử lại.

## API dịch: `POST /api/translate`

App đọc truyện (Flutter) dùng endpoint này. Mỗi lần dịch chạy trên một thread tạm: không lưu lịch sử, sandbox chỉ đọc, và Codex không được chạy lệnh.

```
POST /api/translate
Authorization: Bearer <token>        (chỉ khi host có token)
{"text": "<yêu cầu + văn bản>", "effort"?: "low|medium|high", "model"?: "...",
 "mode"?: "comic", "images"?: ["data:image/png;base64,..."]}
```

Dịch truyện tranh: `"mode": "comic"` dùng chỉ dẫn dịch bóng thoại; `images` (tối đa 24 ảnh, mỗi ảnh ~1.5 MB,
data URL png/jpeg/webp) là ảnh cắt các khung chữ mà OCR trên điện thoại đọc kém, để Codex đọc lại.

Host trả về NDJSON, mỗi dòng một sự kiện:
- `{"t":"start"}`
- `{"t":"reset"}`: Codex bắt đầu một câu trả lời mới, bỏ phần đã nhận trước đó.
- `{"t":"delta","d":"..."}`: phần chữ mới.
- Kết thúc bằng `{"t":"done","text":"..."}` hoặc `{"t":"error","message":"..."}`.

Nếu client ngắt kết nối giữa chừng, host tự dừng lượt dịch để không tốn quota. Các tham số liên quan: `--translate-effort` (mặc định `low`, nhanh) và `--translate-model`.

## Bảo mật

Codex **chạy lệnh thật trên máy host**. Vì vậy:

- Mặc định host chỉ nghe ở `127.0.0.1`. Khi mở ra mạng LAN thì bắt buộc dùng token.
- WebSocket kiểm tra header `Origin`, để trang web lạ không điều khiển được host đang chạy trên máy bạn.
- Không mở cổng host ra Internet trực tiếp (port forward). Muốn truy cập từ xa thì dùng `--public` (tunnel HTTPS + token + khoá IP dò token). Nếu chỉ bạn dùng, an toàn hơn nữa là cài Tailscale trên điện thoại rồi dùng `tailscale serve` (chỉ máy trong tailnet thấy được).
- Ai có link chứa token là điều khiển được Codex trên máy bạn. Lộ token thì dừng host rồi chạy lại để đổi token.
- Chỉ dùng `danger-full-access` hoặc `--approval never` trên máy và mạng bạn tin cậy.

## Cấu trúc

```
codex_host/
  appserver.py   client JSON-RPC cho `codex app-server` (stdio, thread đọc riêng)
  server.py      FastAPI + Hub: định tuyến sự kiện theo thread, duyệt lệnh, tự khởi động lại
  __main__.py    tham số dòng lệnh, chạy uvicorn
  tunnel.py      mở tunnel HTTPS (Tailscale Funnel / cloudflared) cho --public
  static/index.html   giao diện web (một file, không cần build)
```

Muốn xem đầy đủ giao thức app-server của bản Codex đang cài, hãy sinh kiểu TypeScript:

```powershell
codex app-server generate-ts --out schema
```
