# Enzonic 自动续期（Discord Bot 免费档）

## Secrets 配置说明

| Secret 名称 | 是否必填 | 说明 |
| --- | --- | --- |
| `EMAIL` | ✅ 必填 | 登录和通知使用的 Email,必须填写 |
| `PASSWORD` | ⚠️ 二选一 | 登录密码。未配置 `CLERK_CLIENT` 时必填 |
| `CLERK_CLIENT` | ⚠️ 二选一 | Clerk 的 `__client` cookie 值。配置后免密码、免邮箱验证码登录（**推荐**）；失效时从浏览器重新导出 |
| `GMAIL_APP_PASSWORD` | ⚠️ 二选一 | Gmail **应用专用密码**（16 位，去掉空格）。配置后脚本用 IMAP 自动读取 Enzonic 发来的 6 位邮箱验证码，新设备登录不用人工干预；与 `CLERK_CLIENT` 可同时配置 |
| `NODE_LINK` | ❌ 可选 | 代理链接（如 vless:// vmess:// trojan:// hysteria2:// tuic:// anytls:// socks5:// ），CI 里由 `setup_proxy.sh` 起 sing-box，脚本读 `IS_PROXY` / `PROXY_SERVER` 挂代理 |
| `TG_BOT_TOKEN` | ❌ 可选 | Telegram Bot Token（用于发送通知） |
| `TG_CHAT_ID` | ❌ 可选 | Telegram Chat ID（接收通知的用户或群组 ID） |

## 新设备邮箱验证码（自动读取）

Clerk 对每台新设备都会要求 6 位邮箱验证码。GitHub Actions 每次运行都是新机器，所以配置 `GMAIL_APP_PASSWORD` 后：

1. API 路径遇到 `needs_client_trust` 时，走 `sign_ins/{id}/prepare_first_factor` → 读邮箱 → `attempt_first_factor`；
2. 若 API 路径不行，浏览器兜底登录停在 `#/client-trust` 页时，会自动轮询 Gmail（最多 60 秒）读出新验证码并填入 6 位输入框提交；
3. 读码只用 Python 标准库 `imaplib` + `email`，不需要额外依赖；日志里只写“已从 Gmail 读取到 6 位验证码”，不打印验证码、密码或邮件正文。
