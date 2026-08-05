#!/usr/bin/env python3
"""
RSS 每日简报生成器
- 读取 OPML 里的订阅源，抓取最近的新文章
- 英文文章用 Claude 翻译标题 + 生成中文摘要；中文文章直接摘要
- 按分类聚合，输出一份本地 HTML，双击打开即可看
用法：  python3 digest.py
"""

import os
import re
import sys
import json
import html
import time
import hashlib
import datetime as dt
from concurrent.futures import ThreadPoolExecutor, as_completed
from xml.etree import ElementTree as ET

import ssl
import urllib.request

import certifi
import feedparser

HERE = os.path.dirname(os.path.abspath(__file__))
SSL_CTX = ssl.create_default_context(cafile=certifi.where())
STATE_FILE = os.path.join(HERE, "state.json")
CLAUDE_SETTINGS = os.path.expanduser("~/.claude/settings.json")

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
      "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36")


# ----------------------------- 配置 -----------------------------

def load_env():
    """极简 .env 加载：把 KEY=VALUE 灌进 os.environ（不覆盖已存在的）。"""
    path = os.path.join(HERE, ".env")
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k, v = k.strip(), v.strip().strip('"').strip("'")
            os.environ.setdefault(k, v)


def cfg(key, default=None, cast=str):
    v = os.environ.get(key)
    if v is None or v == "":
        return default
    try:
        return cast(v)
    except (ValueError, TypeError):
        return default


def read_claude_settings_env():
    """读 cc-switch 写入 ~/.claude/settings.json 的 env 块（当前生效 provider）。"""
    try:
        with open(CLAUDE_SETTINGS, encoding="utf-8") as f:
            return (json.load(f).get("env") or {})
    except (OSError, json.JSONDecodeError):
        return {}


def resolve_credentials():
    """凭据优先级：真实环境变量 / .env  >  cc-switch 的 settings.json。
    返回 (auth_token, api_key, base_url, model)。"""
    s = read_claude_settings_env()

    def pick(key):
        return os.environ.get(key) or s.get(key)

    return (
        pick("ANTHROPIC_AUTH_TOKEN"),
        pick("ANTHROPIC_API_KEY"),
        pick("ANTHROPIC_BASE_URL"),
        pick("ANTHROPIC_MODEL"),
    )


def detect_model(base_url, token):
    """向 provider 的 /v1/models 要一个可用模型（cc-switch 各家 provider 模型名不同）。"""
    if not base_url or not token:
        return None
    try:
        req = urllib.request.Request(
            base_url.rstrip("/") + "/v1/models",
            headers={"Authorization": f"Bearer {token}", "x-api-key": token,
                     "anthropic-version": "2023-06-01"})
        with urllib.request.urlopen(req, timeout=20, context=SSL_CTX) as r:
            data = json.loads(r.read())
        models = data.get("data") or data.get("models") or []
        ids = [m.get("id") for m in models if m.get("id")]
        return ids[0] if ids else None
    except Exception:  # noqa: BLE001
        return None


# ----------------------------- OPML -----------------------------

def parse_opml(path):
    """返回 [(category, name, xml_url), ...]"""
    tree = ET.parse(path)
    feeds = []
    body = tree.find("body")

    def walk(node, category):
        for child in node.findall("outline"):
            xml_url = child.get("xmlUrl")
            name = child.get("text") or child.get("title") or "?"
            if xml_url:
                feeds.append((category, name, xml_url))
            else:
                # 分组节点，往下递归
                walk(child, name)

    walk(body, "未分类")
    return feeds


# --------------------------- 抓取与清洗 ---------------------------

def strip_html(raw):
    if not raw:
        return ""
    txt = re.sub(r"(?is)<(script|style).*?</\1>", "", raw)
    txt = re.sub(r"(?s)<[^>]+>", " ", txt)
    txt = html.unescape(txt)
    return re.sub(r"\s+", " ", txt).strip()


def entry_time(entry):
    for key in ("published_parsed", "updated_parsed"):
        t = entry.get(key)
        if t:
            try:
                return dt.datetime.fromtimestamp(time.mktime(t), dt.timezone.utc)
            except (OverflowError, ValueError):
                pass
    return None


def entry_id(entry, feed_url):
    raw = entry.get("id") or entry.get("link") or entry.get("title", "")
    return hashlib.sha1(f"{feed_url}|{raw}".encode("utf-8")).hexdigest()


def is_chinese(text):
    if not text:
        return False
    cjk = sum(1 for c in text if "一" <= c <= "鿿")
    return cjk >= 8 or (cjk / max(len(text), 1)) > 0.10


def fetch_feed(category, name, url, cutoff, max_items):
    """抓一个源，返回新文章列表（已按时间过滤）。异常不抛，返回空。
    自己用 certifi 的 CA 下载，绕开 python.org 版 Python 没装证书的坑。"""
    try:
        req = urllib.request.Request(
            url, headers={"User-Agent": UA, "Accept-Encoding": "identity"})
        with urllib.request.urlopen(req, timeout=30, context=SSL_CTX) as resp:
            raw = resp.read()
        parsed = feedparser.parse(raw)
    except Exception as e:  # noqa: BLE001
        print(f"  [warn] {name}: {e}", file=sys.stderr)
        return []

    items = []
    for e in parsed.entries:
        ts = entry_time(e)
        # 有时间戳就按 cutoff 过滤；没有时间戳的保留（靠 state 去重）
        if ts is not None and ts < cutoff:
            continue
        title = strip_html(e.get("title", "")).strip()
        link = e.get("link", "")
        if not title or not link:
            continue
        body = strip_html(e.get("summary", "") or
                          (e.get("content", [{}])[0].get("value", "") if e.get("content") else ""))
        items.append({
            "eid": entry_id(e, url),
            "category": category,
            "source": name,
            "title": title,
            "link": link,
            "body": body[:2000],
            "ts": ts,
        })
        if len(items) >= max_items:
            break
    return items


# --------------------------- Claude 处理 ---------------------------

SYSTEM_PROMPT = (
    "你是一个中文财经/科技资讯编辑，服务于关注 Crypto、AI、宏观和投资的读者。"
    "给你一批文章（可能中英混合），对每一篇：\n"
    "1) title_zh：中文标题。英文原标题要翻译成地道中文；中文标题可原样或轻微润色。\n"
    "2) summary_zh：2-3 句中文摘要，突出对投资者/从业者有价值的信息点，不要空话套话。\n"
    "3) importance：1-5 的重要性打分（5=重大信号，1=日常噪音），基于对投资/行业的影响。\n"
    "只输出一个 JSON 数组，元素为 {\"id\":..,\"title_zh\":..,\"summary_zh\":..,\"importance\":..}，"
    "id 必须原样回传。不要输出任何多余文字或 markdown 代码块标记。"
)


def call_claude(client, model, batch):
    # 用整数下标当 id，模型回传数字比回传长哈希可靠得多
    payload = [{"id": i, "source": it["source"],
                "title": it["title"], "body": it["body"][:1200]}
               for i, it in enumerate(batch)]
    msg = client.messages.create(
        model=model,
        max_tokens=4096,
        system=SYSTEM_PROMPT,
        messages=[{"role": "user",
                   "content": "文章列表（JSON）：\n" + json.dumps(payload, ensure_ascii=False)}],
    )
    text = "".join(b.text for b in msg.content if getattr(b, "type", "") == "text").strip()
    # 去掉可能的 ```json 包裹
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip())
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        m = re.search(r"\[.*\]", text, re.S)
        data = json.loads(m.group(0)) if m else []
    out = {}
    for d in data:
        if isinstance(d, dict) and "id" in d:
            try:
                out[int(d["id"])] = d
            except (ValueError, TypeError):
                pass
    return out


def enrich(items, batch_size):
    """就地给每个 item 加 title_zh / summary_zh / importance。"""
    try:
        from anthropic import Anthropic
    except ImportError:
        sys.exit("缺少 anthropic 包，请先 pip install -r requirements.txt")

    auth_token, api_key, base_url, model = resolve_credentials()
    if api_key and api_key.startswith("sk-ant-xxxx"):
        api_key = None  # 忽略 .env.example 里的占位符

    kwargs = {}
    if base_url:
        kwargs["base_url"] = base_url
    if auth_token:                       # cc-switch 走 Bearer 认证
        kwargs["auth_token"] = auth_token
    elif api_key:                        # 官方 key 走 x-api-key
        kwargs["api_key"] = api_key
    else:
        sys.exit(
            "未找到凭据：既没有环境变量 ANTHROPIC_AUTH_TOKEN/ANTHROPIC_API_KEY，"
            f"也没能从 {CLAUDE_SETTINGS} 读到。\n"
            "请在 cc-switch 里选好 provider，或在 .env 里手动填 key。")

    client = Anthropic(**kwargs)
    if not model:                        # 没显式配模型时，问 provider 有哪些
        model = detect_model(base_url, auth_token or api_key) or "claude-opus-4-8"
    print(f"  使用 {'Bearer(cc-switch)' if auth_token else 'api-key'} 认证"
          f"{' @ ' + base_url if base_url else ''}，模型 {model}")

    for i in range(0, len(items), batch_size):
        batch = items[i:i + batch_size]
        print(f"  Claude 处理 {i + 1}-{i + len(batch)} / {len(items)} ...")
        try:
            result = call_claude(client, model, batch)
        except Exception as e:  # noqa: BLE001
            print(f"  [warn] Claude 批次失败，降级为原文: {e}", file=sys.stderr)
            result = {}
        for idx, it in enumerate(batch):
            r = result.get(idx, {})
            it["title_zh"] = r.get("title_zh") or it["title"]
            it["summary_zh"] = r.get("summary_zh") or (it["body"][:120] + "…" if it["body"] else "")
            try:
                it["importance"] = int(r.get("importance", 3))
            except (ValueError, TypeError):
                it["importance"] = 3


# ----------------------------- 渲染 -----------------------------

HTML_TMPL = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>RSS 简报 · {date}</title>
<style>
  :root {{ --bg:#f7f7f8; --card:#fff; --ink:#1a1a1a; --sub:#6b7280; --line:#eaeaea; --accent:#c0392b; }}
  @media (prefers-color-scheme: dark) {{
    :root {{ --bg:#161618; --card:#1f1f22; --ink:#e8e8ea; --sub:#9aa0a6; --line:#2c2c30; --accent:#ff7a6b; }}
  }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; background:var(--bg); color:var(--ink);
    font:16px/1.65 -apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif; }}
  .wrap {{ max-width:760px; margin:0 auto; padding:32px 20px 80px; }}
  header h1 {{ font-size:24px; margin:0 0 4px; }}
  header .meta {{ color:var(--sub); font-size:13px; margin-bottom:24px; }}
  h2.cat {{ font-size:16px; margin:34px 0 12px; padding-bottom:6px; border-bottom:2px solid var(--line); }}
  .card {{ background:var(--card); border:1px solid var(--line); border-radius:12px;
    padding:14px 16px; margin-bottom:12px; }}
  .card a.title {{ color:var(--ink); text-decoration:none; font-weight:600; font-size:16px; }}
  .card a.title:hover {{ color:var(--accent); }}
  .card .sum {{ color:var(--ink); margin:7px 0 0; font-size:14.5px; }}
  .card .row {{ display:flex; gap:10px; align-items:center; margin-top:9px; font-size:12px; color:var(--sub); }}
  .tag {{ background:var(--bg); border:1px solid var(--line); border-radius:999px; padding:1px 9px; }}
  .stars {{ color:var(--accent); letter-spacing:1px; }}
  footer {{ margin-top:40px; color:var(--sub); font-size:12px; text-align:center; }}
</style></head><body><div class="wrap">
<header>
  <h1>📰 每日 RSS 简报</h1>
  <div class="meta">{date} · 共 {count} 条 · 覆盖 {ncat} 个分类 · 由 Claude 翻译摘要</div>
</header>
{sections}
<footer>Stay Invested in the Game 🐍 · 来源见各条链接</footer>
</div></body></html>"""


def stars(n):
    n = max(1, min(5, int(n)))
    return "★" * n + "☆" * (5 - n)


def render_html(items):
    # 分类顺序按首次出现保持稳定；类内按重要性降序
    order = []
    groups = {}
    for it in items:
        c = it["category"]
        if c not in groups:
            groups[c] = []
            order.append(c)
        groups[c].append(it)

    sections = []
    for cat in order:
        rows = sorted(groups[cat], key=lambda x: (-x.get("importance", 3),))
        cards = []
        for it in rows:
            cards.append(
                '<div class="card">'
                f'<a class="title" href="{html.escape(it["link"])}" target="_blank" rel="noopener">'
                f'{html.escape(it["title_zh"])}</a>'
                f'<div class="sum">{html.escape(it["summary_zh"])}</div>'
                '<div class="row">'
                f'<span class="stars" title="重要性">{stars(it.get("importance", 3))}</span>'
                f'<span class="tag">{html.escape(it["source"])}</span>'
                f'<span>{it["ts"].astimezone().strftime("%m-%d %H:%M") if it.get("ts") else ""}</span>'
                '</div></div>'
            )
        sections.append(f'<h2 class="cat">{html.escape(cat)}</h2>\n' + "\n".join(cards))

    return HTML_TMPL.format(
        date=dt.datetime.now().strftime("%Y-%m-%d %H:%M"),
        count=len(items),
        ncat=len(order),
        sections="\n".join(sections),
    )


# ----------------------------- 主流程 -----------------------------

def load_state():
    if os.path.exists(STATE_FILE):
        try:
            return set(json.load(open(STATE_FILE, encoding="utf-8")).get("seen", []))
        except (json.JSONDecodeError, OSError):
            return set()
    return set()


def save_state(seen):
    # 只保留最近 5000 条，避免无限膨胀
    trimmed = list(seen)[-5000:]
    json.dump({"seen": trimmed}, open(STATE_FILE, "w", encoding="utf-8"))


def main():
    load_env()
    opml = os.path.join(HERE, cfg("OPML_FILE", "feeds-articles.opml"))
    hours = cfg("HOURS_LOOKBACK", 24, int)
    max_per_feed = cfg("MAX_ITEMS_PER_FEED", 6, int)
    max_total = cfg("MAX_TOTAL_ITEMS", 120, int)
    workers = cfg("FETCH_WORKERS", 12, int)
    batch_size = cfg("BATCH_SIZE", 8, int)

    if not os.path.exists(opml):
        sys.exit(f"找不到 OPML 文件: {opml}")

    feeds = parse_opml(opml)
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=hours)
    seen = load_state()
    print(f"读取 {len(feeds)} 个源，抓取最近 {hours}h 的文章 …")

    collected = []
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = {ex.submit(fetch_feed, c, n, u, cutoff, max_per_feed): n
                for c, n, u in feeds}
        for fut in as_completed(futs):
            for it in fut.result():
                if it["eid"] not in seen:
                    collected.append(it)

    # 去重（同一批里可能重复）+ 截断
    uniq = {}
    for it in collected:
        uniq.setdefault(it["eid"], it)
    items = list(uniq.values())
    # 有时间的排前面按时间新→旧，无时间的排后
    items.sort(key=lambda x: (x["ts"] is None, -(x["ts"].timestamp() if x["ts"] else 0)))
    items = items[:max_total]

    print(f"共 {len(items)} 条新文章待处理。")
    if not items:
        print("没有新文章。如果是首次运行也为空，可调大 HOURS_LOOKBACK 再试。")
        return

    enrich(items, batch_size)

    out = os.path.join(HERE, "digest.html")
    with open(out, "w", encoding="utf-8") as f:
        f.write(render_html(items))

    # 更新已读状态
    for it in items:
        seen.add(it["eid"])
    save_state(seen)

    print(f"\n✅ 简报已生成: {out}")
    print("   macOS 直接打开:  open digest.html")


if __name__ == "__main__":
    main()
