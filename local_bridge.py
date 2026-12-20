#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""本地 HTTP 代理 -> 上游 HTTPS(带账号密码) 代理 的桥接。

为什么需要它：Chrome/SeleniumBase 对 "https://user:pass@host:port" 形式的上游代理
支持不稳定（会报 ERR_RESPONSE_HEADERS_TRUNCATED）。这里在 127.0.0.1:1081 起一个
无认证的普通 HTTP 代理，收到 CONNECT 后自己用 TLS 连上游 HTTPS 代理并带上
Proxy-Authorization，再把字节原样转发。Chrome 只需要连本地 127.0.0.1:1081 即可。

环境变量 BRIDGE_UPSTREAM 形如: https://user:pass@host:port
"""
import base64
import os
import select
import socket
import ssl
import sys
import threading
from urllib.parse import urlparse, unquote

LISTEN_HOST = "127.0.0.1"
LISTEN_PORT = int(os.environ.get("BRIDGE_PORT", "1081"))

up = os.environ.get("BRIDGE_UPSTREAM", "").strip()
if not up:
    print("BRIDGE_UPSTREAM 未设置，退出", flush=True)
    sys.exit(1)
if "://" not in up:
    up = "https://" + up
u = urlparse(up)
UP_HOST = u.hostname
UP_PORT = u.port or 443
UP_USER = unquote(u.username or "")
UP_PASS = unquote(u.password or "")
if not UP_HOST or not UP_PORT:
    print("BRIDGE_UPSTREAM 格式错误", flush=True)
    sys.exit(1)
AUTH = ""
if UP_USER:
    AUTH = "Proxy-Authorization: Basic " + base64.b64encode(
        (UP_USER + ":" + UP_PASS).encode()
    ).decode() + "\r\n"

ctx = ssl._create_unverified_context()


def read_headers(sock):
    """逐字节读到 \\r\\n\\r\\n，避免多读走隧道数据。"""
    buf = b""
    while b"\r\n\r\n" not in buf:
        ch = sock.recv(1)
        if not ch:
            break
        buf += ch
        if len(buf) > 65536:
            break
    return buf


def pipe(a, b):
    socks = [a, b]
    while True:
        try:
            r, _, _ = select.select(socks, [], [], 60)
        except Exception:
            return
        if not r:
            return
        for x in r:
            try:
                data = x.recv(65536)
            except Exception:
                data = b""
            if not data:
                return
            try:
                (b if x is a else a).sendall(data)
            except Exception:
                return


def handle(c):
    s = None
    try:
        head = read_headers(c)
        if not head:
            return
        first = head.split(b"\r\n", 1)[0].decode("latin1", "replace")
        parts = first.split()
        if len(parts) < 2 or parts[0].upper() != "CONNECT":
            c.sendall(b"HTTP/1.1 405 Method Not Allowed\r\nContent-Length: 0\r\n\r\n")
            return
        target = parts[1]
        print("CONNECT " + target, flush=True)
        raw = socket.create_connection((UP_HOST, UP_PORT), timeout=20)
        s = ctx.wrap_socket(raw, server_hostname=UP_HOST)
        req = (
            "CONNECT %s HTTP/1.1\r\nHost: %s\r\n%sProxy-Connection: Keep-Alive\r\n\r\n"
            % (target, target, AUTH)
        )
        s.sendall(req.encode())
        resp = read_headers(s)
        status = resp.split(b"\r\n", 1)[0].decode("latin1", "replace")
        print("UPSTREAM " + status, flush=True)
        if " 200" not in status:
            c.sendall(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n")
            return
        c.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        pipe(c, s)
    except Exception as e:
        print("ERR " + repr(e), flush=True)
    finally:
        for x in (c, s):
            try:
                if x:
                    x.close()
            except Exception:
                pass


srv = socket.socket()
srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
srv.bind((LISTEN_HOST, LISTEN_PORT))
srv.listen(100)
print("local bridge listening on %s:%d -> %s:%d" % (LISTEN_HOST, LISTEN_PORT, UP_HOST, UP_PORT), flush=True)
while True:
    conn, _ = srv.accept()
    threading.Thread(target=handle, args=(conn,), daemon=True).start()
