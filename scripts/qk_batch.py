#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""期刊网批量下载器（GitHub Actions 出口）。

qkb1 探针已证明：Playwright + 去自动化 + 真实点击能过「安全访问确认」，
机房 IP 也能拿到 %PDF 真全文。这一版把它做成批量：

    1. GET  VPS /qkapi/queue  领一批待下载论文（带租约）
    2. 浏览器里搜标题 → 挑候选（标题相似度 + 作者/刊名/年份加权）
    3. 取 /thesis/pdf/<tid>?action=view → 校验 %PDF + 体积
    4. POST VPS /qkapi/put   落库（夸克 + 小米 + WPS + yuwen.db）
    5. 搜不到就 POST /qkapi/mark nomatch

用法（workflow 内）：
    QK_VPS=https://ciciqilin.top/qkapi QK_JOB=ga-<n> QK_N=25 python3 scripts/qk_batch.py
"""

import base64
import hashlib
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request

VPS = os.environ.get("QK_VPS", "").rstrip("/")
# 多个端点用逗号分隔：优先 CF 域名，失败自动回落 IP 直连（绕过 CF 回源 120s/502）
VPS_LIST = [u.strip().rstrip("/") for u in (os.environ.get("QK_VPS_LIST") or VPS).split(",") if u.strip()]
JOB = os.environ.get("QK_JOB", "ga")
N = int(os.environ.get("QK_N", "25"))
GAP = float(os.environ.get("QK_GAP", "3.5"))
# 关键词模式：设置后不用 /queue 领 pid，而是用关键词搜期刊网新论文
KEYWORD = os.environ.get("QK_KEYWORD", "").strip()
TOKEN = os.environ.get("GH_TOKEN", "")
REPO = os.environ.get("GH_REPO", "qilin1991/friction-overseas")

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36")

STEALTH = (
    "Object.defineProperty(navigator,'webdriver',{get:()=>undefined});"
    "Object.defineProperty(navigator,'plugins',{get:()=>[1,2,3,4,5]});"
    "Object.defineProperty(navigator,'languages',{get:()=>['zh-CN','zh','en']});"
    "window.chrome={runtime:{}}; "
)

PUNCT_RE = re.compile(
    r"[\s\u3000·•\-—–－_~～`!！@#\$%^&*()（）\[\]【】{}｛｝\\|/、，,。\.：:；;？?'\"“”‘’《》〈〉<>「」『』…]+"
)


def norm_title(s):
    import html
    s = html.unescape(s or "")
    s = s.lower().replace("期刊网", "")
    return PUNCT_RE.sub("", s)


def title_sim(a, b):
    import difflib
    na, nb = norm_title(a), norm_title(b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    return difflib.SequenceMatcher(None, na, nb).ratio()


def parse_items(h):
    import html
    items = []
    for blk in re.split(r'<div class="clearfix list-item">', h)[1:]:
        m = re.search(r'href="/thesis/detail/(\d+)"', blk)
        if not m:
            continue
        mt = re.search(r'class="high_light"[^>]*href="/thesis/detail/\d+"[^>]*title="([^"]*)"', blk)
        ma = re.search(r"作者：(.*?)</li>", blk, re.S)
        md = re.search(r"发表时间：(\d{4}-\d{2}-\d{2})", blk)
        mj = re.search(r"出处：<a[^>]*>《?([^<]*)》?</a>", blk)
        items.append({
            "tid": m.group(1),
            "title": html.unescape(mt.group(1)).strip() if mt else "",
            "authors": re.sub(r"\s+", " ", html.unescape(
                re.sub(r"<[^>]+>", "", ma.group(1)))).strip() if ma else "",
            "date": md.group(1) if md else "",
            "journal": html.unescape(mj.group(1)).strip("《》") if mj else "",
        })
    return items


def pick(row, items, min_sim=0.92):
    best, best_sc = None, 0.0
    for it in items[:10]:
        sim = title_sim(row["title"], it["title"])
        if sim < min_sim:
            continue
        sc = sim
        if it.get("journal") and row.get("journal") and \
                norm_title(it["journal"])[:6] in norm_title(row["journal"]):
            sc += 0.05
        if it.get("date") and row.get("published") and it["date"][:4] == row["published"][:4]:
            sc += 0.02
        if sim == 1.0:
            sc += 0.05
        if sc > best_sc:
            best_sc, best = sc, it
    return best


# ---------------------------------------------------------------- HTTP
def api(path, payload=None, timeout=120):
    data = None
    headers = {"Authorization": "Bearer " + TOKEN,
               "Accept": "application/json", "User-Agent": "qk-batch"}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    last = None
    for base in (VPS_LIST or [VPS]):
        try:
            rq = urllib.request.Request(base + path, data=data, headers=headers,
                                        method="POST" if data is not None else "GET")
            with urllib.request.urlopen(rq, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception as e:
            last = "%s @ %s" % (type(e).__name__, base.split("//")[-1][:24])
            print("  api fail %s %s" % (path, last))
            continue
    raise RuntimeError("all endpoints failed %s: %s" % (path, last))


def api_put_raw(pid, title, tid, body, authors="", journal="", date="", source="qikanchina", timeout=180):
    """原始 PDF 直传（无 base64 膨胀、不经 JSON 解析）。多端点自动切换。
    pid=0 表示新论文，VPS 侧自动插入 paper 表。"""
    from urllib.parse import quote
    q = ("pid=%d&title=%s&tid=%s&authors=%s&journal=%s&date=%s&source=%s"
         % (pid, quote(title or ""), quote(str(tid or "")),
            quote(authors or ""), quote(journal or ""), quote(date or ""), quote(source or "")))
    last = None
    for base in (VPS_LIST or [VPS]):
        try:
            rq = urllib.request.Request(
                base + "/put?" + q, data=body,
                headers={"Authorization": "Bearer " + TOKEN,
                         "Content-Type": "application/pdf",
                         "Accept": "application/json", "User-Agent": "qk-batch"},
                method="POST")
            with urllib.request.urlopen(rq, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception as e:
            last = "%s @ %s" % (type(e).__name__, base.split("//")[-1][:24])
            print("  put endpoint fail: %s" % last)
            continue
    raise RuntimeError("all endpoints failed: %s" % last)


def api_check(title, timeout=30):
    """检查库里是否已有该标题。返回 True=已有。"""
    from urllib.parse import quote
    last = None
    for base in (VPS_LIST or [VPS]):
        try:
            rq = urllib.request.Request(
                base + "/check?title=" + quote(title or ""),
                headers={"Authorization": "Bearer " + TOKEN,
                         "Accept": "application/json", "User-Agent": "qk-batch"},
                method="GET")
            with urllib.request.urlopen(rq, timeout=timeout) as r:
                d = json.loads(r.read().decode("utf-8"))
                return d.get("exists", False)
        except Exception as e:
            last = "%s @ %s" % (type(e).__name__, base.split("//")[-1][:24])
            print("  check fail: %s" % last)
            continue
    raise RuntimeError("all check endpoints failed: %s" % last)


# ---------------------------------------------------------------- 主流程
def main():
    if not VPS:
        print("QK_VPS not set")
        return 2
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            headless=True,
            args=["--disable-blink-features=AutomationControlled",
                  "--no-sandbox", "--disable-dev-shm-usage"])
        ctx = browser.new_context(
            user_agent=UA, locale="zh-CN",
            viewport={"width": 1366, "height": 900},
            timezone_id="Asia/Shanghai")
        ctx.add_init_script(STEALTH)
        page = ctx.new_page()

        def pass_gate():
            page.goto("https://www.qikanchina.com/", wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(1200)
            if "安全访问确认" in (page.title() or ""):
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
                    page.wait_for_timeout(1200)
            return "安全访问确认" not in (page.title() or "")

        if not pass_gate():
            print("gate failed")
            browser.close()
            return 1
        print("gate passed:", page.title())

        stats = {"ok": 0, "nomatch": 0, "pdf_fail": 0, "err": 0, "sizes": [],
                 "skip_exist": 0, "keyword": KEYWORD}
        trace = []

        if KEYWORD:
            # ===== 关键词模式：用关键词搜期刊网新论文（自动翻页）=====
            print("KEYWORD mode: %s" % KEYWORD)
            all_cands = []
            for pg in range(1, 11):  # 最多翻 10 页
                url = "https://www.qikanchina.com/search/lw?q=%s&t=0" % urllib.parse.quote(KEYWORD)
                if pg > 1:
                    url += "&page=%d" % pg
                page.goto(url, wait_until="domcontentloaded", timeout=60000)
                page.wait_for_timeout(1200)
                if "安全访问确认" in (page.title() or ""):
                    if not pass_gate():
                        print("gate lost at page %d" % pg)
                        break
                    page.goto(url, wait_until="domcontentloaded", timeout=60000)
                    page.wait_for_timeout(1200)
                cands = parse_items(page.content())
                print("  page %d: %d items" % (pg, len(cands)))
                if not cands:
                    break
                all_cands.extend(cands)
                if len(cands) < 10:  # 最后一页
                    break
                time.sleep(1)
            cands = all_cands
            print("keyword search total: %d items" % len(cands))

            for i, cand in enumerate(cands, 1):
                title = cand["title"]
                if not title:
                    continue
                try:
                    if api_check(title):
                        stats["skip_exist"] += 1
                        print("[%d/%d] skip(exists) %s" % (i, len(cands), title[:30]))
                        time.sleep(GAP)
                        continue

                    pdf_url = "https://www.qikanchina.com/thesis/pdf/%s?action=view" % cand["tid"]
                    detail = "https://www.qikanchina.com/thesis/detail/%s" % cand["tid"]
                    r = ctx.request.get(pdf_url, headers={
                        "Referer": detail, "Accept": "application/pdf,*/*"}, timeout=90000)
                    body = r.body()
                    if r.status != 200 or not body.startswith(b"%PDF") or len(body) < 30000:
                        stats["pdf_fail"] += 1
                        print("[%d/%d] pdf_fail %s %d %s" % (i, len(cands), r.status, len(body), title[:30]))
                        trace.append({"title": title, "r": "pdf_fail", "tid": cand["tid"]})
                        time.sleep(GAP)
                        continue

                    res = {}
                    last_err = ""
                    for attempt in range(3):
                        try:
                            res = api_put_raw(0, title, cand["tid"], body,
                                             authors=cand.get("authors", ""),
                                             journal=cand.get("journal", ""),
                                             date=cand.get("date", ""))
                            if res.get("ok"):
                                break
                            last_err = str(res.get("err"))[:120]
                        except Exception as e:
                            last_err = "%s: %s" % (type(e).__name__, str(e)[:100])
                        trace.append({"title": title, "r": "put_retry%d" % attempt, "n": last_err})
                        print("[%d/%d] put retry%d %s" % (i, len(cands), attempt, last_err))
                        time.sleep(6 * (attempt + 1))
                    if res.get("ok"):
                        stats["ok"] += 1
                        stats["sizes"].append(len(body))
                        print("[%d/%d] OK(new) %dB %s" % (i, len(cands), len(body), title[:30]))
                        trace.append({"title": title, "r": "ok", "tid": cand["tid"], "bytes": len(body)})
                    else:
                        stats["err"] += 1
                        print("[%d/%d] put fail %s" % (i, len(cands), res.get("err")))
                        trace.append({"title": title, "r": "put_fail", "n": str(res.get("err"))[:120]})
                    time.sleep(GAP)
                except Exception as e:
                    stats["err"] += 1
                    print("[%d/%d] EXC %s: %s" % (i, len(cands), type(e).__name__, str(e)[:120]))
                    time.sleep(3)

            browser.close()
            sizes = stats.pop("sizes")
            stats["avg_kb"] = round(sum(sizes) / len(sizes) / 1024) if sizes else 0
            print("SUMMARY", json.dumps(stats, ensure_ascii=False))
            out = "data/gh_fetch/qkbatch_%s.json" % JOB
            try:
                os.makedirs(os.path.dirname(out), exist_ok=True)
                open(out, "w", encoding="utf-8").write(json.dumps(
                    {"job": JOB, "stats": stats, "trace": trace}, ensure_ascii=False, indent=1))
                if TOKEN:
                    api_put = "https://api.github.com/repos/%s/contents/%s" % (REPO, out)
                    sha = ""
                    try:
                        rq = urllib.request.Request(api_put, headers={
                            "Authorization": "Bearer " + TOKEN,
                            "Accept": "application/vnd.github+json", "User-Agent": "qk-batch"})
                        with urllib.request.urlopen(rq, timeout=30) as r:
                            sha = json.loads(r.read().decode()).get("sha", "")
                    except Exception:
                        pass
                    payload = {"message": "qk keyword %s %s" % (JOB, json.dumps(stats)),
                               "content": base64.b64encode(open(out, "rb").read()).decode()}
                    if sha:
                        payload["sha"] = sha
                    rq = urllib.request.Request(api_put, data=json.dumps(payload).encode(), headers={
                        "Authorization": "Bearer " + TOKEN,
                        "Accept": "application/vnd.github+json",
                        "Content-Type": "application/json", "User-Agent": "qk-batch"}, method="PUT")
                    with urllib.request.urlopen(rq, timeout=60) as r:
                        print("committed", r.status)
            except Exception as e:
                print("commit result failed:", e)
            return 0

        # ===== 队列模式：从 /queue 领 pid 补已有条目 =====
        try:
            q = api("/queue?n=%d&job=%s" % (N, JOB))
        except Exception as e:
            print("queue error:", e)
            browser.close()
            return 1
        items = q.get("items") or []
        print("queue=%d" % len(items))
        if not items:
            browser.close()
            return 0
        for i, row in enumerate(items, 1):
            pid = row["pid"]
            try:
                page.goto("https://www.qikanchina.com/search/lw?q=%s&t=0"
                          % urllib.parse.quote(row["title"]), wait_until="domcontentloaded",
                          timeout=60000)
                page.wait_for_timeout(900)
                if "安全访问确认" in (page.title() or ""):
                    if not pass_gate():
                        print("[%d/%d] gate lost, abort" % (i, len(items)))
                        break
                    page.goto("https://www.qikanchina.com/search/lw?q=%s&t=0"
                              % urllib.parse.quote(row["title"]), wait_until="domcontentloaded",
                              timeout=60000)
                    page.wait_for_timeout(900)
                cands = parse_items(page.content())
                cand = pick(row, cands)
                if not cand:
                    api("/mark", {"pid": pid, "status": "nomatch",
                                  "note": "items=%d" % len(cands)})
                    stats["nomatch"] += 1
                    trace.append({"pid": pid, "r": "nomatch", "n": "items=%d" % len(cands)})
                    print("[%d/%d] nomatch items=%d %s" % (i, len(items), len(cands), row["title"][:30]))
                    time.sleep(GAP)
                    continue

                pdf_url = "https://www.qikanchina.com/thesis/pdf/%s?action=view" % cand["tid"]
                detail = "https://www.qikanchina.com/thesis/detail/%s" % cand["tid"]
                r = ctx.request.get(pdf_url, headers={
                    "Referer": detail, "Accept": "application/pdf,*/*"}, timeout=90000)
                body = r.body()
                if r.status != 200 or not body.startswith(b"%PDF") or len(body) < 30000:
                    stats["pdf_fail"] += 1
                    api("/mark", {"pid": pid, "status": "error",
                                  "note": "pdf status=%s bytes=%d tid=%s"
                                          % (r.status, len(body), cand["tid"])})
                    print("[%d/%d] pdf_fail %s %d" % (i, len(items), r.status, len(body)))
                    trace.append({"pid": pid, "r": "pdf_fail", "tid": cand["tid"],
                                  "n": "status=%s bytes=%d" % (r.status, len(body))})
                    time.sleep(GAP)
                    continue

                res = {}
                last_err = ""
                for attempt in range(3):
                    try:
                        res = api_put_raw(pid, row["title"], cand["tid"], body)
                        if res.get("ok"):
                            break
                        last_err = str(res.get("err"))[:120]
                    except Exception as e:
                        last_err = "%s: %s" % (type(e).__name__, str(e)[:100])
                    trace.append({"pid": pid, "r": "put_retry%d" % attempt,
                                  "n": last_err, "bytes": len(body)})
                    print("[%d/%d] put retry%d %s" % (i, len(items), attempt, last_err))
                    time.sleep(6 * (attempt + 1))
                if res.get("ok"):
                    stats["ok"] += 1
                    stats["sizes"].append(len(body))
                    trace.append({"pid": pid, "r": "ok", "tid": cand["tid"], "bytes": len(body)})
                    print("[%d/%d] OK pid=%s %dB sim-cand=%s"
                          % (i, len(items), pid, len(body), cand["title"][:24]))
                else:
                    stats["err"] += 1
                    trace.append({"pid": pid, "r": "put_fail", "tid": cand["tid"],
                                  "n": str(res.get("err"))[:120]})
                    print("[%d/%d] put fail %s" % (i, len(items), res.get("err")))
                time.sleep(GAP)
            except Exception as e:
                stats["err"] += 1
                trace.append({"pid": pid, "r": "exc", "n": "%s: %s" % (type(e).__name__, str(e)[:120])})
                print("[%d/%d] EXC %s: %s" % (i, len(items), type(e).__name__, str(e)[:120]))
                time.sleep(3)

        browser.close()

    sizes = stats.pop("sizes")
    stats["avg_kb"] = round(sum(sizes) / len(sizes) / 1024) if sizes else 0
    print("SUMMARY", json.dumps(stats, ensure_ascii=False))

    out = "data/gh_fetch/qkbatch_%s.json" % JOB
    try:
        os.makedirs(os.path.dirname(out), exist_ok=True)
        open(out, "w", encoding="utf-8").write(json.dumps(
            {"job": JOB, "stats": stats, "trace": trace}, ensure_ascii=False, indent=1))
        if TOKEN:
            api_put = "https://api.github.com/repos/%s/contents/%s" % (REPO, out)
            sha = ""
            try:
                rq = urllib.request.Request(api_put, headers={
                    "Authorization": "Bearer " + TOKEN,
                    "Accept": "application/vnd.github+json", "User-Agent": "qk-batch"})
                with urllib.request.urlopen(rq, timeout=30) as r:
                    sha = json.loads(r.read().decode()).get("sha", "")
            except Exception:
                pass
            payload = {"message": "qk batch %s %s" % (JOB, json.dumps(stats)),
                       "content": base64.b64encode(open(out, "rb").read()).decode()}
            if sha:
                payload["sha"] = sha
            rq = urllib.request.Request(api_put, data=json.dumps(payload).encode(), headers={
                "Authorization": "Bearer " + TOKEN,
                "Accept": "application/vnd.github+json",
                "Content-Type": "application/json", "User-Agent": "qk-batch"}, method="PUT")
            with urllib.request.urlopen(rq, timeout=60) as r:
                print("committed", r.status)
    except Exception as e:
        print("commit result failed:", e)
    return 0


if __name__ == "__main__":
    sys.exit(main())
