#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
LunesHost 免费服务器保活 (Betadash 面板)
规则: 免费服务器每 15 天必须登录一次 https://betadash.lunes.host 面板, 否则会被删除。
本脚本: 打开登录页 -> 填邮箱密码 -> 过 Cloudflare Turnstile -> 提交登录
        -> 进入面板 (并访问服务器页面, 如果有 LUNES_SERVER_URL) -> Telegram 通知。

环境变量:
  LUNES_EMAIL        登录邮箱 (必需)
  LUNES_PASSWORD     登录密码 (必需)
  LUNES_SERVER_URL   服务器页面 URL (可选, 例: https://betadash.lunes.host/servers/xxxx)
  TG_BOT_TOKEN       Telegram Bot Token (可选; 不填则不发通知, 但日志仍打印)
  TG_CHAT_ID         Telegram Chat ID (可选)
  COOKIES_ONLY       调试用, 忽略
"""

import os
import sys
import time
import json
import traceback

import requests

try:
    import pyautogui
except Exception:  # pragma: no cover
    pyautogui = None

from seleniumbase import SB

LOGIN_URL = "https://betadash.lunes.host/login?next=/"
DASHBOARD = "https://betadash.lunes.host/"

EMAIL = (os.environ.get("LUNES_EMAIL") or "").strip()
PASSWORD = os.environ.get("LUNES_PASSWORD") or ""
SERVER_URL = (os.environ.get("LUNES_SERVER_URL") or "").strip()
TG_BOT_TOKEN = (os.environ.get("TG_BOT_TOKEN") or "").strip()
TG_CHAT_ID = (os.environ.get("TG_CHAT_ID") or "").strip()


def log(msg):
    print(msg, flush=True)


def tg_send(text):
    if not TG_BOT_TOKEN or not TG_CHAT_ID:
        log("TG_STATUS=skipped (未配置 Telegram)")
        return False
    try:
        r = requests.post(
            "https://api.telegram.org/bot%s/sendMessage" % TG_BOT_TOKEN,
            data={"chat_id": TG_CHAT_ID, "text": text, "disable_web_page_preview": True},
            timeout=30,
        )
        ok = False
        try:
            ok = bool(r.json().get("ok"))
        except Exception:
            ok = False
        if ok:
            log("📩 Telegram 通知发送成功")
        else:
            log("Telegram 发送失败: %s %s" % (r.status_code, (r.text or "")[:200]))
        return ok
    except Exception as e:
        log("Telegram 发送异常: %r" % (e,))
        return False


TOKEN_JS = r"""return (function(){
  var sels = ['textarea[name="g-recaptcha-response"]','input[name="g-recaptcha-response"]',
              'textarea[name="cf-turnstile-response"]','input[name="cf-turnstile-response"]'];
  for (var i=0;i<sels.length;i++){
    var e = document.querySelector(sels[i]);
    if (e && e.value && e.value.length > 20) { return e.value; }
  }
  return '';
})();"""


def has_token(sb):
    try:
        return len(sb.execute_script(TOKEN_JS) or "") > 20
    except Exception:
        return False


def wait_token(sb, secs):
    t0 = time.time()
    while time.time() - t0 < secs:
        if has_token(sb):
            return True
        time.sleep(0.5)
    return has_token(sb)


def _cdp_click(sb, x, y):
    """用 CDP 在视口坐标 (CSS px) 派发真实鼠标事件, 不受窗口位置/滚动影响"""
    d = sb.driver
    x = float(x); y = float(y)
    d.execute_cdp_cmd("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x - 30, "y": y + 12, "buttons": 0})
    time.sleep(0.15)
    d.execute_cdp_cmd("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x - 12, "y": y + 5, "buttons": 0})
    time.sleep(0.15)
    d.execute_cdp_cmd("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y, "buttons": 0})
    time.sleep(0.2)
    d.execute_cdp_cmd("Input.dispatchMouseEvent", {"type": "mousePressed", "x": x, "y": y, "button": "left", "clickCount": 1, "buttons": 1})
    time.sleep(0.09)
    d.execute_cdp_cmd("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": x, "y": y, "button": "left", "clickCount": 1, "buttons": 0})


def click_widget(sb, sel, dx=30):
    """点 Turnstile 复选框: 每次现取元素位置 -> CDP 鼠标点击 (跨域 iframe 无法用 Selenium click)"""
    try:
        for attempt in range(2):
            r = sb.execute_script(
                "return (function(){var e=document.querySelector(%s); if(!e){return null;}"
                " e.scrollIntoView({block:'center'}); return 1;})()" % json.dumps(sel)
            )
            if not r:
                log("  widget not found: %s" % sel)
                return False
            time.sleep(0.9)
            rect = sb.execute_script(
                "return (function(){var e=document.querySelector(%s); if(!e) return null; var b=e.getBoundingClientRect();"
                " return {x:b.x,y:b.y,w:b.width,h:b.height,iw:window.innerWidth,ih:window.innerHeight};})()" % json.dumps(sel)
            )
            if not rect:
                log("  widget rect missing: %s" % sel)
                return False
            cx = rect["x"] + dx
            cy = rect["y"] + rect["h"] / 2.0
            if rect["x"] < 0 or rect["y"] < 0 or cy > rect["ih"]:
                log("  widget offscreen: x=%.0f y=%.0f ih=%s" % (rect["x"], rect["y"], rect["ih"]))
            log("  cdp click sel=%s at (%.0f,%.0f) rect=(%.0f,%.0f,%.0fx%.0f) try=%d" % (sel, cx, cy, rect["x"], rect["y"], rect["w"], rect["h"], attempt))
            _cdp_click(sb, cx, cy)
            if wait_token(sb, 12):
                return True
            dom_dump(sb, "retry%d" % attempt)
        return False
    except Exception as e:
        log("  click_widget err: %r" % (e,))
        return False


def page_text(sb, n=400):
    try:
        t = sb.get_text("body") or ""
        return " ".join(t.split())[:n]
    except Exception:
        return ""


def dom_dump(sb, tag=""):
    try:
        info = sb.execute_script(r"""return (function(){
          var out = [];
          var ifr = document.querySelectorAll('iframe');
          for (var i=0;i<ifr.length;i++){var f=ifr[i]; var r=f.getBoundingClientRect();
            out.push('IF '+i+' '+String(f.src).slice(0,110)+' @ '+Math.round(r.x)+','+Math.round(r.y)+' '+Math.round(r.width)+'x'+Math.round(r.height)+' id='+f.id+' title='+(f.title||''));}
          var a = document.querySelectorAll('[class*=turnstile],[class*=recaptcha],.g-recaptcha');
          for (var j=0;j<a.length;j++){var e=a[j]; var r2=e.getBoundingClientRect();
            out.push('EL '+e.tagName+' cls='+e.className+' @ '+Math.round(r2.x)+','+Math.round(r2.y)+' '+Math.round(r2.width)+'x'+Math.round(r2.height));}
          var t = document.querySelectorAll('[name="cf-turnstile-response"],[name="g-recaptcha-response"]');
          for (var k=0;k<t.length;k++){out.push('TOK '+t[k].tagName+' name='+t[k].name+' len='+((t[k].value||'').length));}
          try{
            var host=document.querySelector('.g-recaptcha');
            if(host){
              out.push('HOST kids='+host.childElementCount+' shadow='+(host.shadowRoot?'open':'none')+' html='+String(host.innerHTML).replace(/\s+/g,' ').slice(0,260));
              var open=0, close=0;
              var all=document.querySelectorAll('*');
              for(var q=0;q<all.length;q++){ if(all[q].shadowRoot) open++; }
              out.push('SHADOW_HOSTS='+open+' turnstile='+(typeof window.turnstile));
              if(host.shadowRoot){
                var sa=host.shadowRoot.querySelectorAll('*');
                for(var w=0;w<Math.min(sa.length,12);w++){var se=sa[w]; var sr=se.getBoundingClientRect(); out.push('SD '+se.tagName+' '+(se.type||'')+' '+String(se.className||'').slice(0,30)+' @ '+Math.round(sr.x)+','+Math.round(sr.y)+' '+Math.round(sr.width)+'x'+Math.round(sr.height));}
              }
            }
            var res=performance.getEntriesByType('resource').filter(function(e){return /challenges\.cloudflare\.com|turnstile/.test(e.name);});
            out.push('RES='+res.length+':'+res.map(function(e){return e.name.split('/').slice(-1)[0].slice(0,30)+'('+Math.round(e.duration)+')';}).join(','));
          }catch(e2){ out.push('diagerr '+e2); }
          return out.join(' || ');
        })();""")
        log("DOM%s: %s" % (gate_tag(tag), info))
    except Exception as e:
        log("dom_dump err %r" % (e,))


def gate_tag(t):
    return (" [" + t + "]") if t else ""


def main():
    if not EMAIL or not PASSWORD:
        log("缺少 LUNES_EMAIL / LUNES_PASSWORD, 退出")
        return 2

    ok = False
    detail = ""
    with SB(uc=True, headless=False) as sb:
        try:
            sb.driver.set_window_size(1900, 1000)
        except Exception:
            pass

        sb.uc_open_with_reconnect(LOGIN_URL, reconnect_time=6)
        time.sleep(3)
        log("PAGE: %s | %s" % (sb.get_current_url()[:100], sb.get_title()[:80]))
        log("TEXT: %s" % page_text(sb, 300))

        # 等登录表单
        form_ok = False
        for _ in range(30):
            try:
                form_ok = bool(sb.execute_script("return !!document.querySelector('#email')"))
            except Exception:
                form_ok = False
            if form_ok:
                break
            time.sleep(2)
        log("FORM_READY: %s" % form_ok)
        dom_dump(sb, "loaded")
        if not form_ok:
            sb.save_screenshot("lunes-fail.png")
            detail = "登录页没有出现 (#email 找不到) | %s" % page_text(sb, 200)
            return finish(sb, ok, detail)

        # 填表
        sb.type("#email", EMAIL)
        sb.type("#password", PASSWORD)
        time.sleep(1)

        # Turnstile
        solved = wait_token(sb, 20)
        log("TURNSTILE auto: %s" % solved)
        if not solved:
            dom_dump(sb, "before-click")
            # 先在 .g-recaptcha 内 (含 open shadow DOM) 找真正的 checkbox 元素, 点它的中心
            deep = r'''return (function(){
              function find(root){
                var all = root.querySelectorAll('*');
                for (var i=0;i<all.length;i++){
                  var e=all[i];
                  if (e.tagName==='INPUT' && (String(e.type)==='checkbox' || /checkbox/i.test(String(e.name)+String(e.id)+String(e.className)))) return e;
                  if (e.tagName==='BUTTON' && /checkbox/i.test(String(e.className)+String(e.id))) return e;
                  if (e.shadowRoot){ var r=find(e.shadowRoot); if (r) return r; }
                }
                return null;
              }
              var host=document.querySelector('.g-recaptcha, div[class*=turnstile]');
              if(!host) return null;
              var x=null;
              if(host.shadowRoot) x=find(host.shadowRoot);
              if(!x) x=find(host);
              if(!x) return null;
              x.scrollIntoView({block:'center'});
              var b=x.getBoundingClientRect();
              return {x:b.x,y:b.y,w:b.width,h:b.height,iw:window.innerWidth,ih:window.innerHeight,tag:x.tagName};
            })()'''
            for _try in range(3):
                dr = sb.execute_script(deep)
                if not dr:
                    log("DEEP checkbox: not found")
                    break
                time.sleep(1.0)
                dr = sb.execute_script(deep)
                log("DEEP checkbox %s @ (%.0f,%.0f) %.0fx%.0f" % (dr.get("tag"), dr["x"], dr["y"], dr["w"], dr["h"]))
                _cdp_click(sb, dr["x"] + dr["w"]/2.0, dr["y"] + dr["h"]/2.0)
                if wait_token(sb, 12):
                    solved = True
                    log("TURNSTILE click ok: deep shadow checkbox")
                    break
                dom_dump(sb, "deep_retry%d" % _try)
            sels = (".g-recaptcha", "div[class*=turnstile]", "iframe[src*='challenges.cloudflare.com']")
            for sel in (sels if not solved else ()):
                for dx in (30, 34):
                    r = click_widget(sb, sel, dx)
                    log("TURNSTILE click try sel=%s dx=%d -> %s" % (sel, dx, r))
                    if r:
                        solved = True
                        log("TURNSTILE click ok: %s dx=%d" % (sel, dx))
                        break
                if solved:
                    break
            if not solved:
                dom_dump(sb, "after-click")
        if not solved:
            try:
                sb.uc_gui_click_captcha()
                solved = wait_token(sb, 10)
                log("TURNSTILE uc_gui: %s" % solved)
            except Exception as e:
                log("uc_gui err: %r" % (e,))

        sb.save_screenshot("lunes-before-submit.png")

        # 提交
        try:
            sb.click("button.submit-btn")
        except Exception as e:
            log("click submit err: %r" % (e,))
            try:
                sb.execute_script("document.querySelector('form').submit();")
            except Exception as e2:
                log("form submit err: %r" % (e2,))

        # 等待离开登录页
        logged = False
        for _ in range(30):
            time.sleep(2)
            try:
                u = sb.get_current_url() or ""
            except Exception:
                u = ""
            if "/login" not in u:
                logged = True
                break
        log("AFTER_SUBMIT: %s | %s" % ((sb.get_current_url() or "")[:100], sb.get_title()[:80]))
        log("TEXT: %s" % page_text(sb, 300))

        if not logged:
            sb.save_screenshot("lunes-fail.png")
            detail = "提交后仍停留在登录页 | %s" % page_text(sb, 200)
            return finish(sb, False, detail)

        ok = True
        detail = "已登录面板"

        # 访问服务器页面 (如果有)
        if SERVER_URL:
            try:
                sb.open(SERVER_URL)
                time.sleep(4)
                log("SERVER_PAGE: %s | %s" % ((sb.get_current_url() or "")[:100], sb.get_title()[:80]))
                detail = "已登录并打开服务器页面"
            except Exception as e:
                log("server page err: %r" % (e,))
                detail = "已登录 (打开服务器页出错)"
        else:
            # 没有提供服务器页, 也把仪表盘刷新一下
            try:
                sb.open(DASHBOARD)
                time.sleep(3)
            except Exception:
                pass
            detail = "已登录 Betadash 仪表盘"

        sb.save_screenshot("lunes-ok.png")
        return finish(sb, True, detail)


def finish(sb, ok, detail):
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    if ok:
        msg = "🟢 LunesHost 保活成功\n%s\n账号: %s\n时间: %s" % (detail, EMAIL, now)
        log("TG_STATUS=keepalive_ok")
    else:
        msg = "🔴 LunesHost 保活失败\n%s\n账号: %s\n时间: %s" % (detail, EMAIL, now)
        log("TG_STATUS=keepalive_failed")
    tg_send(msg)
    log("RESULT: %s | %s" % ("ok" if ok else "fail", detail))
    return 0 if ok else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:
        log("FATAL: %r" % (e,))
        traceback.print_exc()
        try:
            tg_send("🔴 LunesHost 保活脚本崩溃: %r" % (e,))
        except Exception:
            pass
        sys.exit(1)