#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""期刊网（qikanchina）在 GitHub Actions 出口上的可达性探针。

背景：VPS / 家宽 / WARP 三条出口全被 qikanchina 按 IP+请求量封掉（纯文本 403
「访问异常,请稍后再试~」）。它的「安全访问确认」挑战页其实只是硬编码写一个
cookie：document.cookie="_guid1=a2ad...; path=/" 然后 reload，不校验真实点击。
所以理论上：换一个未被封的出口（Actions runner，Azure 机房）+ 直接带上这个
cookie，就能绕过去。

本脚本验证三件事，结果写 data/gh_fetch/<key>.json：
  probe1  无 cookie 抓首页    -> 应该是「安全访问确认」
  probe2  带 _guid1 cookie 抓首页 -> 应该变成正常首页
  probe3  带 cookie 抓 PDF   -> 应该以 %PDF 开头、尺寸合理
"""

import base64
import hashlib
import json
import os
import re
import sys
import urllib.request

KEY = os.environ["QK_KEY"]
URL = os.environ.get("QK_URL", "https://www.qikanchina.com/")
PDF = os.environ.get("QK_PDF", "")
COOKIE_VAL = os.environ.get("QK_GUID1", "")  # 留空则自动从挑战页提取
TOKEN = os.environ["GH_TOKEN"]
REPO = os.environ.get("GH_REPO", "qilin1991/friction-overseas")

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36"
)


def fetch(url, cookie=None, timeout=60, referer=None):
    h = {
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml,application/pdf;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Upgrade-Insecure-Requests": "1",
    }
    if cookie:
        h["Cookie"] = cookie
    if referer:
        h["Referer"] = referer
    req = urllib.request.Request(url, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.headers.get("content-type", ""), r.read()
    except Exception as e:
        code = getattr(e, "code", None)
        if code:
            try:
                return code, "", e.read()
            except Exception:
                return code, "", b""
        return 0, "", str(e).encode()


def title_of(raw):
    try:
        s = raw[:8192].decode("utf-8", "ignore")
    except Exception:
        return ""
    m = re.search(r"<title>(.*?)</title>", s, re.S)
    return (m.group(1) or "").strip()[:80] if m else ""


def probe(name, url, cookie=None, referer=None):
    st, ct, raw = fetch(url, cookie=cookie, referer=referer)
    out = {
        "name": name,
        "url": url,
        "status": st,
        "ctype": ct,
        "bytes": len(raw),
        "title": title_of(raw),
        "head": raw[:12].decode("latin-1", "ignore"),
        "sha1": hashlib.sha1(raw).hexdigest()[:16],
        "_raw": raw,
    }
    print("  [%s] status=%s bytes=%s title=%s head=%r" % (
        name, st, len(raw), out["title"], out["head"]))
    return out


def main():
    res = {"key": KEY, "ok": True}

    print("probe1: 无 cookie 首页")
    res["probe1"] = probe("naked_home", URL)

    # 「安全访问确认」页里的 _guid1 是服务端每次随机生成的（不是硬编码常量），
    # 必须从同一次响应里抓出来再带回去，且要同一出口 IP。
    guid = COOKIE_VAL
    if not guid:
        m = re.search(r"_guid1=([0-9a-fA-F]{16,})",
                      (res["probe1"].get("_raw") or b"").decode("utf-8", "ignore"))
        guid = m.group(1) if m else ""
    res["guid1"] = (guid[:12] + "…") if guid else ""
    print("guid1 =", res["guid1"])

    print("probe2: 带 _guid1 cookie 首页")
    res["probe2"] = probe("cookie_home", URL, cookie="_guid1=" + guid,
                          referer="https://www.qikanchina.com/")

    if PDF:
        print("probe3: 带 cookie 下 PDF")
        res["probe3"] = probe("pdf", PDF, cookie="_guid1=" + COOKIE_VAL,
                              referer="https://www.qikanchina.com/thesis/detail/"
                              + PDF.rsplit("/", 1)[-1].split("?")[0])

    res["passed"] = bool(
        res["probe2"]["status"] == 200
        and "安全访问确认" not in (res["probe2"]["title"] or "")
        and (not PDF or res["probe3"].get("head", "").startswith("%PDF"))
    )

    for v in res.values():
        if isinstance(v, dict):
            v.pop("_raw", None)

    out_path = "data/gh_fetch/%s.json" % KEY
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(res, f, ensure_ascii=False, indent=1)

    # commit 回仓库（VPS 用 api.github.com contents 读，这条通）
    body = open(out_path, "rb").read()
    api = "https://api.github.com/repos/%s/contents/%s" % (REPO, out_path)
    sha = ""
    try:
        rq = urllib.request.Request(api, headers={
            "Authorization": "Bearer " + TOKEN,
            "Accept": "application/vnd.github+json",
            "User-Agent": "qk-fetch",
        })
        with urllib.request.urlopen(rq, timeout=30) as r:
            sha = json.loads(r.read().decode()).get("sha", "")
    except Exception:
        sha = ""
    payload = {
        "message": "qk probe %s (passed=%s)" % (KEY, res["passed"]),
        "content": base64.b64encode(body).decode(),
    }
    if sha:
        payload["sha"] = sha
    rq = urllib.request.Request(api, data=json.dumps(payload).encode(), headers={
        "Authorization": "Bearer " + TOKEN,
        "Accept": "application/vnd.github+json",
        "Content-Type": "application/json",
        "User-Agent": "qk-fetch",
    }, method="PUT")
    try:
        with urllib.request.urlopen(rq, timeout=30) as r:
            print("committed", r.status)
    except Exception as e:
        print("commit failed:", e)
        return 2
    return 0 if res["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
