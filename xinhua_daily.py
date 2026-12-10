# -*- coding: utf-8 -*-
"""
新华社每日简报 · 单文件版
流程：抓首页列表 -> 并发进详情页 -> 时间过滤 + 标题去重 -> DeepSeek 逐条总结
      -> 拼 HTML 邮箱 -> 163 SMTP_SSL 发信 -> 本地存档 briefs/YYYY-MM-DD.json

设计原则：降级优先于报错。任何单点失败都用兜底值继续往下走，
         只有「完全抓不到新闻」和「邮件发不出去」才会终止流程。

依赖：requests, beautifulsoup4   （pip install -r requirements.txt）
"""
import os
import re
import json
import time
import smtplib
import datetime
import concurrent.futures as cf
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart

import requests
from bs4 import BeautifulSoup

# ==================== 配置区（一般不用改） ====================
SMTP_HOST = os.getenv("SMTP_HOST", "smtp.163.com")
SMTP_PORT = int(os.getenv("SMTP_PORT", "465"))
SMTP_USER = os.getenv("SMTP_USER", "")
SMTP_PASS = os.getenv("SMTP_PASS", "")
MAIL_FROM = os.getenv("MAIL_FROM", SMTP_USER)   # 必须与 SMTP_USER 一致，否则 163 拒收
MAIL_TO   = os.getenv("MAIL_TO", "")

DEEPSEEK_API_KEY = os.getenv("DEEPSEEK_API_KEY", "")
DEEPSEEK_URL     = "https://api.deepseek.com/v1/chat/completions"

HOME_URL       = "https://www.news.cn/"     # 抓取入口
MAX_CANDIDATES = 40        # 首页最多取多少条候选链接（越大越慢）
MAX_ITEMS      = 15        # 邮件里最多放几条
MAX_DAYS       = 2         # 只保留近 N 天的新闻（含今天）
MAX_BODY_CHARS = 1500      # 送给大模型的正文上限，省 token 也提速
WORKERS        = 5         # 详情页并发数，5 比较温和，不容易被反爬
SAVE_LOCAL     = True      # 是否落一份 briefs/日期.json 存档
DEBUG_RAW      = False     # True=把大模型原始返回写进 _debug_raw.txt（排查"像没调模型"时用）

HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) "
                   "Chrome/120.0 Safari/537.36"),
    "Accept-Language": "zh-CN,zh;q=0.9",
}
# ================== 配置区结束，下面一般不用动 ==================


# ---------------- 通用小工具 ----------------
def clean_text(s):
    """去掉 JS 残留的 pagebreak 标记，并把连续空白压成单个空格"""
    s = re.sub(r"\s*pagebreak\s*", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def http_get(url, timeout=15, retries=1):
    """带一次重试的 GET。失败返回 None，不抛异常——调用方自己决定怎么降级"""
    for i in range(retries + 1):
        try:
            r = requests.get(url, headers=HEADERS, timeout=timeout)
            r.encoding = r.apparent_encoding or "utf-8"
            return r
        except Exception as e:
            if i == retries:
                print(f"[warn] GET fail {url}: {type(e).__name__}")
                return None
            time.sleep(1)
    return None


# ---------------- 1. 首页：拿候选链接 ----------------
def fetch_candidates(limit=MAX_CANDIDATES):
    """
    从首页所有 <a> 里筛出「看起来像新闻详情页」的链接。
    这里故意不用 CSS 选择器定位列表容器——首页改版频繁，class 名会变；
    但 URL 格式由后端路由决定，几乎不变，所以用正则匹配 URL 最抗改版。
    """
    r = http_get(HOME_URL, timeout=20, retries=1)
    if r is None:
        return []
    soup = BeautifulSoup(r.text, "html.parser")

    items, seen = [], set()
    for a in soup.find_all("a", href=True):
        title = a.get_text(strip=True)
        href = a["href"].strip()
        # 过滤导航文字（"更多""详情"之类）和非详情页链接
        if len(title) < 8 or not re.search(r"/\d{6,}", href):
            continue
        if href.startswith("//"):
            href = "https:" + href
        elif href.startswith("/"):
            href = "https://www.news.cn" + href
        if not href.startswith("http") or "news.cn" not in href:
            continue
        if href in seen:          # 首页多个推荐位常放同一链接
            continue
        seen.add(href)
        items.append((title, href))
        if len(items) >= limit:
            break
    return items


# ---------------- 2. 详情页：抠 标题 / 时间 / 正文 ----------------
def parse_pub_date(pub):
    """从各种写法的日期字符串里抠出 date 对象，抠不到返回 None"""
    if not pub:
        return None
    m = re.search(r"(20\d{2})[-年./](\d{1,2})[-月./](\d{1,2})", pub)
    if not m:
        return None
    try:
        return datetime.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


def fetch_detail(link):
    """返回 (发布时间字符串, 正文)。单条失败返回 ('', '')，不影响其他条目"""
    r = http_get(link, timeout=12, retries=1)
    if r is None:
        return "", ""
    soup = BeautifulSoup(r.text, "html.parser")

    # 2.1 发布时间：先找标准 meta 标签，找不到再从整页文本里正则硬抠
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

    # 2.2 正文：按容器优先级找，全找不到就用整页
    node = None
    for sel in ["#detail", ".detail", "article",
                ".article-content", "#content", ".content"]:
        n = soup.select_one(sel)
        if n and len(n.get_text(strip=True)) > 30:
            node = n
            break
    if node is None:
        node = soup

    # 只保留 >10 字的 <p>，顺手去掉"分享到：""责任编辑：XXX"这类碎片，并按前 80 字去重
    seen, paras = set(), []
    for p in node.find_all("p"):
        t = clean_text(p.get_text())
        if len(t) < 10 or t[:80] in seen:
            continue
        seen.add(t[:80])
        paras.append(t)

    return pub, " ".join(paras)[:MAX_BODY_CHARS * 4]


# ---------------- 3. 大模型总结 ----------------
def summarize(title, body):
    """
    调 DeepSeek 把一条新闻压到 200 字内。任何失败都降级：
    Key 没配 / 正文太短 -> 直接用原文前 200 字；网络或余额问题 -> 重试 2 次后降级。
    摘要是锦上添花，邮件才是必需品，所以这里绝不向上抛异常。
    """
    fallback = body[:200] + ("…" if len(body) > 200 else "")
    if not DEEPSEEK_API_KEY or len(body) < 50:
        return fallback

    payload = {
        "model": "deepseek-chat",
        "messages": [
            {"role": "system",
             "content": "你是新闻编辑。用不超过200字的中文概括下面这篇新闻，"
                        "保留关键人物、事件、时间、地点和结果。直接给正文，"
                        "不要写「以下是摘要」之类的开场白，不要评论、不要扩写。"},
            {"role": "user", "content": f"标题：{title}\n\n正文：{body[:MAX_BODY_CHARS]}"}
        ],
        "max_tokens": 320,
        "temperature": 0.3,
        "stream": False,
    }

    key_state = "已配置" if DEEPSEEK_API_KEY else "【空！本条将走降级】"
    body_len = len(body[:MAX_BODY_CHARS])
    print(f"[ai] 调用 DeepSeek：{title[:24]}... 正文{body_len}字 | Key {key_state}")
    for i in range(3):
        try:
            r = requests.post(DEEPSEEK_URL,
                              headers={"Authorization": f"Bearer {DEEPSEEK_API_KEY}",
                                       "Content-Type": "application/json"},
                              json=payload, timeout=30)
            if r.status_code == 200:
                out = r.json()["choices"][0]["message"]["content"].strip()
                if DEBUG_RAW:
                    with open("_debug_raw.txt", "a", encoding="utf-8") as f:
                        f.write(f"=== {title}\n{out}\n\n")
                return out
            if r.status_code in (401, 402):
                # 401=Key 错，402=余额不足，重试再多次也不会变，直接降级
                print(f"[warn] deepseek auth/quota {r.status_code}，本条降级原文"
                      + ("（404 通常是模型名写错）" if r.status_code == 404 else ""))
                return fallback
            time.sleep(2 ** i)          # 429/5xx 才值得退避重试
        except Exception as e:
            if i == 2:
                print(f"[warn] summarize fail after retry: {type(e).__name__}")
                return fallback
            time.sleep(2 ** i)
    return fallback


# ---------------- 4. 邮件正文 ----------------
def esc(s):
    """转义 HTML 特殊字符，防止标题里的引号/尖括号把结构撑坏"""
    return (str(s).replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


def build_html(items, today):
    rows = ""
    for i, it in enumerate(items, 1):
        rows += f"""
        <li style="margin-bottom:18px;list-style:none">
          <div style="font-size:16px;line-height:1.5">
            <b>{i}. <a href="{esc(it['link'])}" style="color:#1a4fa0;text-decoration:none"
                      target="_blank">{esc(it['title'])}</a></b>
          </div>
          <div style="color:#999;font-size:12px;margin-top:3px">发布时间：{esc(it['pub'])}</div>
          <div style="color:#333;font-size:14px;margin-top:5px;line-height:1.7">{esc(it['summary'])}</div>
        </li>"""
    return f"""<html><body style="font-family:-apple-system,'Microsoft YaHei',sans-serif;
        max-width:680px;margin:0 auto;padding:16px">
      <h2 style="border-bottom:2px solid #c00;padding-bottom:8px">新华社每日简报 · {today}</h2>
      <ul style="padding:0">{rows}</ul>
      <p style="color:#aaa;font-size:11px;margin-top:20px">
        本邮件由 GitHub Actions + DeepSeek 自动生成，点击标题可阅读原文</p>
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
    """发信。缺变量直接跳过；535/550 单独提示，不重试（凭证问题重试也没用）"""
    if not (SMTP_USER and SMTP_PASS and MAIL_TO):
        print("skip mail: 缺少 SMTP_USER / SMTP_PASS / MAIL_TO")
        return False
    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = MAIL_FROM
    msg["To"] = MAIL_TO
    msg.attach(MIMEText(text, "plain", "utf-8"))
    msg.attach(MIMEText(html, "html", "utf-8"))
    try:
        with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=30) as s:
            s.login(SMTP_USER, SMTP_PASS)
            s.sendmail(MAIL_FROM, [x.strip() for x in MAIL_TO.split(",")], msg.as_string())
        print("mail sent ->", MAIL_TO)
        return True
    except smtplib.SMTPAuthenticationError as e:
        code = e.smtp_code if hasattr(e, "smtp_code") else "?"
        if code == 550:
            print("mail auth failed 550：先核对 SMTP_USER 邮箱地址拼写，再查 IMAP/SMTP 服务是否开启")
        else:
            print("mail auth failed 535：授权码错或已失效，去 163 重新生成 16 位授权码")
        return False
    except Exception as e:
        print(f"mail failed: {type(e).__name__}: {e}")
        return False


def save_local(items, today_str):
    if not SAVE_LOCAL:
        return
    os.makedirs("briefs", exist_ok=True)
    path = os.path.join("briefs", f"{today_str}.json")
    data = [{"title": i["title"], "url": i["link"],
             "pub_time": i["pub"], "summary": i["summary"]} for i in items]
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    print(f"saved -> {path}")


# ---------------- 5. 主流程 ----------------
def main():
    today = datetime.datetime.now().date()
    today_str = today.strftime("%Y-%m-%d")

    candidates = fetch_candidates(MAX_CANDIDATES)
    print(f"got {len(candidates)} candidates")
    if not candidates:
        print("首页无候选（可能改版或网络异常），本次退出")
        return

    # 5.1 并发抓详情（串行 40 条约 30 秒，并发 5 线程约 8 秒）
    details = [None] * len(candidates)
    with cf.ThreadPoolExecutor(max_workers=WORKERS) as ex:
        futs = {ex.submit(fetch_detail, link): i for i, (_, link) in enumerate(candidates)}
        for fu in cf.as_completed(futs):
            details[futs[fu]] = fu.result()

    # 5.2 过滤 + 去重
    items, dropped, seen_title = [], 0, set()
    for (title, link), (pub, body) in zip(candidates, details):
        d = parse_pub_date(pub)
        if d is None or (today - d).days > MAX_DAYS - 1:
            dropped += 1
            continue
        key = re.sub(r"[^\w\u4e00-\u9fa5]", "", title)[:12]   # 同事件多稿去重
        if len(key) >= 6 and key in seen_title:
            dropped += 1
            continue
        seen_title.add(key)
        items.append({"title": title, "link": link, "pub": pub,
                      "body": body, "summary": "", "_d": d})
        if len(items) >= MAX_ITEMS:
            break

    print(f"kept={len(items)}, dropped={dropped}")
    if not items:
        print("no fresh items, skip")
        return

    # 5.3 逐条总结（失败已内部降级，不会再抛异常）
    for it in items:
        it["summary"] = summarize(it["title"], it["body"])
        print(f"  [ok] {it['_d']} | {it['title'][:24]} | {len(it['summary'])}字")

    items.sort(key=lambda x: (x["_d"], x["pub"]), reverse=True)

    # 5.4 存档 + 发信
    save_local(items, today_str)
    send_mail(f"新华社每日简报 {today_str}（AI 总结 {len(items)} 条）",
              build_html(items, today_str),
              build_text(items, today_str))


if __name__ == "__main__":
    main()
