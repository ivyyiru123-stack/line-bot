from flask import Flask, request, abort
from linebot import LineBotApi, WebhookHandler
from linebot.exceptions import InvalidSignatureError
from linebot.models import MessageEvent, TextMessage, TextSendMessage

import os
import re
import json
import time
import threading
import urllib.parse
import feedparser
from datetime import datetime
from zoneinfo import ZoneInfo

import yfinance as yf
import pandas as pd

app = Flask(__name__)

# =========================
# ✅ 用「環境變數」放金鑰（不要貼到聊天室）
# Windows CMD 設定方式：
#   set CHANNEL_ACCESS_TOKEN=你的token
#   set CHANNEL_SECRET=你的secret
# =========================
CHANNEL_ACCESS_TOKEN = os.getenv("CHANNEL_ACCESS_TOKEN")
CHANNEL_SECRET = os.getenv("CHANNEL_SECRET")

if not CHANNEL_ACCESS_TOKEN or not CHANNEL_SECRET:
    raise RuntimeError(
        "缺少環境變數：CHANNEL_ACCESS_TOKEN / CHANNEL_SECRET\n"
        "請先在同一個CMD視窗 set 這兩個，再 python app.py"
    )

# 時區（台北）
TZ = ZoneInfo("Asia/Taipei")

# 背景檢查頻率（分鐘）
CHECK_INTERVAL_MINUTES = int(os.getenv("CHECK_INTERVAL_MINUTES", "10"))

# 每日摘要（早/晚）
MORNING_DIGEST_HOUR = int(os.getenv("MORNING_DIGEST_HOUR", "8"))
MORNING_DIGEST_MINUTE = int(os.getenv("MORNING_DIGEST_MINUTE", "0"))
EVENING_DIGEST_HOUR = int(os.getenv("EVENING_DIGEST_HOUR", "20"))
EVENING_DIGEST_MINUTE = int(os.getenv("EVENING_DIGEST_MINUTE", "0"))

# 訂閱資料保存檔
SUBS_FILE = "subs.json"

# 每個關鍵字每天最多推播幾則「重大新聞」
MAX_PUSH_PER_KEYWORD_PER_DAY = int(os.getenv("MAX_PUSH_PER_KEYWORD_PER_DAY", "3"))

line_bot_api = LineBotApi(CHANNEL_ACCESS_TOKEN)
handler = WebhookHandler(CHANNEL_SECRET)

# --------------------------
# 代號 -> 公司名（可自行加）
# --------------------------
STOCK_ALIAS = {
    "2330": "台積電",
    "2317": "鴻海",
    "2454": "聯發科",
    "2303": "聯電",
    "2382": "廣達",
    "2412": "中華電",
    "2882": "國泰金",
    "2891": "中信金",
    "2881": "富邦金",
    "2603": "長榮",
    "2615": "萬海",
    "2002": "中鋼",
}

# --------------------------
# 新聞方向判斷（短版：一定給利多/利空）
# --------------------------
POS = ["創新高", "成長", "上修", "利多", "獲利", "大增", "訂單", "擴產", "買超", "調高", "合作", "簽約", "突破", "看好", "加碼", "回升", "核准", "通過"]
NEG = ["下修", "利空", "衰退", "裁員", "虧損", "大減", "罰款", "停工", "賣超", "延遲", "風險", "下跌", "調降", "制裁", "禁令", "調查", "召回", "停產", "停牌", "爆雷"]
MAJOR_KEYWORDS = ["法說", "財報", "營收", "停工", "罰款", "重大訊息", "併購", "收購", "違約", "增資", "減資", "配息", "庫藏股", "停牌", "裁員", "制裁", "禁令", "調查", "反托辣斯", "停產", "召回"]

def impact_analyze_short(title: str):
    """
    回傳 (label, confidence, reason)
    - label: 📈利多 / 📉利空
    - confidence: 40 / 65 / 85
    - reason: 一句原因
    """
    t = title or ""
    pos_hits = [w for w in POS if w in t]
    neg_hits = [w for w in NEG if w in t]
    score = len(pos_hits) - len(neg_hits)

    # 避免只回中性：沒線索也給方向（低信心）
    if score == 0:
        if any(k in t for k in ["調查", "罰款", "停工", "停產", "制裁", "禁令", "召回", "虧損", "下修", "爆雷"]):
            score = -1
            neg_hits = neg_hits or ["重大負面事件"]
        elif any(k in t for k in ["上修", "擴產", "大單", "庫藏股", "成長", "創新高", "回升", "核准"]):
            score = +1
            pos_hits = pos_hits or ["正面事件"]
        else:
            score = +1
            pos_hits = pos_hits or ["線索不足（保守偏利多）"]

    direction = 1 if score > 0 else -1
    abs_s = abs(score)
    if abs_s >= 4:
        conf = 85
    elif abs_s >= 2:
        conf = 65
    else:
        conf = 40

    label = "📈利多" if direction == 1 else "📉利空"
    reason = "原因：" + ("、".join((pos_hits if direction == 1 else neg_hits)[:3]))
    return label, conf, reason

def is_major_news(title: str) -> bool:
    if any(k in (title or "") for k in MAJOR_KEYWORDS):
        return True
    _, conf, _ = impact_analyze_short(title)
    return conf >= 65

# --------------------------
# 台股技術面：支撐/壓力/目標區間 + 短線/中線
# --------------------------
def to_yf_ticker(raw_keyword: str):
    m = re.search(r"\b(\d{4})\b", raw_keyword)
    if not m:
        return None, []
    code = m.group(1)
    return code, [f"{code}.TW", f"{code}.TWO"]

def fetch_ohlc(code_or_kw: str, period="6mo", interval="1d"):
    code, candidates = to_yf_ticker(code_or_kw)
    if not candidates:
        return None, None

    for tkr in candidates:
        try:
            df = yf.download(tkr, period=period, interval=interval, progress=False, auto_adjust=False)
            if df is not None and len(df.dropna()) >= 60:
                df = df.dropna()
                return df, tkr
        except Exception:
            continue
    return None, None

def calc_support_resistance_target(df: pd.DataFrame):
    d = df.copy()
    d["C"] = d["Close"]
    d["H"] = d["High"]
    d["L"] = d["Low"]

    close = float(d["C"].iloc[-1])

    d["SMA20"] = d["C"].rolling(20).mean()
    d["SMA60"] = d["C"].rolling(60).mean()
    sma20 = float(d["SMA20"].iloc[-1]) if not pd.isna(d["SMA20"].iloc[-1]) else None
    sma60 = float(d["SMA60"].iloc[-1]) if not pd.isna(d["SMA60"].iloc[-1]) else None

    prev_close = d["C"].shift(1)
    tr = pd.concat([
        (d["H"] - d["L"]).abs(),
        (d["H"] - prev_close).abs(),
        (d["L"] - prev_close).abs(),
    ], axis=1).max(axis=1)
    atr = float(tr.rolling(14).mean().iloc[-1]) if len(tr) >= 14 else max(0.01 * close, 1.0)

    window = 20
    support = float(d["L"].tail(window).min())
    resistance = float(d["H"].tail(window).max())

    short_trend = "偏多" if (sma20 is not None and close >= sma20) else "偏空"
    mid_trend = "偏多" if (sma20 is not None and sma60 is not None and sma20 >= sma60) else "偏空"

    if short_trend == "偏多":
        target_low = resistance
        target_high = resistance + atr
    else:
        target_high = support
        target_low = max(0.0, support - atr)

    return {
        "close": close,
        "support": support,
        "resistance": resistance,
        "short_trend": short_trend,
        "mid_trend": mid_trend,
        "target_low": target_low,
        "target_high": target_high
    }

def format_price_block(code_or_kw: str):
    df, tkr = fetch_ohlc(code_or_kw)
    if df is None:
        return "📊 技術面：找不到行情（請用台股 4 碼代號，例如 2330）"

    info = calc_support_resistance_target(df)

    def f(x): return f"{x:.2f}"
    return (
        "📊 技術面（近20日簡化）：\n"
        f"- 收盤：約 {f(info['close'])}\n"
        f"- 支撐：約 {f(info['support'])}\n"
        f"- 壓力：約 {f(info['resistance'])}\n"
        f"- 短線(1-5日)：{info['short_trend']}\n"
        f"- 中線(數週)：{info['mid_trend']}\n"
        f"- 目標區間：{f(info['target_low'])} ～ {f(info['target_high'])}\n"
        "（僅供學習參考，非投資建議）"
    )

# --------------------------
# Google News RSS
# --------------------------
def fetch_news_google(keyword: str, page_size: int = 6, days: int = 7):
    q = urllib.parse.quote(keyword)
    rss_url = f"https://news.google.com/rss/search?q={q}%20when:{days}d&hl=zh-TW&gl=TW&ceid=TW:zh-Hant"
    feed = feedparser.parse(rss_url)

    items = []
    for entry in feed.entries[:page_size]:
        items.append({"title": entry.get("title", ""), "url": entry.get("link", "")})
    return items

# --------------------------
# 訂閱資料
# --------------------------
def load_subs():
    try:
        with open(SUBS_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {"users": {}}
    except Exception:
        return {"users": {}}

def save_subs(data):
    with open(SUBS_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

def ensure_user(data, user_id):
    data.setdefault("users", {})
    data["users"].setdefault(user_id, {})
    data["users"][user_id].setdefault("subs", {})
    data["users"][user_id].setdefault("morning_sent", "")
    data["users"][user_id].setdefault("evening_sent", "")

def today_str():
    return datetime.now(TZ).date().isoformat()

# --------------------------
# 推播
# --------------------------
def push_text(user_id: str, text: str):
    try:
        line_bot_api.push_message(user_id, TextSendMessage(text=text))
    except Exception as e:
        print("❌ push_message 失敗:", user_id, repr(e))

def normalize_keyword(raw: str) -> str:
    raw = raw.strip()

    if re.fullmatch(r"\d{4}", raw):
        code = raw
        name = STOCK_ALIAS.get(code)
        return f"{code} {name}" if name else code

    m = re.match(r"^(\d{4})(\s+.*)?$", raw)
    if m:
        code = m.group(1)
        rest = (m.group(2) or "").strip()
        if rest:
            return f"{code} {rest}"
        name = STOCK_ALIAS.get(code)
        return f"{code} {name}" if name else code

    return raw

def build_news_reply(keyword: str, days: int = 7, take: int = 5):
    news = fetch_news_google(keyword, page_size=take, days=days)
    if not news:
        return f"找不到「{keyword}」近 {days} 天新聞（可試：查 2330 台積電）"

    lines = [f"📰 {keyword} 近 {days} 天新聞（前{min(take,len(news))}則）："]
    for n in news[:take]:
        title = n["title"]
        url = n["url"]
        label, conf, reason = impact_analyze_short(title)
        lines.append(f"\n{label}｜{conf}%\n{title}\n{reason}\n{url}")

    lines.append("\n" + format_price_block(keyword))
    return "\n".join(lines)

def background_job():
    while True:
        try:
            now = datetime.now(TZ)
            data = load_subs()
            users = data.get("users", {})

            # 早上摘要
            for user_id, udata in users.items():
                ensure_user(data, user_id)
                subs = udata.get("subs", {})
                if not subs:
                    continue

                if (now.hour == MORNING_DIGEST_HOUR and MORNING_DIGEST_MINUTE <= now.minute <= MORNING_DIGEST_MINUTE + 5
                        and udata.get("morning_sent", "") != today_str()):
                    lines = [f"🌅 早安摘要（{today_str()}）\n（僅供學習參考，非投資建議）"]
                    for kw in list(subs.keys())[:12]:
                        news = fetch_news_google(kw, page_size=1, days=1)
                        if not news:
                            lines.append(f"\n• {kw}：近1天無明顯新聞")
                        else:
                            title = news[0]["title"]
                            url = news[0]["url"]
                            label, conf, reason = impact_analyze_short(title)
                            lines.append(f"\n• {kw}：{label}｜{conf}%\n{title}\n{reason}\n{url}")
                    push_text(user_id, "\n".join(lines))
                    udata["morning_sent"] = today_str()
                    users[user_id] = udata

            # 晚上摘要
            for user_id, udata in users.items():
                ensure_user(data, user_id)
                subs = udata.get("subs", {})
                if not subs:
                    continue

                if (now.hour == EVENING_DIGEST_HOUR and EVENING_DIGEST_MINUTE <= now.minute <= EVENING_DIGEST_MINUTE + 5
                        and udata.get("evening_sent", "") != today_str()):
                    lines = [f"🌙 晚間摘要（{today_str()}）\n（僅供學習參考，非投資建議）"]
                    for kw in list(subs.keys())[:12]:
                        news = fetch_news_google(kw, page_size=2, days=1)
                        if not news:
                            lines.append(f"\n• {kw}：近1天無明顯新聞")
                        else:
                            n = news[0]
                            label, conf, reason = impact_analyze_short(n["title"])
                            lines.append(f"\n• {kw}：{label}｜{conf}%\n{n['title']}\n{reason}\n{n['url']}")
                    push_text(user_id, "\n".join(lines))
                    udata["evening_sent"] = today_str()
                    users[user_id] = udata

            # 即時重大新聞推播（去重 + 每日上限）
            for user_id, udata in users.items():
                subs = udata.get("subs", {})
                if not subs:
                    continue

                for kw, kdata in subs.items():
                    seen = set(kdata.get("seen_urls", []))
                    push_count_by_day = kdata.get("push_count_by_day", {})
                    day = today_str()
                    push_count_by_day.setdefault(day, 0)

                    if push_count_by_day[day] >= MAX_PUSH_PER_KEYWORD_PER_DAY:
                        continue

                    news = fetch_news_google(kw, page_size=6, days=1)
                    new_major = []
                    for n in news:
                        title = n.get("title", "")
                        url = n.get("url", "")
                        if not url or url in seen:
                            continue
                        if is_major_news(title):
                            new_major.append(n)

                    if new_major:
                        lines = [f"🔔 {kw} 重大新聞更新（顯示前2）\n（僅供學習參考，非投資建議）"]
                        for n in new_major[:2]:
                            title = n["title"]
                            url = n["url"]
                            label, conf, reason = impact_analyze_short(title)
                            lines.append(f"\n{label}｜{conf}%\n{title}\n{reason}\n{url}")
                            seen.add(url)
                            push_count_by_day[day] += 1

                        lines.append("\n" + format_price_block(kw))
                        push_text(user_id, "\n".join(lines))

                    kdata["seen_urls"] = list(seen)[:300]
                    kdata["push_count_by_day"] = push_count_by_day
                    subs[kw] = kdata

                udata["subs"] = subs
                users[user_id] = udata

            data["users"] = users
            save_subs(data)

        except Exception as e:
            print("❌ background_job 錯誤:", repr(e))

        time.sleep(CHECK_INTERVAL_MINUTES * 60)

# --------------------------
# Routes
# --------------------------
@app.route("/", methods=["GET"])
def home():
    return "LINE Bot is running."

@app.route("/callback", methods=["POST"])
def callback():
    signature = request.headers.get("X-Line-Signature", "")
    body = request.get_data(as_text=True)

    try:
        handler.handle(body, signature)
        return "OK"
    except InvalidSignatureError:
        print("❌ Invalid signature")
        abort(400)
    except Exception as e:
        print("❌ Error:", repr(e))
        abort(500)

# --------------------------
# LINE Commands
# --------------------------
@handler.add(MessageEvent, message=TextMessage)
def handle_message(event):
    text = (event.message.text or "").strip()
    user_id = getattr(event.source, "user_id", None)

    if text == "我的ID":
        if not user_id:
            line_bot_api.reply_message(event.reply_token, TextSendMessage(text="我拿不到你的 userId（可能在群組）。請私訊我再試一次。"))
            return
        line_bot_api.reply_message(event.reply_token, TextSendMessage(text=f"你的 userId：{user_id}"))
        return

    if text in ["指令", "help", "幫助"]:
        msg = (
            "✅ 指令：\n"
            "1) 查 <代號或公司名>\n"
            "   例：查 2330 / 查 台積電 / 查 2317 鴻海\n"
            "2) 訂閱 <代號或公司名>\n"
            "3) 取消訂閱 <代號或公司名>\n"
            "4) 我的訂閱\n"
            "5) 我的ID\n\n"
            f"🔔 重大新聞：每天每個關鍵字最多 {MAX_PUSH_PER_KEYWORD_PER_DAY} 則\n"
            f"⏱️ 檢查頻率：每 {CHECK_INTERVAL_MINUTES} 分鐘\n"
            f"🌅 早摘要：{MORNING_DIGEST_HOUR:02d}:{MORNING_DIGEST_MINUTE:02d}\n"
            f"🌙 晚摘要：{EVENING_DIGEST_HOUR:02d}:{EVENING_DIGEST_MINUTE:02d}\n"
            "（僅供學習參考，非投資建議）"
        )
        line_bot_api.reply_message(event.reply_token, TextSendMessage(text=msg))
        return

    m = re.match(r"^查\s+(.+)$", text)
    if m:
        keyword = normalize_keyword(m.group(1).strip())
        reply = build_news_reply(keyword, days=7, take=5)
        line_bot_api.reply_message(event.reply_token, TextSendMessage(text=reply))
        return

    m = re.match(r"^訂閱\s+(.+)$", text)
    if m:
        if not user_id:
            line_bot_api.reply_message(event.reply_token, TextSendMessage(text="我拿不到你的 userId（可能在群組）。請私訊我再訂閱。"))
            return
        keyword = normalize_keyword(m.group(1).strip())
        data = load_subs()
        ensure_user(data, user_id)
        data["users"][user_id]["subs"][keyword] = {
            "seen_urls": [],
            "push_count_by_day": {},
            "created_at": datetime.now(TZ).isoformat()
        }
        save_subs(data)
        line_bot_api.reply_message(event.reply_token, TextSendMessage(text=f"✅ 已訂閱：{keyword}\n之後有重大新聞、早晚摘要我會推播。（僅供學習參考）"))
        return

    m = re.match(r"^取消訂閱\s+(.+)$", text)
    if m:
        if not user_id:
            line_bot_api.reply_message(event.reply_token, TextSendMessage(text="我拿不到你的 userId（可能在群組）。請私訊我再操作。"))
            return
        keyword = normalize_keyword(m.group(1).strip())
        data = load_subs()
        ensure_user(data, user_id)
        subs = data["users"][user_id]["subs"]
        if keyword in subs:
            subs.pop(keyword, None)
            save_subs(data)
            line_bot_api.reply_message(event.reply_token, TextSendMessage(text=f"✅ 已取消訂閱：{keyword}"))
        else:
            line_bot_api.reply_message(event.reply_token, TextSendMessage(text=f"你沒有訂閱「{keyword}」。可用「我的訂閱」查看。"))
        return

    if text == "我的訂閱":
        if not user_id:
            line_bot_api.reply_message(event.reply_token, TextSendMessage(text="我拿不到你的 userId（可能在群組）。請私訊我再試一次。"))
            return
        data = load_subs()
        ensure_user(data, user_id)
        subs = list(data["users"][user_id]["subs"].keys())
        if not subs:
            reply = "你目前沒有訂閱。\n例：訂閱 2330 / 訂閱 2317 鴻海"
        else:
            reply = "📌 你的訂閱：\n" + "\n".join([f"- {s}" for s in subs])
        line_bot_api.reply_message(event.reply_token, TextSendMessage(text=reply))
        return

    line_bot_api.reply_message(event.reply_token, TextSendMessage(text="輸入「指令」看用法。例：查 2330 / 訂閱 2317 鴻海"))


if __name__ == "__main__":
    t = threading.Thread(target=background_job, daemon=True)
    t.start()
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "5000")))

