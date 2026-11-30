import os
import smtplib
from email.mime.text import MIMEText
from email.header import Header
import requests
from bs4 import BeautifulSoup

XINHUA_URL = "http://www.news.cn/"
LLM_API_KEY = os.getenv("LLM_API_KEY")
LLM_BASE_URL = os.getenv("LLM_BASE_URL", "https://api.deepseek.com/v1")
LLM_MODEL = os.getenv("LLM_MODEL", "deepseek-chat")

def fetch_news():
    r = requests.get(XINHUA_URL, timeout=15)
    r.encoding = r.apparent_encoding
    soup = BeautifulSoup(r.text, "html.parser")
    items = []
    for a in soup.select("a"):
        title = a.get_text(strip=True)
        href = a.get("href", "")
        if len(title) >= 8 and href.startswith("http"):
            items.append((title, href))
        if len(items) >= 15:
            break
    return items

def summarize(items):
    if not LLM_API_KEY:
        return "\n".join(f"- {t} ({u})" for t, u in items)
    text = "\n".join(f"{i+1}. {t}" for i, (t, _) in enumerate(items))
    resp = requests.post(
        f"{LLM_BASE_URL.rstrip('/')}/chat/completions",
        headers={"Authorization": f"Bearer {LLM_API_KEY}", "Content-Type": "application/json"},
        json={
            "model": LLM_MODEL,
            "messages": [
                {"role": "system", "content": "把以下新华社新闻标题整理成中文每日简报，每条一句话。"},
                {"role": "user", "content": text}
            ],
            "temperature": 0.3
        },
        timeout=60
    )
    resp.raise_for_status()
    return resp.json()["choices"][0]["message"]["content"]

def send_mail(content):
    mf = os.getenv("MAIL_FROM")
    mt = os.getenv("MAIL_TO")
    host = os.getenv("SMTP_HOST")
    port = int(os.getenv("SMTP_PORT", "465"))
    user = os.getenv("SMTP_USER")
    pwd = os.getenv("SMTP_PASS")
    if not all([mf, mt, host, user, pwd]):
        print("邮件变量不全，跳过发信")
        return
    msg = MIMEText(content, "plain", "utf-8")
    msg["From"] = mf
    msg["To"] = mt
    msg["Subject"] = Header("新华社要闻简报", "utf-8")
    if port == 465:
        s = smtplib.SMTP_SSL(host, port, timeout=20)
    else:
        s = smtplib.SMTP(host, port, timeout=20)
        s.starttls()
    s.login(user, pwd)
    s.sendmail(mf, [mt], msg.as_string())
    s.quit()
    print("邮件已发送")

def main():
    items = fetch_news()
    content = summarize(items)
    print(content)
    send_mail(content)

if __name__ == "__main__":
    main()
