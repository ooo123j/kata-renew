#!/usr/bin/env python3
"""bh_ts_token.py — 取 Cloudflare Turnstile token（自渲染 widget + SeleniumBase UC 过挑战）。

为什么不是 curl：token 必须由真浏览器跑出来。
为什么自渲染：widget 要等弹窗才挂载，用站点公钥自己 render 一个，可在同源页面随时取票。

用法:
  python bh_ts_token.py --url https://bot-hosting.net/ --sitekey 0x4AAAAAADQmbqPdInKayDXc [--proxy http://127.0.0.1:8080]
输出: token 本身。失败退出码 1。
"""
import argparse
import json
import os
import sys
import time


def find_chrome():
    for c in (
        os.environ.get("TS_CHROME"),
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        "/usr/bin/google-chrome",
        "/usr/bin/google-chrome-stable",
        "/usr/bin/chromium",
        "/usr/bin/chromium-browser",
    ):
        if c and os.path.exists(c):
            return c
    return None


RENDER_JS = """
var sk = arguments[0];
var done = arguments[arguments.length-1];
window.__ts_token = '';
function render(){
  var d = document.getElementById('hermes-ts');
  if(!d){
    d = document.createElement('div');
    d.id = 'hermes-ts';
    d.style.cssText = 'position:fixed;left:30px;bottom:90px;z-index:2147483647;background:#fff;padding:10px;';
    document.body.appendChild(d);
  }
  window.turnstile.render(d, {
    sitekey: sk,
    theme: 'light',
    callback: function(t){ window.__ts_token = t; },
    'error-callback': function(){ window.__ts_token = ''; }
  });
  done('rendered');
}
if (window.turnstile && window.turnstile.render) { render(); }
else {
  var s = document.createElement('script');
  s.src = 'https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit';
  s.onload = function(){ setTimeout(render, 800); };
  s.onerror = function(){ done('script_error'); };
  document.head.appendChild(s);
}
"""

TOKEN_JS = """
var t = window.__ts_token || '';
if (!t) {
  var e = document.querySelector('[name="cf-turnstile-response"]');
  t = e ? (e.value || '') : '';
}
return t;
"""

RESET_JS = """
var d = document.getElementById('hermes-ts');
if (window.turnstile && d) { try { window.turnstile.reset(d); } catch(e) {} }
window.__ts_token = '';
return 1;
"""


def _pierce_click(d, attempts=3):
    """在 closed shadow root 里找挑战 iframe，用真鼠标事件点一下。"""
    for _ in range(attempts):
        d.execute_cdp_cmd("DOM.enable", {})
        root = d.execute_cdp_cmd("DOM.getDocument", {"depth": -1, "pierce": True})
        hits = []

        def walk(node):
            attrs = node.get("attributes") or []
            amap = {attrs[i]: attrs[i + 1] for i in range(0, len(attrs) - 1, 2)}
            src = amap.get("src", "")
            if node.get("nodeName") == "IFRAME" and (
                "challenges.cloudflare.com" in src or src.startswith("blob:")
            ):
                hits.append(node.get("nodeId"))
            for child in node.get("children") or []:
                walk(child)
            for sr in node.get("shadowRoots") or []:
                walk(sr)

        walk(root.get("root", {}))
        clicked = False
        for node_id in hits:
            try:
                oid = d.execute_cdp_cmd(
                    "DOM.resolveNode", {"nodeId": node_id}
                )["object"]["objectId"]
                rect = json.loads(
                    d.execute_cdp_cmd(
                        "Runtime.callFunctionOn",
                        {
                            "objectId": oid,
                            "functionDeclaration": (
                                "function(){var b=this.getBoundingClientRect();"
                                "return JSON.stringify({x:b.x,y:b.y,w:b.width,h:b.height});}"
                            ),
                            "returnByValue": True,
                        },
                    )["result"]["value"]
                )
                if rect["w"] < 5 or rect["h"] < 5:
                    continue  # 隐藏的挑战框，点了也没用
                x, y = rect["x"] + 30, rect["y"] + rect["h"] / 2
                for ev in ("mouseMoved", "mousePressed", "mouseReleased"):
                    params = {"type": ev, "x": int(x), "y": int(y)}
                    if ev != "mouseMoved":
                        params.update({"button": "left", "clickCount": 1})
                    d.execute_cdp_cmd("Input.dispatchMouseEvent", params)
                    time.sleep(0.2)
                clicked = True
            except Exception as exc:
                print(f"  [warn] click failed: {exc}", file=sys.stderr)
        if clicked:
            for _ in range(15):
                tok = d.execute_script(TOKEN_JS) or ""
                if tok:
                    return tok
                time.sleep(1)
        time.sleep(2)
    return ""


def _one_attempt(d, sitekey, timeout, debug):
    d.set_script_timeout(45)
    print(f"[info] render = {d.execute_async_script(RENDER_JS, sitekey)}", file=sys.stderr)
    time.sleep(4)
    token = d.execute_script(TOKEN_JS) or ""
    if token:
        return token
    try:
        d.uc_gui_click_captcha()
    except Exception as exc:
        if debug:
            print(f"[warn] uc_gui_click_captcha: {exc}", file=sys.stderr)
    deadline = time.time() + timeout
    while time.time() < deadline:
        token = d.execute_script(TOKEN_JS) or ""
        if token:
            return token
        time.sleep(1)
    return _pierce_click(d)


def _normalize_proxy(proxy):
    """SeleniumBase 的 proxy 参数要 host:port（http 代理）或 socks5://host:port。"""
    if not proxy:
        return None
    p = proxy.strip()
    if p.startswith("socks5://") or p.startswith("socks5h://"):
        return p
    return p.replace("http://", "").replace("https://", "").rstrip("/")


def get_token(url, sitekey, proxy=None, timeout=90, attempts=3, debug=True):
    """打开 url → 自渲染 widget → 过挑战 → 返回 token（多次重试，失败返回 ""）。"""
    from seleniumbase import Driver

    kwargs = dict(uc=True, headless=False, browser="chrome", disable_gpu=True)
    exe = find_chrome()
    if exe:
        kwargs["binary_location"] = exe
    sb_proxy = _normalize_proxy(proxy)
    if sb_proxy:
        kwargs["proxy"] = sb_proxy
    d = Driver(**kwargs)
    try:
        d.get(url)
        time.sleep(6)
        if debug:
            print(f"[info] page = {d.current_url}", file=sys.stderr)
        for i in range(1, attempts + 1):
            if i > 1:
                print(f"[info] 第 {i}/{attempts} 次重试", file=sys.stderr)
                d.execute_script(RESET_JS)
                time.sleep(2)
            token = _one_attempt(d, sitekey, timeout, debug)
            if token:
                print(f"[info] token = {len(token)} chars", file=sys.stderr)
                return token
        return ""
    finally:
        try:
            d.quit()
        except Exception:
            pass


def main():
    ap = argparse.ArgumentParser(description="取 Cloudflare Turnstile token")
    ap.add_argument("--url", required=True)
    ap.add_argument("--sitekey", required=True)
    ap.add_argument("--proxy", default=None)
    ap.add_argument("--out", default=None)
    ap.add_argument("--timeout", type=int, default=90)
    ap.add_argument("--attempts", type=int, default=3)
    ap.add_argument("--debug", action="store_true")
    args = ap.parse_args()
    token = get_token(
        args.url,
        args.sitekey,
        proxy=args.proxy,
        timeout=args.timeout,
        attempts=args.attempts,
        debug=args.debug,
    )
    if not token:
        print("[FAIL] 没拿到 token", file=sys.stderr)
        return 1
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(token)
        print(f"[ok] token {len(token)} chars -> {args.out}")
    else:
        print(token)
    return 0


if __name__ == "__main__":
    sys.exit(main())