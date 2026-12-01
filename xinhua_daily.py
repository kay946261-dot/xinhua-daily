# -*- coding: utf-8 -*-
"""
新华社每日简报：抓取首页要闻 -> 进详情页补「发布时间 + 摘要」 -> 邮件发送
依赖：requests, beautifulsoup4（已写在 requirements.txt）
"""
import os
import re
import smtplib
import datetime
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart

import requests
from bs4 import BeautifulSoup

# ---------------- 配置（全部读环境变量 / GitHub Secrets） ----------------
SMTP_HOST = os.getenv("SMTP_HOST", "smtp.163.com")
SMTP_PORT = int(os.getenv("SMTP_PORT", "465"))
SMTP_USER = os.getenv("SMTP_USER", "")
SMTP_PASS = os.getenv("SMTP_PASS", "")
MAIL_FROM = os.getenv("MAIL_FROM", SMTP_USER)
MAIL_TO   = os.getenv("MAIL_TO", "")

HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) "
                   "Chrome/120.0 Safari/537.36"),
    "Accept-Language": "zh-CN,zh;q=0.9",
}

HOME_URL = "https://www.news.cn/"          # 新华网首页
MAX_ITEMS = 100                             # 最多推送条数
DETAIL_TIMEOUT = 10
SUMMARY_LEN = 1000                          # 摘要字数


# ---------------- 1. 抓首页列表：[(title, link), ...] ----------------
def fetch_list(limit=MAX_ITEMS):
    r = requests.get(HOME_URL, headers=HEADERS, timeout=15)
    r.encoding = r.apparent_encoding
    soup = BeautifulSoup(r.text, "html.parser")

    items, seen = [], set()
    for a in soup.find_all("a", href=True):
        title = a.get_text(strip=True)
        href = a["href"].strip()
        # 只要详情页链接，长度太短/导航类的跳过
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


# ---------------- 2. 进详情页：发布时间 + 正文摘要 ----------------
def fetch_detail(link, timeout=DETAIL_TIMEOUT):
    try:
        r = requests.get(link, headers=HEADERS, timeout=timeout)
        r.encoding = r.apparent_encoding
        soup = BeautifulSoup(r.text, "html.parser")

        # 发布时间：meta 优先 -> 常见 class -> 正则兜底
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

        # 正文摘要：优先正文容器里的前几段
        body = ""
        for sel in ["#detail", ".detail", "article",
                    ".article-content", "#content", ".content"]:
            node = soup.select_one(sel)
            if node:
                ps = [p.get_text(strip=True) for p in node.find_all("p")]
                ps = [p for p in ps if len(p) > 10]
                body = " ".join(ps)
                break
        if not body:
            ps = [p.get_text(strip=True) for p in soup.find_all("p")]
            ps = [p for p in ps if len(p) > 10]
            body = " ".join(ps)
        body = body[:SUMMARY_LEN]

        return pub or "—", (body or "（无摘要）")
    except Exception as e:
        print(f"[warn] detail fail {link}: {e}")
        return "—", "（无摘要）"


# ---------------- 3. 拼邮件正文 ----------------
def build_html(items, today):
    rows = ""
    for i, it in enumerate(items, 1):
        rows += f"""
        <li style="margin-bottom:16px;list-style:none;padding-left:0">
          <div style="font-size:15px">
            <b>{i}. <a href="{it['link']}" style="color:#1a4fa0;text-decoration:none">{it['title']}</a></b>
          </div>
          <div style="color:#999;font-size:12px;margin-top:2px">发布时间：{it['pub']}</div>
          <div style="color:#333;font-size:13px;margin-top:4px;line-height:1.6">{it['summary']}…</div>
        </li>"""
    return f"""<html><body style="font-family:-apple-system,'Microsoft YaHei',sans-serif;max-width:680px;margin:0 auto;padding:16px">
      <h2 style="border-bottom:2px solid #c00;padding-bottom:8px">新华社每日简报 · {today}</h2>
      <ul style="padding:0">{rows}</ul>
      <p style="color:#aaa;font-size:11px;margin-top:20px">本邮件由 GitHub Actions 自动发送</p>
    </body></html>"""


def build_text(items, today):
    lines = [f"新华社每日简报 · {today}", ""]
    for i, it in enumerate(items, 1):
        lines.append(f"{i}. {it['title']}")
        lines.append(f"   发布时间：{it['pub']}")
        lines.append(f"   摘要：{it['summary']}…")
        lines.append(f"   链接：{it['link']}")
        lines.append("")
    return "\n".join(lines)


# ---------------- 4. 发邮件 ----------------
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
    today = datetime.datetime.now().strftime("%Y-%m-%d")
    pairs = fetch_list()
    print(f"got {len(pairs)} items from home page")

    items = []
    for title, link in pairs:
        pub, summary = fetch_detail(link)
        items.append({"title": title, "link": link, "pub": pub, "summary": summary})
        print(f"  - {title[:30]} | {pub}")

    if not items:
        print("no items, skip")
        return

    html = build_html(items, today)
    text = build_text(items, today)
    send_mail(f"新华社每日简报 {today}", html, text)


if __name__ == "__main__":
    main()
