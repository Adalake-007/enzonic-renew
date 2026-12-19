#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import os, re, sys, json, time, random, ctypes, secrets, subprocess, datetime, urllib.parse
import email, email.header, email.utils, html, imaplib
import requests

for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

BASE_URL = "https://panel.enzonic.com"
CLERK_URL = "https://clerk.enzonic.com"
CLERK_QS = "__clerk_api_version=2026-11-18&_clerk_js_version=6.50.1"

# ---- 瞬时网络故障自动重试 ----
# requests 的 ConnectionError 已覆盖 RemoteDisconnected / ProtocolError / ProxyError 等；
# Timeout 覆盖连接超时与读超时；ChunkedEncodingError 是响应体读到一半被掐断。
NETWORK_ERRORS = (
    requests.exceptions.ConnectionError,
    requests.exceptions.Timeout,
    requests.exceptions.ChunkedEncodingError,
)
RETRY_STATUS = (502, 503, 504)   # 网关类临时错误
MAX_RETRIES = 3                  # 最多重试 3 次（外加首次请求）
RETRY_DELAYS = (2, 4, 6)         # 第 1 / 2 / 3 次重试前等待的秒数


def _retry_delay(attempt):
    """attempt 是第几次重试（从 1 开始）。"""
    return RETRY_DELAYS[min(attempt - 1, len(RETRY_DELAYS) - 1)]


def _short_url(url):
    """日志里只保留路径，去掉查询串，并抹掉 Telegram bot token。"""
    base = str(url).split("?", 1)[0]
    return re.sub(r"/bot[^/]+/", "/bot***/", base)


def _safe_exc(exc):
    text = str(exc)
    text = re.sub(r"bot\d+:[A-Za-z0-9_\-]+", "bot***", text)
    return text[:160]


def request_with_retry(session, method, url, *, retries=MAX_RETRIES, retry_status=True,
                       timeout=40, **kwargs):
    """发送 HTTP 请求，遇到瞬时网络错误（及可选 502/503/504）自动重试。

    retries=0 表示不重试；所有重试都失败后原样抛出最后一次的异常，
    由调用方按原有逻辑处理（不改变非网络错误的报错方式）。
    """
    method = method.upper()
    attempt = 0
    while True:
        attempt += 1
        try:
            resp = session.request(method, url, timeout=timeout, **kwargs)
        except NETWORK_ERRORS as exc:
            if attempt > retries:
                raise
            delay = _retry_delay(attempt)
            log(f"⚠️ {method} {_short_url(url)} 网络异常（第 {attempt}/{retries} 次重试）: "
                f"{type(exc).__name__}: {_safe_exc(exc)}，{delay}s 后重试")
            time.sleep(delay)
            continue
        if retry_status and resp.status_code in RETRY_STATUS and attempt <= retries:
            delay = _retry_delay(attempt)
            log(f"⚠️ {method} {_short_url(url)} 返回临时错误 HTTP {resp.status_code}"
                f"（第 {attempt}/{retries} 次重试），{delay}s 后重试")
            try:
                resp.close()
            except Exception:
                pass
            time.sleep(delay)
            continue
        return resp


def _expires_changed(before, after):
    """比较续期前后的到期时间是否有实质变化（>60 秒）。"""
    if not before or not after:
        return False
    b, a = parse_dt(before), parse_dt(after)
    if b and a:
        return abs((a - b).total_seconds()) > 60
    return str(before) != str(after)

# 环境变量配置(可以直接私库在双引号里填写)
EMAIL         = os.environ.get("EMAIL") or ""           # 邮箱必填，登录和通知使用
PASSWORD      = os.environ.get("PASSWORD") or ""        # 登录密码必填
TG_CHAT_ID    = os.environ.get("TG_CHAT_ID") or ""      # TG chat id,不填写不通知，需和bot token一起填写生效
TG_BOT_TOKEN  = os.environ.get("TG_BOT_TOKEN") or ""    # TG bot token
CLERK_CLIENT  = os.environ.get("CLERK_CLIENT") or ""    # Clerk __client cookie，可选；配置后免密码免验证码
CLERK_EMAIL_CODE_API = os.environ.get("CLERK_EMAIL_CODE_API", "false").lower() == "true"  # 可选：先试 API 发码+验码（Clerk 对 client trust 不一定接受）
GMAIL_APP_PASSWORD = (os.environ.get("GMAIL_APP_PASSWORD") or "").replace(" ", "").strip()  # Gmail 应用专用密码，用于自动读取 6 位邮箱验证码
GMAIL_USER    = (os.environ.get("GMAIL_USER") or "").strip() or EMAIL  # 读验证码的 Gmail 账号，默认与 EMAIL 相同

IS_PROXY     = os.environ.get("IS_PROXY", "false").lower() == "true"
PROXY_SERVER = os.environ.get("PROXY_SERVER", "").strip() or "http://127.0.0.1:1080"
HEADLESS     = os.environ.get("HEADLESS", "false").lower() == "true"

# 调试截图目录（浏览器登录每个关键步骤都会落盘一张，CI 里作为 artifact 上传）
DEBUG_DIR    = os.environ.get("DEBUG_DIR") or "debug"

BJ_TZ = datetime.timezone(datetime.timedelta(hours=8))

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36")


def log(msg):
    print(msg, flush=True)


def mask_email(value):
    if not value:
        return "（未配置）"
    if "@" in value:
        name, domain = value.split("@", 1)
        if len(name) > 4:
            return f"{name[:2]}****{name[-2:]}@{domain}"
        return f"{name}@{domain}"
    return value[:2] + "****"


def now_bj():
    return datetime.datetime.now(BJ_TZ)


def parse_dt(value):
    if not value:
        return None
    try:
        dt = datetime.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except Exception:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt


def fmt_dt(value):
    dt = parse_dt(value)
    if not dt:
        return "（未知）"
    return dt.astimezone(BJ_TZ).strftime("%Y-%m-%d %H:%M")


# ---------------- Gmail 验证码读取 (IMAP, 仅标准库) ----------------

GMAIL_IMAP_HOST   = "imap.gmail.com"
GMAIL_IMAP_PORT   = 993
CODE_FROM_KEYWORD = "enzonic.com"   # 验证码邮件发件人包含该关键字
CODE_WAIT_SECONDS = 60              # 单次等待验证码的最长时间
CODE_POLL_SECONDS = 4               # 轮询间隔

USED_CODES = set()                  # 本次运行已用过的验证码（API 与浏览器路径共享，避免重复使用）


def utc_now():
    return datetime.datetime.now(datetime.timezone.utc)


def gmail_code_ready():
    return bool(GMAIL_USER and GMAIL_APP_PASSWORD)


def _find_email_address_id(obj, depth=0):
    """在 Clerk sign_in 对象里找 email_address_id（email_code 因子需要它）。"""
    if depth > 5:
        return ""
    if isinstance(obj, dict):
        for key, value in obj.items():
            if key == "email_address_id" and isinstance(value, str) and value:
                return value
            found = _find_email_address_id(value, depth + 1)
            if found:
                return found
    elif isinstance(obj, list):
        for item in obj:
            found = _find_email_address_id(item, depth + 1)
            if found:
                return found
    return ""


def _decode_mime_words(value):
    try:
        parts = email.header.decode_header(value or "")
    except Exception:
        return value or ""
    out = []
    for raw, enc in parts:
        if isinstance(raw, bytes):
            try:
                out.append(raw.decode(enc or "utf-8", "replace"))
            except Exception:
                out.append(raw.decode("utf-8", "replace"))
        else:
            out.append(raw)
    return "".join(out)


def _message_text(msg):
    """把主题与正文拼成纯文本，只用于提取验证码（不打印、不落盘）。"""
    chunks = []
    subject = _decode_mime_words(msg.get("Subject", ""))
    if subject:
        chunks.append(subject)
    parts = msg.walk() if msg.is_multipart() else [msg]
    for part in parts:
        ctype = part.get_content_type()
        if ctype not in ("text/plain", "text/html"):
            continue
        try:
            raw = part.get_payload(decode=True)
        except Exception:
            continue
        if not raw:
            continue
        charset = part.get_content_charset() or "utf-8"
        try:
            text = raw.decode(charset, "replace")
        except Exception:
            text = raw.decode("utf-8", "replace")
        if ctype == "text/html":
            text = re.sub(r"(?is)<(script|style).*?</\1>", " ", text)
            text = re.sub(r"(?s)<[^>]+>", " ", text)
            text = html.unescape(text)
        chunks.append(text)
    return "\n".join(chunks)


def extract_verification_code(text):
    """从邮件文本里取 6 位数字验证码（优先取“code”附近的，跳过年份类数字）。"""
    if not text:
        return ""
    for m in re.finditer(r"(?i)(?:code|passcode|验证码)[^\d]{0,40}(?<!\d)(\d{6})(?!\d)", text):
        candidate = m.group(1)
        if 1900 <= int(candidate) <= 2100:
            continue
        return candidate
    for candidate in re.findall(r"(?<!\d)(\d{6})(?!\d)", text):
        if 1900 <= int(candidate) <= 2100:
            continue
        return candidate
    return ""


def _latest_code_from_gmail(since_dt, used):
    """连一次 IMAP，返回 since_dt 之后最新的 Enzonic 验证码邮件里的 6 位码。"""
    since_date = (since_dt - datetime.timedelta(days=1)).strftime("%d-%b-%Y")
    conn = imaplib.IMAP4_SSL(GMAIL_IMAP_HOST, GMAIL_IMAP_PORT, timeout=25)
    try:
        conn.login(GMAIL_USER, GMAIL_APP_PASSWORD)
        conn.select("INBOX", readonly=True)
        typ, data = conn.search(None, "FROM", f'"{CODE_FROM_KEYWORD}"', "SINCE", since_date)
        if typ != "OK" or not data or not data[0]:
            return ""
        nums = data[0].split()[-12:]
        for num in reversed(nums):            # 序号大的更新
            try:
                typ, raw = conn.fetch(num, "(BODY.PEEK[])")
            except Exception:
                continue
            if typ != "OK" or not raw or not isinstance(raw[0], tuple):
                continue
            try:
                msg = email.message_from_bytes(raw[0][1])
            except Exception:
                continue
            date_header = msg.get("Date", "")
            if not date_header:
                continue
            try:
                sent = email.utils.parsedate_to_datetime(date_header)
            except Exception:
                continue
            if sent is None:
                continue
            if sent.tzinfo is None:
                sent = sent.replace(tzinfo=datetime.timezone.utc)
            if sent < since_dt - datetime.timedelta(seconds=180):
                continue
            code = extract_verification_code(_message_text(msg))
            if not code or code in used:
                continue
            return code
        return ""
    finally:
        try:
            conn.logout()
        except Exception:
            pass


def fetch_email_code(since_dt, used_codes=None, timeout=CODE_WAIT_SECONDS):
    """轮询 Gmail，直到读到 since_dt 之后的新验证码；失败返回空串。"""
    if not gmail_code_ready():
        log("⚠️ 未配置 GMAIL_APP_PASSWORD，无法自动读取邮箱验证码")
        return ""
    used = set(c for c in (used_codes or set()) if c)
    deadline = time.time() + timeout
    attempt = 0
    while True:
        attempt += 1
        code = ""
        try:
            code = _latest_code_from_gmail(since_dt, used)
        except Exception as exc:
            log(f"⚠️ 读取 Gmail 失败（第 {attempt} 次轮询）: {type(exc).__name__}: {str(exc)[:120]}")
        if code:
            log(f"✅ 已从 Gmail 读取到 6 位验证码（第 {attempt} 次轮询）")
            return code
        remain = deadline - time.time()
        if remain <= 0:
            break
        time.sleep(min(CODE_POLL_SECONDS, remain))
    log(f"❌ {int(timeout)} 秒内未收到新的 Enzonic 验证码邮件")
    return ""


def fmt_left(seconds):
    try:
        seconds = int(seconds)
    except Exception:
        return "（未知）"
    if seconds <= 0:
        return "已到期"
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    minutes = rest // 60
    if days:
        return f"{days}天{hours}小时"
    if hours:
        return f"{hours}小时{minutes}分"
    return f"{max(1, minutes)}分"


def send_telegram(message):
    if not TG_BOT_TOKEN or not TG_CHAT_ID:
        log("⚠️ Telegram 未配置，跳过通知")
        return
    url = f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendMessage"
    try:
        # 只在没拿到响应（连接类异常）时重试，不对 HTTP 状态重试，避免重复发多条
        request_with_retry(requests, "POST", url, retries=MAX_RETRIES, retry_status=False, timeout=15, json={
            "chat_id": TG_CHAT_ID,
            "text": message,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        })
        log("✅ Telegram 通知已发送")
    except Exception as exc:
        log(f"❌ Telegram 发送失败: {type(exc).__name__}: {_safe_exc(exc)}")


def report(title, blocks):
    lines = ["🎰 <b>Enzonic 续期报告</b>", f"📧 账号: <code>{mask_email(EMAIL)}</code>", ""]
    lines.extend(blocks)
    lines.append("")
    lines.append(f"⏱ 执行时间: {now_bj().strftime('%Y-%m-%d %H:%M:%S')}")
    text = "\n".join(lines)
    log("---------- 报告 ----------")
    log(text)
    log("--------------------------")
    send_telegram(text)


def current_ip():
    proxies = {"http": PROXY_SERVER, "https": PROXY_SERVER} if IS_PROXY else None
    resp = request_with_retry(requests, "GET", "https://api.ipify.org", retries=2, timeout=15, proxies=proxies)
    return resp.text.strip()


class PanelError(Exception):
    def __init__(self, message, status=None, payload=None):
        super().__init__(message)
        self.status = status
        self.payload = payload or {}


class Panel:
    def __init__(self):
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": UA,
            "Accept": "application/json",
            "X-Requested-With": "XMLHttpRequest",
            "Origin": BASE_URL,
            "Referer": f"{BASE_URL}/",
        })
        if IS_PROXY:
            self.session.proxies = {"http": PROXY_SERVER, "https": PROXY_SERVER}

    def _sync_xsrf(self):
        token = self.session.cookies.get("XSRF-TOKEN")
        if token:
            self.session.headers["X-XSRF-TOKEN"] = urllib.parse.unquote(token)
        else:
            self.session.headers.pop("X-XSRF-TOKEN", None)

    def request(self, method, path, retry=None, **kwargs):
        """发面板 API 请求。GET 默认自动重试瞬时故障；POST 默认不重试，
        只有确认幂等的 POST（登录换取会话等）才传 retry=True，续期 POST 走 renew_with_retry。"""
        method = method.upper()
        if retry is None:
            retry = method in ("GET", "HEAD", "OPTIONS")
        self._sync_xsrf()
        url = path if path.startswith("http") else BASE_URL + path
        resp = request_with_retry(
            self.session, method, url,
            retries=MAX_RETRIES if retry else 0,
            retry_status=bool(retry),
            timeout=kwargs.pop("timeout", 40),
            **kwargs,
        )
        self._sync_xsrf()
        return resp

    def get(self, path, **kwargs):
        return self.request("GET", path, **kwargs)

    def post(self, path, json_body=None, retry=None, **kwargs):
        return self.request("POST", path, retry=retry, json=json_body, **kwargs)

    def apply_cookies(self, cookies):
        count = 0
        for item in cookies or []:
            if not isinstance(item, dict) or not item.get("name"):
                continue
            domain = (item.get("domain") or "panel.enzonic.com").lstrip(".")
            self.session.cookies.set(item["name"], item.get("value", ""), domain=domain, path=item.get("path") or "/")
            count += 1
        log(f"🍪 已导入浏览器 cookie {count} 个")
        return count > 0

    def check_session(self):
        try:
            resp = self.get("/api/client?page=1&type=all")
        except Exception as exc:
            log(f"⚠️ 会话检查失败: {exc}")
            return False
        if resp.status_code != 200:
            log(f"ℹ️ 会话检查: HTTP {resp.status_code}")
            return False
        try:
            data = resp.json()
        except Exception:
            return False
        return isinstance(data, dict) and data.get("object") == "list"

    def login_clerk(self):
        if CLERK_CLIENT:
            if self.login_clerk_client():
                return True
            log("⚠️ 客户端凭证登录失败，回退账号密码登录")
        return self.login_clerk_password()

    def login_clerk_client(self):
        log("🔐 使用 Clerk 客户端凭证登录")
        clerk = self._clerk_session()
        clerk.cookies.set("__client", CLERK_CLIENT, domain="clerk.enzonic.com", path="/")

        try:
            resp = self._clerk_request(clerk, "GET", f"{CLERK_URL}/v1/client?{CLERK_QS}")
        except Exception as exc:
            log(f"❌ 读取 Clerk client 异常: {exc}")
            return False
        try:
            client = (resp.json() or {}).get("response") or {}
        except Exception:
            log(f"❌ 读取 Clerk client 返回非 JSON (HTTP {resp.status_code}): {resp.text[:160]}")
            return False

        if resp.status_code >= 400 or client.get("object") != "client":
            log(f"❌ Clerk 客户端凭证无效 (HTTP {resp.status_code})")
            return False

        sessions = client.get("sessions") or []
        active = [item for item in sessions if item.get("status") == "active"]
        sid = client.get("last_active_session_id") or ""
        if sid and not any(item.get("id") == sid for item in active):
            sid = ""
        if not sid:
            sid = active[0].get("id") if active else ""
        if not sid:
            log("❌ Clerk 客户端下没有活跃会话，凭证已失效，请重新导出 __client")
            return False

        session = next((item for item in active if item.get("id") == sid), {})
        user = session.get("user") or {}
        log(f"✅ 复用 Clerk 会话 {sid[:14]}...")

        token = self._clerk_token(clerk, sid)
        if not token:
            return False
        return self._clerk_exchange(sid, user, token)

    def login_clerk_password(self):
        log("🔐 使用 Clerk 账号密码登录")
        clerk = self._clerk_session()

        try:
            resp = self._clerk_request(
                clerk, "POST",
                f"{CLERK_URL}/v1/client/sign_ins?{CLERK_QS}",
                data={"identifier": EMAIL, "password": PASSWORD},
            )
        except Exception as exc:
            log(f"❌ Clerk 校验请求异常: {exc}")
            return False

        try:
            data = resp.json()
        except Exception:
            log(f"❌ Clerk 校验返回非 JSON (HTTP {resp.status_code}): {resp.text[:160]}")
            return False

        attempt = data.get("response") or {}
        status = attempt.get("status")
        sid = attempt.get("created_session_id")
        if resp.status_code >= 400 or status != "complete" or not sid:
            detail = attempt.get("status") or data.get("errors") or data.get("message") or ""
            log(f"❌ Clerk 校验失败 (HTTP {resp.status_code}, status={status}): {str(detail)[:160]}")
            if status in ("needs_client_trust", "needs_second_factor"):
                log("ℹ️ 当前设备未受信任，Clerk 要求邮箱验证码")
                if CLERK_EMAIL_CODE_API and self._clerk_email_code(clerk, attempt):
                    return True
            if status in ("needs_client_trust", "needs_second_factor", "needs_new_password"):
                log("ℹ️ 将回退到浏览器登录完成邮箱验证码")
            return False
        log("✅ 密码校验通过")
        return self._clerk_complete(clerk, sid)

    def _clerk_complete(self, clerk, sid):
        """激活会话 → 换 token → 向面板换登录态。"""
        user = {}
        try:
            touch = self._clerk_request(
                clerk, "POST",
                f"{CLERK_URL}/v1/client/sessions/{sid}/touch?{CLERK_QS}",
                data={"active_organization_id": "", "intent": "select_session"},
            )
            user = (touch.json().get("response") or {}).get("user") or {}
        except Exception as exc:
            log(f"⚠️ Clerk 会话激活异常: {exc}")

        token = self._clerk_token(clerk, sid)
        if not token:
            return False
        return self._clerk_exchange(sid, user, token)

    def _clerk_email_code(self, clerk, sign_in):
        """API 路径：对 needs_client_trust 的 sign-in 走 email_code 因子，从 Gmail 读码提交。"""
        sign_in = sign_in or {}
        sign_in_id = sign_in.get("id") or ""
        if not sign_in_id:
            log("⚠️ Clerk 未返回 sign_in id，无法自动提交邮箱验证码")
            return False
        if not gmail_code_ready():
            log("ℹ️ 未配置 GMAIL_APP_PASSWORD，无法自动读取邮箱验证码（可配 CLERK_CLIENT 或应用专用密码）")
            return False

        since = utc_now()
        log("📨 请求 Clerk 发送邮箱验证码")
        payload = {"strategy": "email_code"}
        email_address_id = _find_email_address_id(sign_in)
        if email_address_id:
            payload["email_address_id"] = email_address_id
        prepared = None
        try:
            resp = self._clerk_request(
                clerk, "POST",
                f"{CLERK_URL}/v1/client/sign_ins/{sign_in_id}/prepare_first_factor?{CLERK_QS}",
                data=payload,
            )
            note = ""
            try:
                body = resp.json()
                note = str(body.get("errors") or body.get("message") or "")[:160]
            except Exception:
                pass
            prepared = resp.status_code < 400
            log(f"ℹ️ prepare_first_factor(email_code): HTTP {resp.status_code}"
                + (f" {note}" if note else ""))
        except Exception as exc:
            log(f"⚠️ prepare_first_factor 异常: {type(exc).__name__}: {str(exc)[:120]}")

        if prepared is False:
            log("ℹ️ Clerk 没接受 API 发码请求（未发邮件），直接走浏览器登录")
            return False

        code = fetch_email_code(since)
        if not code:
            return False
        USED_CODES.add(code)

        try:
            resp = self._clerk_request(
                clerk, "POST",
                f"{CLERK_URL}/v1/client/sign_ins/{sign_in_id}/attempt_first_factor?{CLERK_QS}",
                data={"strategy": "email_code", "code": code},
            )
            body = resp.json()
        except Exception as exc:
            log(f"⚠️ attempt_first_factor 异常: {type(exc).__name__}: {str(exc)[:120]}")
            return False

        verified = body.get("response") or {}
        new_status = verified.get("status")
        new_sid = verified.get("created_session_id")
        if resp.status_code >= 400 or new_status != "complete" or not new_sid:
            log(f"❌ 邮箱验证码校验未通过 (HTTP {resp.status_code}, status={new_status})")
            return False
        log("✅ 邮箱验证码校验通过")
        return self._clerk_complete(clerk, new_sid)

    def _clerk_session(self):
        clerk = requests.Session()
        clerk.headers.update({
            "User-Agent": UA,
            "Accept": "application/json",
            "Origin": BASE_URL,
            "Referer": f"{BASE_URL}/",
        })
        if IS_PROXY:
            clerk.proxies = {"http": PROXY_SERVER, "https": PROXY_SERVER}
        return clerk

    def _clerk_request(self, clerk, method, url, retry=True, **kwargs):
        """Clerk 的请求也走瞬时网络错误重试（登录相关 POST 均可安全重发）。"""
        return request_with_retry(
            clerk, method, url,
            retries=MAX_RETRIES if retry else 0,
            retry_status=bool(retry),
            timeout=kwargs.pop("timeout", 40),
            **kwargs,
        )

    def _clerk_token(self, clerk, sid):
        token = ""
        for url in (f"{CLERK_URL}/v1/client/sessions/{sid}/tokens?{CLERK_QS}",
                    f"{CLERK_URL}/v1/client/sessions/{sid}/tokens"):
            try:
                resp = self._clerk_request(clerk, "POST", url, data={})
                body = resp.json() if resp.content else {}
            except Exception as exc:
                log(f"⚠️ 获取 Clerk token 异常: {exc}")
                continue
            token = body.get("jwt") or (body.get("response") or {}).get("jwt") or ""
            if token:
                break
        if not token:
            log("❌ 未能获取 Clerk session token")
            return ""
        log("🎫 获取 Clerk token 成功")
        return token

    def _clerk_exchange(self, sid, user, token):
        payload = {
            "userId": user.get("id") or "",
            "sessionId": sid,
            "email": EMAIL,
            "firstName": user.get("first_name") or "",
            "lastName": user.get("last_name") or "",
            "username": user.get("username") or "",
            "token": token,
        }
        try:
            self.get("/sanctum/csrf-cookie")
            resp = self.post(
                "/auth/clerk", payload, retry=True,
                headers={"X-Device-Fingerprint": "fp_" + secrets.token_hex(16)},
            )
        except Exception as exc:
            log(f"❌ /auth/clerk 请求异常: {exc}")
            return False

        try:
            body = resp.json()
        except Exception:
            log(f"❌ /auth/clerk 返回非 JSON (HTTP {resp.status_code}): {resp.text[:160]}")
            return False

        ok = bool(body.get("complete") or (body.get("data") or {}).get("complete"))
        if resp.status_code >= 400 or not ok:
            detail = body.get("message") or body.get("error") or body.get("errors") or ""
            log(f"❌ /auth/clerk 换取会话失败 (HTTP {resp.status_code}): {str(detail)[:160]}")
            return False
        log("✅ Clerk 登录成功")
        return True

    def login_classic(self):
        log("🔐 使用面板账号密码登录")
        try:
            self.get("/sanctum/csrf-cookie")
            resp = self.post("/auth/login", {"user": EMAIL, "password": PASSWORD}, retry=True)
        except Exception as exc:
            log(f"❌ 登录请求异常: {exc}")
            return False
        try:
            data = resp.json()
        except Exception:
            log(f"❌ 登录返回非 JSON (HTTP {resp.status_code}): {resp.text[:200]}")
            return False
        if resp.status_code >= 400:
            detail = ""
            errors = data.get("errors") if isinstance(data, dict) else None
            if isinstance(errors, list) and errors:
                detail = errors[0].get("detail") or errors[0].get("code") or ""
            detail = detail or (data.get("error") or data.get("message") or "")
            log(f"❌ 账号密码登录失败 (HTTP {resp.status_code}): {detail}")
            return False
        complete = data.get("complete", data.get("data", {}).get("complete")) if isinstance(data, dict) else False
        if not complete:
            log("⚠️ 登录未完成，可能需要 2FA 或改用 Clerk 登录")
            return False
        log("✅ 账号密码登录成功")
        return True

    def servers(self):
        items, page = [], 1
        while page <= 20:
            resp = self.get(f"/api/client?page={page}&type=all")
            if resp.status_code != 200:
                raise PanelError(f"获取服务器列表失败 HTTP {resp.status_code}", resp.status_code)
            data = resp.json()
            batch = data.get("data") or []
            items.extend(batch)
            meta = (data.get("meta") or {}).get("pagination") or {}
            total_pages = int(meta.get("total_pages") or 1)
            if page >= total_pages or not batch:
                break
            page += 1
        return [item.get("attributes", {}) for item in items]

    def bot_status(self, uuid):
        resp = self.get(f"/api/client/servers/{uuid}/bot")
        if resp.status_code == 404:
            return None
        if resp.status_code != 200:
            raise PanelError(f"读取续期状态失败 HTTP {resp.status_code}", resp.status_code)
        data = resp.json()
        return data if isinstance(data, dict) and data.get("object") == "discord_bot_status" else None

    def renew(self, uuid, token):
        # 续期是写操作，不在这里无条件重试；先由 renew_with_retry 确认上一次未生效再重发
        resp = self.post(f"/api/client/servers/{uuid}/bot/renew", {"token": token}, retry=False)
        try:
            data = resp.json()
        except Exception:
            data = {}
        if resp.status_code >= 400:
            raise PanelError(
                (data or {}).get("error") or (data or {}).get("message") or f"HTTP {resp.status_code}",
                resp.status_code,
                data if isinstance(data, dict) else {},
            )
        return data if isinstance(data, dict) else {}

    def renew_with_retry(self, uuid, token, before_expires=None):
        """提交续期（POST，非幂等）。遇到瞬时网络错误或 502/503/504 时，
        先等几秒再查一次服务器状态：上一次请求已经生效就直接当作成功返回，不再重复提交；
        确认没生效才重试。最多重试 MAX_RETRIES 次，退避 RETRY_DELAYS。"""
        for attempt in range(1, MAX_RETRIES + 2):
            try:
                return self.renew(uuid, token)
            except PanelError as exc:
                if exc.status not in RETRY_STATUS or attempt > MAX_RETRIES:
                    raise
                problem = f"HTTP {exc.status}: {str(exc)[:120]}"
            except NETWORK_ERRORS as exc:
                if attempt > MAX_RETRIES:
                    raise
                problem = f"{type(exc).__name__}: {_safe_exc(exc)}"
            delay = _retry_delay(attempt)
            log(f"⚠️ 提交续期请求遇到瞬时故障（第 {attempt}/{MAX_RETRIES} 次重试），"
                f"{delay}s 后先确认状态: {problem}")
            time.sleep(delay)
            fresh = None
            try:
                fresh = self.bot_status(uuid)
            except Exception as exc:
                log(f"⚠️ 重试前查询续期状态失败: {type(exc).__name__}: {str(exc)[:120]}")
            renewal = (fresh or {}).get("renewal") or {}
            new_expires = renewal.get("expires_at")
            if fresh is not None and _expires_changed(before_expires, new_expires) and not renewal.get("can_renew"):
                log(f"✅ 续期状态已更新（{fmt_dt(before_expires)} → {fmt_dt(new_expires)}），"
                    "上一次请求其实已生效，不再重复提交")
                return {
                    "expires_at": new_expires,
                    "next_renew_at": renewal.get("next_renew_at"),
                    "_confirmed_after_retry": True,
                }
            log("ℹ️ 续期尚未生效，重新提交续期请求")
        raise PanelError("续期重试次数已用尽", None)


# ---------------- 浏览器兜底登录 (Clerk) ----------------

TURNSTILE_TOKEN_JS = """
try { if (window.turnstile && window.turnstile.getResponse) {
        var t = window.turnstile.getResponse(); if (t) return t; } } catch (e) {}
var el = document.querySelector('input[name="cf-turnstile-response"]');
return el ? (el.value || '') : '';
"""

TURNSTILE_EXISTS_JS = """
return document.querySelector(
    'input[name="cf-turnstile-response"], iframe[src*="challenges.cloudflare.com"], .cf-turnstile'
) !== null;
"""

TS_COORDS_JS = """
function findWidget(root) {
    var els = root.querySelectorAll(
        'iframe[src*="challenges.cloudflare.com"], .cf-turnstile, [id*="cf-chl"]');
    for (var i = 0; i < els.length; i++) {
        var r = els[i].getBoundingClientRect();
        if (r.width > 50 && r.height > 20) return els[i];
    }
    var all = root.querySelectorAll('*');
    for (var j = 0; j < all.length; j++) {
        if (all[j].shadowRoot) {
            var f = findWidget(all[j].shadowRoot);
            if (f) return f;
        }
    }
    return null;
}
function boxFromTokenInput() {
    var el = document.querySelector('input[name="cf-turnstile-response"]');
    var cur = el ? el.parentElement : null;
    for (var k = 0; k < 6 && cur; k++) {
        var r = cur.getBoundingClientRect();
        if (r.width > 100 && r.width < 600 && r.height > 30 && r.height < 140) return cur;
        cur = cur.parentElement;
    }
    return null;
}
var hit = findWidget(document) || boxFromTokenInput();
if (!hit) return null;
var hr = hit.getBoundingClientRect();
return {cx: Math.round(hr.x + 30), cy: Math.round(hr.y + hr.height / 2)};
"""


def js(sb, script, default=None, errors=None):
    try:
        result = sb.execute_script(script)
        return default if result is None else result
    except Exception as exc:
        if errors is not None:
            errors.append(f"execute_script: {type(exc).__name__}: {exc}")
        try:
            result = sb.cdp.evaluate("(function(){ " + script + " })()")
            return default if result is None else result
        except Exception as exc2:
            if errors is not None:
                errors.append(f"cdp.evaluate: {type(exc2).__name__}: {exc2}")
            return default


def turnstile_token(sb):
    token = js(sb, TURNSTILE_TOKEN_JS, "")
    return token if isinstance(token, str) else ""


def wait_turnstile_present(sb, timeout=10):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if js(sb, TURNSTILE_EXISTS_JS, False):
            return True
        time.sleep(1)
    return False


def shot(sb, tag):
    """保存调试截图；失败不影响主流程。"""
    try:
        os.makedirs(DEBUG_DIR, exist_ok=True)
        path = os.path.abspath(os.path.join(DEBUG_DIR, f"{tag}.png"))
        sb.driver.save_screenshot(path)
        log(f"📸 {tag}")
        return path
    except Exception as exc:
        log(f"⚠️ 截图失败({tag}): {type(exc).__name__}: {str(exc)[:120]}")
        return ""


def _activate_window():
    if os.name == "nt":
        return
    for cls in ["chrome", "chromium", "Chromium", "Chrome", "google-chrome"]:
        try:
            result = subprocess.run(["xdotool", "search", "--onlyvisible", "--class", cls],
                                    capture_output=True, text=True, timeout=3)
            wids = [w for w in result.stdout.strip().split("\n") if w.strip()]
            if wids:
                subprocess.run(["xdotool", "windowactivate", "--sync", wids[0]], timeout=3,
                               stderr=subprocess.DEVNULL)
                time.sleep(0.2)
                return
        except Exception:
            pass
    try:
        subprocess.run(["xdotool", "getactivewindow", "windowactivate"], timeout=3,
                       stderr=subprocess.DEVNULL)
    except Exception:
        pass


def _windows_mouse_click(x, y):
    try:
        user32 = ctypes.windll.user32
        user32.SetCursorPos(int(x), int(y))
        time.sleep(0.08)
        user32.mouse_event(0x0002, 0, 0, 0, 0)
        time.sleep(0.03)
        user32.mouse_event(0x0004, 0, 0, 0, 0)
    except Exception:
        pass


def _xdotool_click(x, y):
    if os.name == "nt":
        _windows_mouse_click(x, y)
        return
    _activate_window()
    try:
        subprocess.run(["xdotool", "mousemove", "--sync", str(x), str(y)], timeout=3,
                       stderr=subprocess.DEVNULL)
        time.sleep(0.15)
        subprocess.run(["xdotool", "click", "1"], timeout=2, stderr=subprocess.DEVNULL)
    except Exception:
        os.system(f"xdotool mousemove {x} {y} click 1 2>/dev/null")


def click_turnstile(sb):
    coords = None
    deadline = time.time() + 8
    while time.time() < deadline:
        coords = js(sb, TS_COORDS_JS)
        if coords:
            break
        time.sleep(1)
    if coords:
        try:
            wi = js(sb, "return '' + (window.screenX || 0) + '|' + (window.screenY || 0) + '|' +"
                        " window.outerHeight + '|' + window.innerHeight;", "")
            parts = str(wi).split("|")
            sx, sy = int(parts[0] or 0), int(parts[1] or 0)
            bar = int(parts[2] or 800) - int(parts[3] or 768)
            ax, ay = int(coords["cx"]) + sx, int(coords["cy"]) + sy + bar
            log(f"🖱️ 底层点击 Turnstile ({ax}, {ay})")
            _xdotool_click(ax, ay)
            time.sleep(3)
            return True
        except Exception as exc:
            log(f"⚠️ 底层点击失败: {exc}")
    try:
        if hasattr(sb, "cdp") and hasattr(sb.cdp, "click_captcha"):
            log("🖱️ 兜底调用 cdp.click_captcha")
            sb.cdp.click_captcha()
            return True
    except Exception as exc:
        log(f"⚠️ click_captcha 出错: {exc}")
    return False


def solve_turnstile(sb, timeout=90, first_wait=8):
    if turnstile_token(sb):
        return True
    deadline = time.time() + timeout
    next_click = time.time() + first_wait
    clicks = 0
    while time.time() < deadline:
        if turnstile_token(sb):
            log("✅ Turnstile 已通过")
            return True
        if time.time() >= next_click:
            clicks += 1
            log(f"🖱️ 第 {clicks} 次点击 Turnstile")
            click_turnstile(sb)
            next_click = time.time() + 10 + random.uniform(0, 3)
        time.sleep(2)
    return bool(turnstile_token(sb))


FILL_PASS_JS = """
var el = document.querySelector('#password-field');
if (!el) return false;
var setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value').set;
setter.call(el, arguments[0]);
el.dispatchEvent(new Event('input', {bubbles: true}));
el.dispatchEvent(new Event('change', {bubbles: true}));
el.focus();
return el.value.length;
"""

BLUR_IDENTIFIER_JS = """
var el = document.querySelector('#identifier-field');
if (!el) return false;
el.blur();
return true;
"""

CLICK_CONTINUE_JS = """
var bs = document.querySelectorAll('button');
for (var i = 0; i < bs.length; i++) {
    var t = (bs[i].innerText || '').replace(/\\s+/g, ' ').trim();
    if (t === 'Continue') { bs[i].click(); return true; }
}
return false;
"""


# ---- Clerk 新设备邮箱验证码页 (#/client-trust) ----

CODE_PAGE_JS = """
try {
    var txt = (document.body && document.body.innerText) || '';
    if (/Check your email|verification code|Enter the code|验证码/i.test(txt)) return true;
    if (document.querySelector('input[autocomplete="one-time-code"]')) return true;
    var boxes = document.querySelectorAll('input[maxlength="1"]');
    if (boxes.length >= 4) return true;
    return false;
} catch (e) { return false; }
"""

FILL_CODE_JS_TMPL = """
var code = "__CODE__";
var setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value').set;
function fire(el, v) {
    setter.call(el, v);
    el.dispatchEvent(new Event('input', {bubbles: true}));
    el.dispatchEvent(new Event('change', {bubbles: true}));
}
var boxes = Array.prototype.filter.call(document.querySelectorAll('input'), function (el) {
    return el.type !== 'hidden' && el.type !== 'checkbox' && el.type !== 'radio'
        && el.maxLength === 1 && !el.disabled && !el.readOnly && el.offsetParent !== null;
});
if (boxes.length >= code.length) {
    for (var i = 0; i < code.length; i++) {
        boxes[i].focus();
        fire(boxes[i], code.charAt(i));
    }
    boxes[code.length - 1].blur();
    return boxes.length;
}
var single = document.querySelector('input[autocomplete="one-time-code"], input[inputmode="numeric"][maxlength="6"], input[name*="code" i]');
if (single) {
    single.focus();
    fire(single, code);
    single.blur();
    return 1;
}
return 0;
"""

CODE_FILLED_JS = """
var boxes = Array.prototype.filter.call(document.querySelectorAll('input'), function (el) {
    return el.type !== 'hidden' && el.maxLength === 1 && el.offsetParent !== null;
});
if (boxes.length) {
    var n = 0;
    for (var i = 0; i < boxes.length; i++) { if (boxes[i].value) n++; }
    return n;
}
var one = document.querySelector('input[autocomplete="one-time-code"], input[inputmode="numeric"][maxlength="6"]');
return one ? (one.value || '').length : 0;
"""

CLICK_CODE_CONTINUE_JS = """
var bs = document.querySelectorAll('button, [role="button"], input[type="submit"]');
for (var i = 0; i < bs.length; i++) {
    var t = (bs[i].innerText || bs[i].value || '').replace(/\\s+/g, ' ').trim();
    if (/^Continue/i.test(t) && !bs[i].disabled) { bs[i].click(); return true; }
}
return false;
"""

CLICK_RESEND_JS = """
var els = document.querySelectorAll('button, a, [role="button"]');
for (var i = 0; i < els.length; i++) {
    var t = (els[i].innerText || '').replace(/\\s+/g, ' ').trim();
    if (/Resend|重新发送/i.test(t) && !els[i].disabled) {
        try { els[i].click(); return true; } catch (e) {}
    }
}
return false;
"""


def fill_verification_code(sb, code):
    """把 6 位验证码填进 Clerk 的分段输入框；先 JS，失败再用键盘。"""
    filled = js(sb, FILL_CODE_JS_TMPL.replace("__CODE__", code), 0)
    if filled:
        log(f"⌨️ 验证码已填入（JS，{filled} 个输入框）")
    sb.sleep(0.6)
    if not js(sb, CODE_FILLED_JS, 0):
        log("⚠️ JS 填码未生效，改用键盘输入")
        try:
            boxes = sb.find_elements('input[maxlength="1"]') or []
            if boxes:
                boxes[0].click()
                for ch in code:
                    sb.driver.switch_to.active_element.send_keys(ch)
                    time.sleep(0.08)
            else:
                sb.type('input[autocomplete="one-time-code"]', code)
        except Exception as exc:
            log(f"⚠️ 键盘输入验证码失败: {type(exc).__name__}: {str(exc)[:120]}")
        sb.sleep(0.6)
    # 有的情况下 Clerk 不会自动提交，手动点 Continue
    if js(sb, CODE_FILLED_JS, 0) and js(sb, CODE_PAGE_JS, False):
        sb.sleep(1.5)
        if js(sb, CODE_PAGE_JS, False):
            if not js(sb, CLICK_CODE_CONTINUE_JS, False):
                log("ℹ️ 未找到 Continue 按钮，等 Clerk 自动提交")
    return bool(js(sb, CODE_FILLED_JS, 0))


def handle_client_trust(sb, since):
    """停在「Check your email」页时：从 Gmail 读验证码并提交。返回 True 表示已提交并离开该页。"""
    if not gmail_code_ready():
        log("ℹ️ 新设备验证页：未配置 GMAIL_APP_PASSWORD，无法自动读取验证码")
        return False
    used = set(USED_CODES)
    for attempt in range(1, 3):
        if attempt > 1:
            log("🔁 没读到验证码，点 Resend 再要一封")
            if not js(sb, CLICK_RESEND_JS, False):
                log("⚠️ 没找到 Resend 按钮")
                return False
            sb.sleep(3)
            since = utc_now()
        code = fetch_email_code(since, used_codes=used, timeout=45 if attempt == 1 else 50)
        if not code:
            continue
        used.add(code)
        USED_CODES.add(code)
        fill_verification_code(sb, code)
        shot(sb, f"07-code-{attempt}")
        deadline = time.time() + 45
        while time.time() < deadline:
            sb.sleep(2)
            if not js(sb, CODE_PAGE_JS, False):
                log("✅ 验证码已提交，页面已跳转")
                return True
            if wait_turnstile_present(sb, timeout=1):
                solve_turnstile(sb, timeout=30)
        log(f"⚠️ 第 {attempt} 次提交验证码后仍在验证页")
    return False


def browser_login():
    from seleniumbase import SB

    log("🚀 启动浏览器...")
    kwargs = {"uc": True, "headless": HEADLESS, "locale_code": "en-US"}
    if IS_PROXY:
        kwargs["proxy"] = PROXY_SERVER

    with SB(**kwargs) as sb:
        try:
            log(f"🌐 访问 {BASE_URL}/auth/login")
            sb.open(f"{BASE_URL}/auth/login")
            sb.wait_for_ready_state_complete()
            sb.sleep(4)
            shot(sb, "01-login")

            if sb.is_element_present("#identifier-field"):
                log("📧 填写邮箱...")
                sb.type("#identifier-field", EMAIL)
                sb.sleep(1)
                shot(sb, "02-email")
                js(sb, BLUR_IDENTIFIER_JS, False)
                deadline = time.time() + 10
                while time.time() < deadline and not sb.is_element_present("#password-field"):
                    sb.sleep(1)
                if sb.is_element_present("#password-field"):
                    log("🔑 填写密码...")
                    shot(sb, "03-before-password")
                    if sb.is_element_visible("#password-field"):
                        sb.type("#password-field", PASSWORD)
                    else:
                        log("⚠️ 密码框不可见，改用 JS 注入")
                        try:
                            filled = sb.execute_script(FILL_PASS_JS, PASSWORD)
                            log(f"🖊️ JS 注入密码 {filled} 字符")
                        except Exception as exc:
                            log(f"⚠️ JS 注入密码失败: {exc}")
                    sb.sleep(1)
                    shot(sb, "03-password")
                else:
                    shot(sb, "03-no-password-field")
                sb.sleep(1)
                if wait_turnstile_present(sb, timeout=6):
                    if not solve_turnstile(sb):
                        log("⚠️ Turnstile 未通过，继续尝试提交")
                if not js(sb, CLICK_CONTINUE_JS, False):
                    try:
                        sb.click('button[type="submit"]', timeout=8)
                    except Exception:
                        sb.click('button:contains("Continue")', timeout=8)
                shot(sb, "04-submit")
            else:
                log("↪️ 切换到面板账号密码表单")
                sb.click('button:contains("panel username")', timeout=8)
                sb.sleep(2)
                shot(sb, "01-classic-form")
                sb.type("#user", EMAIL)
                sb.type("#password", PASSWORD)
                sb.click('button:contains("Sign in")', timeout=8)
                shot(sb, "04-classic-submit")

            login_started = utc_now()
            wait_seconds = 300 if gmail_code_ready() else 120
            deadline = time.time() + wait_seconds
            next_shot = time.time() + 15
            shots = 0
            code_handled = False
            while time.time() < deadline:
                if wait_turnstile_present(sb, timeout=2):
                    solve_turnstile(sb, timeout=45)
                url = sb.get_current_url() or ""
                if "panel.enzonic.com" in url and not any(
                        part in url for part in ("/auth/", "/sso-callback", "/client-trust")):
                    break
                if not code_handled and js(sb, CODE_PAGE_JS, False):
                    shot(sb, "06-client-trust")
                    if handle_client_trust(sb, login_started):
                        code_handled = True
                        continue
                    log("❌ 未能完成新设备邮箱验证码，停止等待")
                    break
                if sb.is_element_present("text:Invalid") or sb.is_element_present("text:incorrect"):
                    break
                if shots < 6 and time.time() >= next_shot:
                    shots += 1
                    shot(sb, f"05-wait-{shots}")
                    next_shot = time.time() + 15
                sb.sleep(3)

            sb.sleep(3)
            shot(sb, "08-final")
            cookies = sb.driver.get_cookies() or []
            log(f"🍪 浏览器登录结束，URL: {sb.get_current_url()}")
            return cookies
        except Exception as exc:
            log(f"❌ 浏览器登录异常: {type(exc).__name__}: {str(exc)[:200]}")
            shot(sb, "99-error")
            return []


# ---------------- 主流程 ----------------

def renew_one(panel, server):
    uuid = server.get("uuid")
    name = server.get("name") or server.get("identifier") or uuid
    ident = server.get("identifier") or (uuid or "")[:8]
    lines = [f"🖥 <b>{name}</b> <code>{ident}</code>"]

    status = panel.bot_status(uuid)
    if status is None:
        lines.append("ℹ️ 状态: 非免费应用，跳过")
        return lines, False

    renewal = status.get("renewal") or {}
    state = renewal.get("state")
    before = renewal.get("expires_at")

    if state == "exempt":
        log(f"♾ {name}: 免签，无需续期")
        lines.append("♾ 状态: 免签（Always On），无需续期")
        lines.append(f"⏱ 到期时间: {fmt_dt(before)}")
        return lines, False

    if not renewal.get("can_renew"):
        log(f"⏳ {name}: 冷却中，下次 {fmt_dt(renewal.get('next_renew_at'))}")
        lines.append("⏳ 状态: 冷却中，未到续期时间")
        lines.append(f"⏱ 到期时间: {fmt_dt(before)}")
        lines.append(f"🔁 下次可续期: {fmt_dt(renewal.get('next_renew_at'))}")
        return lines, False

    token = renewal.get("renew_token")
    if not token:
        for _ in range(3):
            time.sleep(3)
            status = panel.bot_status(uuid) or {}
            renewal = status.get("renewal") or {}
            token = renewal.get("renew_token")
            if token:
                break
    if not token:
        log(f"❌ {name}: 未拿到 renew_token")
        lines.append("❌ 状态: 可续期但未拿到 renew_token")
        return lines, True

    dwell = int(renewal.get("min_dwell_seconds") or 3) + 2
    log(f"⏳ {name}: 等待 {dwell}s 后提交续期")
    time.sleep(dwell)

    try:
        result = panel.renew_with_retry(uuid, token, before)
    except PanelError as exc:
        reason = exc.payload.get("reason")
        if reason == "cooldown":
            lines.append("⏳ 状态: 冷却中（服务端判定）")
            lines.append(f"⏱ 到期时间: {fmt_dt(before)}")
            lines.append(f"🔁 下次可续期: {fmt_dt(exc.payload.get('next_renew_at'))}")
            return lines, False
        if reason == "api_key_not_allowed":
            lines.append("❌ 状态: 该会话不允许 API 续期，请用浏览器登录")
            return lines, True
        lines.append(f"❌ 状态: 续期失败 - {exc}")
        return lines, True

    after = result.get("expires_at")
    next_at = result.get("next_renew_at")
    try:
        fresh = panel.bot_status(uuid) or {}
        fresh_renewal = fresh.get("renewal") or {}
        after = fresh_renewal.get("expires_at") or after
        next_at = fresh_renewal.get("next_renew_at") or next_at
        left = fresh_renewal.get("seconds_left")
    except Exception:
        left = None

    log(f"✅ {name}: 续期成功 {fmt_dt(before)} → {fmt_dt(after)}")
    if result.get("start"):
        lines.append("✅ 状态: 已恢复并续期成功")
    else:
        lines.append("✅ 状态: 续期成功")
    lines.append(f"⏱ 续期前到期: {fmt_dt(before)}")
    lines.append(f"⏱ 续期后到期: {fmt_dt(after)}")
    if left is not None:
        lines.append(f"⏳ 剩余: {fmt_left(left)}")
    lines.append(f"🔁 下次可续期: {fmt_dt(next_at)}")
    return lines, False


def main():
    log("#" * 25)
    log("   Enzonic 自动续期")
    log("#" * 25)

    if not EMAIL:
        log("ℹ️ 未配置 EMAIL, 脚本终止。")
        sys.exit(1)

    if not (PASSWORD or CLERK_CLIENT):
        log("ℹ️ 未配置 PASSWORD 或 CLERK_CLIENT, 脚本终止。")
        sys.exit(1)

    if IS_PROXY:
        log(f"🔗 挂载代理: {PROXY_SERVER}")
    else:
        log("🍭 未使用代理，直连访问")

    if gmail_code_ready():
        log(f"📬 Gmail 验证码自动读取已启用（账号 {mask_email(GMAIL_USER)}）")
    else:
        log("ℹ️ 未配置 GMAIL_APP_PASSWORD，无法自动读取新设备邮箱验证码")

    try:
        log(f"📍 当前出口IP: {current_ip()}")
    except Exception as exc:
        log(f"⚠️ 获取出口 IP 失败: {exc}")

    panel = Panel()

    logged_in = panel.check_session()

    if not logged_in:
        if panel.login_clerk():
            logged_in = panel.check_session()

    if not logged_in:
        if panel.login_classic():
            logged_in = panel.check_session()

    if not logged_in:
        cookies = browser_login()
        if cookies:
            panel.apply_cookies(cookies)
            logged_in = panel.check_session()

    if not logged_in:
        log("❌ 登录失败")
        hint = ("邮箱验证码自动验证未成功" if gmail_code_ready()
                else "未配置 GMAIL_APP_PASSWORD，无法自动应对新设备验证码")
        report("登录失败", [f"❌ 状态: 登录失败（{hint}）"])
        sys.exit(1)

    log("✅ 已登录 Enzonic 面板")

    try:
        servers = panel.servers()
    except Exception as exc:
        log(f"❌ 获取服务器列表失败: {exc}")
        report("获取服务器失败", [f"❌ 状态: {exc}"])
        sys.exit(1)

    targets = []
    for server in servers:
        bot = server.get("discord_bot") or {}
        if not bot.get("renewal"):
            continue
        targets.append(server)

    log(f"🔎 共 {len(servers)} 台服务器，其中 {len(targets)} 台需要续期检查")

    if not targets:
        report("无续期目标", ["ℹ️ 状态: 未找到可续期的免费应用"])
        return

    blocks, failed = [], False
    for server in targets:
        try:
            lines, is_fail = renew_one(panel, server)
        except Exception as exc:
            name = server.get("name") or server.get("uuid")
            lines, is_fail = [f"🖥 <b>{name}</b>", f"❌ 状态: 处理异常 - {type(exc).__name__}: {str(exc)[:150]}"], True
        blocks.append("\n".join(lines))
        failed = failed or is_fail

    report("续期结果", blocks)
    log("🏁 脚本执行完毕")
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
