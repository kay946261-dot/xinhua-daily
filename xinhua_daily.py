# -*- coding: utf-8 -*-
"""
新华社每日简报（大模型总结版）
流程：抓首页列表 -> 进详情页取正文 -> DeepSeek 总结 -> 只留近 N 天 -> 发邮件
依赖：requests, beautifulsoup4
"""
import os
import re
import json
import smtplib
import datetime
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart

import requests
from bs4 import BeautifulSoup

# ---------------- 配置 ----------------
SMTP_HOST = os.getenv("SMTP_HOST", "smtp.163.com")
SMTP_PORT = int(os.getenv("SMTP_PORT", "465"))
SMTP_USER = os.getenv("SMTP_USER", "")
SMTP_PASS = os.getenv("SMTP_PASS", "")
MAIL_FROM = os.getenv("MAIL_FROM", SMTP_USER)
MAIL_TO   = os.getenv("MAIL_TO", "")

# ★ 大模型 API Key（从环境变量读，不用在这里填）
DEEPSEEK_API_KEY = os.getenv("DEEPSEEK_API_KEY", "")
DEEPSEEK_API_URL = "https://api.deepseek.com/v1/chat/completions"

HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) "
                   "Chrome/120.0 Safari/537.36"),
    "Accept-Language": "zh-CN,zh;q=0.9",
}

HOME_URL       = "https://www.news.cn/"
MAX_ITEMS      = 100
MAX_DAYS       = 2
DETAIL_TIMEOUT = 10
MAX_BODY_CHARS = 10000   # 喂给模型的正文上限


# ---------------- 工具 ----------------
def clean_text(s):
    s = re.sub(r"\s*pagebreak\s*", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def parse_pub_date(pub):
    if not pub:
        return None
    m = re.search(r"(20\d{2})[-年./](\d{1,2})[-月./](\d{1,2})", pub)
    if not m:
        return None
    try:
        return datetime.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


# ---------------- 1. 首页列表 ----------------
def fetch_list(limit=40):
    r = requests.get(HOME_URL, headers=HEADERS, timeout=15)
    r.encoding = r.apparent_encoding
    soup = BeautifulSoup(r.text, "html.parser")

    items, seen = [], set()
    for a in soup.find_all("a", href=True):
        title = a.get_text(strip=True)
        href = a["href"].strip()
        if len(title) < 8 or not re.search(r"/\d{6,}", href):
            continue
        if href.startswith("//"):
            href = "https:" + href
        elif href.startswith("/"):
            href = "https://www.news.cn" + href
        if not href.startswith("http") or "news.cn" not in href:
            continue
        if href in seen:
            continue
        seen.add(href)
        items.append((title, href))
        if len(items) >= limit:
            break
    return items


# ---------------- 2. 详情页：发布时间 + 正文 ----------------
def fetch_detail(link):
    try:
        session = requests.Session()
        session.headers.update(HEADERS)
        r = session.get(link, timeout=DETAIL_TIMEOUT)
        r.encoding = r.apparent_encoding
        soup = BeautifulSoup(r.text, "html.parser")

        # 发布时间
        pub = ""
        for attr, key in [("property", "article:published_time"),
                          ("name", "publishdate"),
                          ("name", "pubdate"),
                          ("name", "PubDate")]:
            m = soup.find("meta", attrs={attr: key})
            if m and m.get("content"):
                pub = m["content"].strip()
                break
        if not pub:
            for sel in ["span.time", ".head-line-time", ".publish-time",
                        ".source span", "span.date", ".time"]:
                tag = soup.select_one(sel)
                if tag and tag.get_text(strip=True):
                    pub = tag.get_text(strip=True)
                    break
        if not pub:
            m = re.search(
                r"(20\d{2}[-年./]\d{1,2}[-月./]\d{1,2}日?[\sT]*\d{1,2}:\d{2}(?::\d{2})?)",
                soup.get_text(" ", strip=True))
            if m:
                pub = m.group(1).strip()

        # 正文
        node = None
        for sel in ["#detail", ".detail", "article",
                    ".article-content", "#content", ".content"]:
            n = soup.select_one(sel)
            if n and len(n.get_text(strip=True)) > 30:
                node = n
                break
        if node is None:
            node = soup

        seen = set()
        paras = []
        for p in node.find_all("p"):
            t = clean_text(p.get_text())
            if len(t) < 10:
                continue
            key = t[:80]
            if key in seen:
                continue
            seen.add(key)
            paras.append(t)

        body = " ".join(paras)[:MAX_BODY_CHARS]
        return pub, body or ""

    except Exception as e:
        print(f"[warn] detail fail {link}: {e}")
        return "", ""


# ---------------- 3. 大模型总结 ----------------
def summarize(text):
    """调 DeepSeek 总结，失败自动降级用原文"""
    if not DEEPSEEK_API_KEY or len(text) < 50:
        return text

    payload = {
        "model": "deepseek-chat",
        "messages": [
            {"role": "system", "content": "你是一个新闻编辑，请把下面这篇新闻总结成 2-3 句中文，保留关键人物、事件和结果，不要加开场白。"},
            {"role": "user", "content": text}
        ],
        "max_tokens": 200,
        "temperature": 0.3,
    }

    try:
        r = requests.post(
            DEEPSEEK_API_URL,
            headers={
                "Authorization": f"Bearer {DEEPSEEK_API_KEY}",
                "Content-Type": "application/json"
            },
            json=payload,
            timeout=20
        )
        r.raise_for_status()
        result = r.json()
        return result["choices"][0]["message"]["content"].strip()
    except Exception as e:
        print(f"[warn] summarize fail: {e}")
        return text


# ---------------- 4. 邮件模板 ----------------
def build_html(items, today):
    rows = ""
    for i, it in enumerate(items, 1):
        rows += f"""
        <li style="margin-bottom:16px;list-style:none;padding-left:0">
          <div style="font-size:15px">
            <b>{i}. <a href="{it['link']}" style="color:#1a4fa0;text-decoration:none">{it['title']}</a></b>
          </div>
          <div style="color:#999;font-size:12px;margin-top:2px">发布时间：{it['pub']}</div>
          <div style="color:#333;font-size:13px;margin-top:4px;line-height:1.6">{it['summary']}</div>
        </li>"""
    return f"""<html><body style="font-family:-apple-system,'Microsoft YaHei',sans-serif;max-width:680px;margin:0 auto;padding:16px">
      <h2 style="border-bottom:2px solid #c00;padding-bottom:8px">新华社每日简报 · {today}</h2>
      <ul style="padding:0">{rows}</ul>
      <p style="color:#aaa;font-size:11px;margin-top:20px">本邮件由 GitHub Actions + DeepSeek 自动生成</p>
    </body></html>"""


def build_text(items, today):
    lines = [f"新华社每日简报 · {today}", ""]
    for i, it in enumerate(items, 1):
        lines += [f"{i}. {it['title']}",
                  f"   发布时间：{it['pub']}",
                  f"   摘要：{it['summary']}",
                  f"   链接：{it['link']}", ""]
    return "\n".join(lines)


def send_mail(subject, html, text):
    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = MAIL_FROM
    msg["To"] = MAIL_TO
    msg.attach(MIMEText(text, "plain", "utf-8"))
    msg.attach(MIMEText(html, "html", "utf-8"))
    with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT) as s:
        s.login(SMTP_USER, SMTP_PASS)
        s.sendmail(MAIL_FROM, [x.strip() for x in MAIL_TO.split(",")], msg.as_string())
    print("mail sent ->", MAIL_TO)


# ---------------- 主流程 ----------------
def main():
    today = datetime.datetime.now().date()
    today_str = today.strftime("%Y-%m-%d")

    candidates = fetch_list(limit=40)
    print(f"got {len(candidates)} candidates")

    items, dropped = [], 0
    for title, link in candidates:
        pub, body = fetch_detail(link)
        d = parse_pub_date(pub)
        if d is None or (today - d).days > MAX_DAYS - 1:
            dropped += 1
            continue

        # ★ 调大模型总结
        summary = summarize(body)

        items.append({"title": title, "link": link,
                      "pub": pub, "summary": summary, "_d": d})
        print(f"  [keep] {d} | {title[:24]}")

    items.sort(key=lambda x: (x["_d"], x["pub"]), reverse=True)
    items = items[:MAX_ITEMS]

    print(f"kept={len(items)}, dropped={dropped}")
    if not items:
        print("no fresh items, skip")
        return

    send_mail(f"新华社每日简报 {today_str}（AI 总结 {len(items)} 条）",
              build_html(items, today_str),
              build_text(items, today_str))


if __name__ == "__main__":
    main()
