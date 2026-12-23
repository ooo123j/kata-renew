import time, sys
from DrissionPage import Chromium, ChromiumOptions

URL = "https://game.noblehost.cc/login"
EDGE = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"

co = ChromiumOptions()
co.set_browser_path(EDGE)
co.set_argument('--disable-blink-features=AutomationControlled')
co.set_argument('--no-first-run')

b = Chromium(co)
try:
    tab = b.latest_tab
    for attempt in range(3):
        try:
            tab.get(URL, retry=0, timeout=40)
            break
        except Exception as e:
            print("NAV_ERR", repr(e)[:120]); time.sleep(5)
    time.sleep(15)
    print("URL:", tab.url)
    print("TITLE:", tab.title)
    try:
        body = tab.ele('tag:body', timeout=5)
        txt = body.text if body else ''
    except Exception as e:
        txt = ''
        print("BODY_ERR", repr(e)[:100])
    print("TEXT:", " | ".join(txt.split())[:600])
    try:
        print("HAS_LOGIN_FORM:", bool(tab.ele('css:input[type="password"]', timeout=2)))
    except Exception as e:
        print("FORM_ERR", repr(e)[:80])
    try:
        tab.get_screenshot(path='artifacts', name='noble_probe.png')
        print("SHOT: ok")
    except Exception as e:
        print("SHOT_ERR", repr(e)[:100])
finally:
    try: b.quit()
    except Exception: pass
