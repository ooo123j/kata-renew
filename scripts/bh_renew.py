#!/usr/bin/env python3
"""bot-hosting.net Free plan auto-renewal (GitHub OAuth + Turnstile self-render).

借用 https://github.com/btpp03/bot-hosting-renew 的思路，加了 OAuth 授权同意页处理：
1) GitHub 账号密码 (+ TOTP) 登录 (requests) -> 走 bot-hosting 的 /login/github OAuth
   -> 第一次需要点「Authorize」同意页（脚本自动提交）-> 拿到 session_token cookie
2) 读 /dash/billings SSR 里的 freeRenewalOpensAt / freeRenewalDueAt
3) 未到窗口 -> 静默退出
4) 窗口内：SeleniumBase UC 自渲染 Turnstile widget 取票（走本地代理 = 住宅出口）
5) POST /api/billing/renew-free {"turnstileToken": ...} + session cookie
6) 成功后重读 billings 确认到期日变了才发 TG

Env: GH_LOGIN(默认 ooo123j) GH_PASSWORD GH_TOTP(可选) TG_BOT_TOKEN TG_CHAT_ID
     PROXY (http://127.0.0.1:8080)  FORCE=1 (忽略窗口，测试用)
"""
import base64
import hashlib
import hmac
import os
import re
import struct
import sys
import time
import traceback
from datetime import datetime, timedelta, timezone

import requests

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
BASE = "https://bot-hosting.net"
SITEKEY = "0x4AAAAAADQmbqPdInKayDXc"
REPO_URL = "https://github.com/ooo123j/kata-renew"


def log(*a):
    print(*a, flush=True)


def bj(iso):
    d = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    return (d + timedelta(hours=8)).strftime("%Y-%m-%d %H:%M") + " 北京"


def tg(text):
    tok = os.environ.get("TG_BOT_TOKEN", "").strip()
    chat = os.environ.get("TG_CHAT_ID", "").strip()
    if not tok or not chat:
        log("[tg] not configured, skip")
        return
    try:
        r = requests.post(
            "https://api.telegram.org/bot%s/sendMessage" % tok,
            json={"chat_id": chat, "text": text, "disable_web_page_preview": True},
            timeout=20,
        )
        log("[tg]", r.status_code, r.json().get("ok"))
    except Exception as e:
        log("[tg] error:", e)


def totp(seed, digits=6, period=30):
    seed = seed.strip().replace(" ", "")
    key = base64.b32decode(seed + "=" * (-len(seed) % 8), casefold=True)
    msg = struct.pack(">Q", int(time.time()) // period)
    h = hmac.new(key, msg, hashlib.sha1).digest()
    o = h[-1] & 0x0F
    return str((struct.unpack(">I", h[o : o + 4])[0] & 0x7FFFFFFF) % 10 ** digits).zfill(digits)


def find_token(html):
    for p in (
        r'name="authenticity_token"[^>]*value="([^"]+)"',
        r'value="([^"]+)"[^>]*name="authenticity_token"',
    ):
        m = re.search(p, html)
        if m:
            return m.group(1)
    return None


def parse_form_fields(html):
    """把 OAuth 授权同意页 <form action="/login/oauth/authorize"> 里所有 input 收成 dict。"""
    m = re.search(r'<form[^>]+action="/login/oauth/authorize"[^>]*>(.*?)</form>', html, re.S)
    scope = m.group(1) if m else html
    fields = {}
    for im in re.finditer(r"<input\b[^>]*>", scope):
        tag = im.group(0)
        nm = re.search(r'name="([^"]+)"', tag)
        if not nm:
            continue
        vm = re.search(r'value="([^"]*)"', tag)
        fields[nm.group(1)] = vm.group(1) if vm else ""
    return fields


def normalize_gh_login():
    v = (os.environ.get("GH_LOGIN") or os.environ.get("GH_EMAIL") or "").strip()
    return v or "ooo123j"


def gh_session():
    """GitHub 登录 -> bot-hosting OAuth -> 返回带 session_token 的 requests.Session。"""
    login = normalize_gh_login()
    pw = os.environ.get("GH_PASSWORD", "").strip()
    seed = os.environ.get("GH_TOTP", "").strip()
    if not pw:
        raise SystemExit("GH_PASSWORD env missing")

    s = requests.Session()
    s.headers.update(
        {
            "User-Agent": UA,
            "Accept-Language": "en-US,en;q=0.9",
        }
    )
    proxy = os.environ.get("PROXY", "").strip()
    if proxy:
        # 走和 Turnstile 同一个住宅出口：GA runner 的 Azure IP 会被判 RENEW_AUTOMATED
        s.proxies.update({"http": proxy, "https": proxy})
        log("session via proxy:", proxy)

    r = s.get("https://github.com/login", timeout=25)
    tok = find_token(r.text)
    if not tok:
        raise RuntimeError("github /login: no authenticity_token")
    r = s.post(
        "https://github.com/session",
        data={
            "authenticity_token": tok,
            "login": login,
            "password": pw,
            "webauthn_support": "supported",
            "webauthn_iuv": "",
        },
        timeout=25,
    )
    log("github pwd:", r.status_code, r.url.split("?")[0])

    if "two-factor" in r.url:
        if not seed:
            raise RuntimeError("GitHub 要 2FA，但 GH_TOTP 未配置")
        r2 = s.get("https://github.com/sessions/two-factor/app", timeout=25)
        tok2 = find_token(r2.text)
        r3 = s.post(
            "https://github.com/sessions/two-factor",
            data={"authenticity_token": tok2, "app_otp": totp(seed)},
            timeout=25,
        )
        log("github 2fa:", r3.status_code, r3.url.split("?")[0])
        if "two-factor" in r3.url:
            raise RuntimeError("GitHub 2FA rejected")
    elif "/login" in r.url:
        raise RuntimeError("GitHub password rejected")

    # 设备/邮箱验证之类的额外挑战：直接记下来（无法自动过）
    low = (r.text or "").lower()
    if ("device-verification" in r.url) or ("verify your" in low and "email" in low):
        raise RuntimeError("GitHub 触发了设备/邮箱验证，需人工处理: " + r.url.split("?")[0])

    # 进入 bot-hosting 的 GitHub OAuth（requests 自动跟 302）
    r = s.get(BASE + "/login/github?redirect=%2Fdash%2Fbillings", timeout=30)
    log("bot-hosting oauth step1:", r.status_code, r.url.split("?")[0])

    # 若停在 GitHub 的 Authorize 同意页（之前撤销过授权就会到这）→ 自动提交表单
    if "github.com/login/oauth/authorize" in r.url and '<form' in (r.text or ""):
        fields = parse_form_fields(r.text)
        if not fields.get("authenticity_token"):
            raise RuntimeError("OAuth authorize 页面解析失败（没有 authenticity_token）")
        fields["authorize"] = "1"
        log("oauth consent: submitting authorize form (%d fields)" % len(fields))
        r = s.post("https://github.com/login/oauth/authorize", data=fields, timeout=30)
        log("bot-hosting oauth step2:", r.status_code, r.url.split("?")[0])

    names = [c.name for c in s.cookies if "bot-hosting" in c.domain]
    log("bot-hosting cookies:", names)
    if "session_token" not in names:
        raise RuntimeError("OAuth 后没有 session_token (url=%s cookies=%s)" % (r.url.split("?")[0], names))
    return s


def billing(s):
    r = s.get(BASE + "/dash/billings", timeout=30)
    html = r.text
    m_open = re.search(r'freeRenewalOpensAt:"([^"]+)"', html)
    m_due = re.search(r'freeRenewalDueAt:"([^"]+)"', html)
    m_tier = re.search(r'accountTier:"([^"]+)"', html)
    return {
        "opens": m_open.group(1) if m_open else None,
        "due": m_due.group(1) if m_due else None,
        "tier": m_tier.group(1) if m_tier else None,
        "len": len(html),
    }


def renew_attempt(s, proxy):
    """一次 Turnstile token + 一次 POST。返回 (kind, detail)。"""
    from bh_ts_token import get_token

    token = get_token(BASE + "/", SITEKEY, proxy=proxy, timeout=60, attempts=3)
    if not token:
        return "token_fail", "Turnstile 没拿到票"
    log("turnstile token:", len(token), "chars")
    r = s.post(
        BASE + "/api/billing/renew-free",
        json={"turnstileToken": token},
        timeout=30,
        headers={
            "Origin": BASE,
            "Referer": BASE + "/dash/billings",
            "Sec-Fetch-Site": "same-origin",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Dest": "empty",
        },
    )
    log("renew POST:", r.status_code, (r.text or "")[:300])
    try:
        j = r.json()
    except Exception:
        j = {}
    if r.status_code == 200:
        return "ok", j
    code = j.get("code") or ""
    err = j.get("error") or (r.text or "")[:200]
    if code == "RENEW_TOO_EARLY":
        return "too_early", err
    if r.status_code == 403:
        return "bot_check", err
    if code == "RENEW_AUTOMATED":
        return "automated", err
    return "error", "%s %s" % (r.status_code, err)


def main():
    force = os.environ.get("FORCE") == "1"
    try:
        s = gh_session()
        b = billing(s)
        log("tier:", b["tier"], "| opens:", b["opens"], "| due:", b["due"])
        if not b["due"]:
            log("no freeRenewalDueAt (not a free plan?) -> exit")
            tg("⚠️ bot-hosting: 读不到 freeRenewalDueAt（不是 Free 套餐或页面改了）")
            return 1
        now = datetime.now(timezone.utc)
        t_open = datetime.fromisoformat(b["opens"].replace("Z", "+00:00")) if b["opens"] else now
        if now < t_open and not force:
            log("not in window yet (opens %s) -> silent" % bj(b["opens"]))
            return 0
        if now < t_open and force:
            log("FORCE=1: ignoring window (opens %s)" % bj(b["opens"]))

        proxy = os.environ.get("PROXY", "").strip() or None
        kinds = []
        for i in range(3):
            kind, detail = renew_attempt(s, proxy)
            kinds.append(kind)
            if kind in ("ok", "too_early", "automated"):
                break
            log("attempt %d -> %s (%s)" % (i + 1, kind, detail))
            time.sleep(2)

        if "ok" in kinds:
            b2 = billing(s)
            log("after renew -> opens:", b2["opens"], "| due:", b2["due"])
            if b2["due"] and b2["due"] != b["due"]:
                tg("✅ bot-hosting 续期成功\n到期 %s → %s" % (bj(b["due"]), bj(b2["due"])))
            else:
                tg("⚠️ bot-hosting renew 返回成功但到期时间没变（due=%s）" % b2["due"])
            return 0
        if "too_early" in kinds:
            log("RENEW_TOO_EARLY -> silent exit")
            return 0

        reason = {
            "bot_check": "Turnstile 票被服务端拒（Bot check failed）",
            "token_fail": "Turnstile 没拿到票",
            "automated": "被服务端判定自动化（RENEW_AUTOMATED）",
            "error": "续期请求失败",
        }.get(kinds[-1], kinds[-1])
        tg("❌ bot-hosting 续期失败：%s\n%s" % (reason, REPO_URL))
        return 1
    except SystemExit as e:
        tg("❌ bot-hosting 续期失败：%s\n%s" % (e, REPO_URL))
        raise
    except Exception as e:
        log(traceback.format_exc())
        tg("❌ bot-hosting 续期失败：%s: %s\n%s" % (type(e).__name__, e, REPO_URL))
        return 1


if __name__ == "__main__":
    sys.exit(main())