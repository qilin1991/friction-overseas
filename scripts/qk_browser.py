#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""期刊网「安全访问确认」的浏览器实测（GitHub Actions 出口）。

上一版 qk_fetch.py 证明：光带 `_guid1` cookie 过不了——挑战页要求
isTrusted 的 pointerdown/pointerup 事件，且 navigator.webdriver 必须为 undefined。
所以这一版用 Playwright + 去自动化特征，真实点击「确认」按钮，然后在同一个
浏览器上下文里取 PDF，看能否拿到 %PDF 真全文。
"""

import base64
import hashlib
import json
import os
import sys

KEY = os.environ["QK_KEY"]
URL = os.environ.get("QK_URL", "https://www.qikanchina.com/")
PDF = os.environ.get("QK_PDF", "")
DETAIL = os.environ.get("QK_DETAIL", "")
TOKEN = os.environ["GH_TOKEN"]
REPO = os.environ.get("GH_REPO", "qilin1991/friction-overseas")

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36"
)

STEALTH = (
    "Object.defineProperty(navigator,'webdriver',{get:()=>undefined});"
    "Object.defineProperty(navigator,'plugins',{get:()=>[1,2,3,4,5]});"
    "Object.defineProperty(navigator,'languages',{get:()=>['zh-CN','zh','en']});"
    "window.chrome={runtime:{}}; "
    "(()=>{const p=Notification.permission;})();"
)


def main():
    from playwright.sync_api import sync_playwright

    res = {"key": KEY, "ok": False}
    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            headless=True,
            args=["--disable-blink-features=AutomationControlled",
                  "--no-sandbox", "--disable-dev-shm-usage"],
        )
        ctx = browser.new_context(
            user_agent=UA, locale="zh-CN",
            viewport={"width": 1366, "height": 900},
            timezone_id="Asia/Shanghai",
        )
        ctx.add_init_script(STEALTH)
        page = ctx.new_page()

        page.goto(URL, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(1200)
        t1 = page.title() or ""
        res["title_before"] = t1[:60]
        print("before:", t1)

        if "安全访问确认" in t1:
            # 模拟真人：先动鼠标，再按下/抬起，间隔 >30ms
            page.mouse.move(320, 260)
            page.mouse.move(683, 470, steps=15)
            page.wait_for_timeout(350)
            box = page.locator("#btn").bounding_box()
            if box:
                cx, cy = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
                page.mouse.move(cx, cy, steps=8)
                page.wait_for_timeout(120)
                page.mouse.down()
                page.wait_for_timeout(70)
                page.mouse.up()
                page.wait_for_timeout(3000)
                try:
                    page.wait_for_load_state("domcontentloaded", timeout=20000)
                except Exception:
                    pass
                page.wait_for_timeout(1500)
                res["msg"] = (page.locator("#msg").inner_text() or "")[:60] \
                    if page.locator("#msg").count() else ""
        t2 = page.title() or ""
        res["title_after"] = t2[:60]
        print("after:", t2, "| msg:", res.get("msg"))

        cookies = {c["name"]: c["value"] for c in ctx.cookies()}
        res["cookies"] = {k: (v[:12] + "…") for k, v in cookies.items()}
        res["has_guid1"] = "_guid1" in cookies

        if PDF:
            api = ctx.request
            hdr = {"Referer": DETAIL or "https://www.qikanchina.com/",
                   "Accept": "application/pdf,*/*"}
            try:
                r = api.get(PDF, headers=hdr, timeout=90000)
                body = r.body()
                res["pdf"] = {
                    "status": r.status,
                    "ctype": r.headers.get("content-type", ""),
                    "bytes": len(body),
                    "head": body[:8].decode("latin-1", "ignore"),
                    "sha1": hashlib.sha1(body).hexdigest()[:16],
                }
                print("pdf:", res["pdf"])
            except Exception as e:
                res["pdf"] = {"error": str(e)[:160]}
                print("pdf error:", e)

        browser.close()

    res["ok"] = bool(
        res.get("has_guid1")
        and ("安全访问确认" not in res.get("title_after", ""))
        and (not PDF or (res.get("pdf") or {}).get("head", "").startswith("%PDF"))
    )

    for v in list(res.values()):
        if isinstance(v, dict):
            v.pop("_raw", None)

    out_path = "data/gh_fetch/%s.json" % KEY
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    open(out_path, "w", encoding="utf-8").write(json.dumps(res, ensure_ascii=False, indent=1))

    import urllib.request
    api = "https://api.github.com/repos/%s/contents/%s" % (REPO, out_path)
    sha = ""
    try:
        rq = urllib.request.Request(api, headers={
            "Authorization": "Bearer " + TOKEN,
            "Accept": "application/vnd.github+json", "User-Agent": "qk-browser"})
        with urllib.request.urlopen(rq, timeout=30) as r:
            sha = json.loads(r.read().decode()).get("sha", "")
    except Exception:
        pass
    payload = {"message": "qk browser %s ok=%s" % (KEY, res["ok"]),
               "content": base64.b64encode(
                   open(out_path, "rb").read()).decode()}
    if sha:
        payload["sha"] = sha
    rq = urllib.request.Request(api, data=json.dumps(payload).encode(), headers={
        "Authorization": "Bearer " + TOKEN,
        "Accept": "application/vnd.github+json",
        "Content-Type": "application/json", "User-Agent": "qk-browser"}, method="PUT")
    try:
        with urllib.request.urlopen(rq, timeout=60) as r:
            print("committed", r.status)
    except Exception as e:
        print("commit failed:", e)
        return 2
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
