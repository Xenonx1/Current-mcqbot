import os, re, time, html, json, random, threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import urljoin
from datetime import date, datetime, timedelta, timezone
import requests, feedparser, psycopg
from bs4 import BeautifulSoup

TOKEN = os.environ["BOT_TOKEN"]
CHAT_ID = os.environ["CHAT_ID"]
GEMINI_KEY = os.environ["GEMINI_API_KEY"]
MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
DB = os.getenv("DATABASE_URL")
HOURS = float(os.getenv("RUN_EVERY_HOURS", "2"))
MAX_ITEMS = int(os.getenv("MAX_ITEMS", "15"))
PIB_FEEDS = os.getenv("PIB_FEEDS", "https://pib.gov.in/RssMain.aspx?ModId=6&Lang=1&Regid=1").split(",")
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/149 Safari/537.36"}
lock, memory_seen = threading.Lock(), set()

PROMPT = """You prepare GPSC/UPSC current affairs notes. Use only facts in the text.
If it has no exam value (greetings, condolences, ceremonial or political remarks), reply exactly SKIP.
Otherwise reply in plain text:
Title line
- Scheme/policy/event and ministry or department
- Key dates, numbers, targets
- Why it matters for the exam (GS paper)

TEXT:
"""

def get(url):
    r = requests.get(url, headers=UA, timeout=30)
    r.raise_for_status()
    return r

texts = {}  # full article text supplied by a feed
MIRRORS = ["https://benbenny141.github.io/pib-rss/feed.xml",
           "https://gkgangavarapu.github.io/pibindia-rss/feed.xml"]

def pib():
    for url in MIRRORS + PIB_FEEDS:  # unofficial mirrors first, official feed last
        try:
            entries = feedparser.parse(get(url).content).entries
        except Exception as e:
            print("PIB feed failed:", url, e, flush=True)
            continue
        if entries:
            out = []
            for e in entries:
                if e.get("content"):
                    texts[e.link] = BeautifulSoup(e.content[0].value, "html.parser").get_text(" ", strip=True)[:12000]
                out.append(("India (PIB)", e.title, e.link))
            return out
    raise RuntimeError("every PIB feed was empty or failed")

def headlines(label, query):
    feed = get("https://news.google.com/rss/search?q=" + query + "+when:2d&hl=en-IN&gl=IN&ceid=IN:en")
    return [(f"{label} (headline only)", e.title, e.link)
            for e in feedparser.parse(feed.content).entries[:10]]

def cmo():
    try:
        soup = BeautifulSoup(get("https://cmogujarat.gov.in/en/news").text, "html.parser")
        found = {urljoin("https://cmogujarat.gov.in", x["href"]): x.get_text(" ", strip=True)
                 for x in soup.find_all("a", href=True)
                 if "/latest-news/" in x["href"] and len(x.get_text(strip=True)) > 25}
        if found:
            return [("Gujarat (CMO)", t, l) for l, t in list(found.items())[:15]]
    except Exception as e:
        print("CMO site failed:", e, flush=True)
    return headlines("Gujarat", "site:cmogujarat.gov.in")

def mea():
    return headlines("World (MEA)", "site:mea.gov.in")

def article(link):
    if link in texts:
        return texts[link]
    soup = BeautifulSoup(get(link).text, "html.parser")
    box = soup.select_one("#PressReleaseStyle, .innner-page-main-about-us-content-right-part")
    nodes = [box] if box else soup.find_all("p")
    return " ".join(n.get_text(" ", strip=True) for n in nodes)[:12000]

def summarize(text):
    return summarize_raw(PROMPT + text)

def summarize_raw(prompt):
    r = requests.post(
        f"https://generativelanguage.googleapis.com/v1beta/models/{MODEL}:generateContent",
        headers={"x-goog-api-key": GEMINI_KEY},
        json={"contents": [{"parts": [{"text": prompt}]}]}, timeout=60)
    r.raise_for_status()
    return r.json()["candidates"][0]["content"]["parts"][0]["text"].strip()

def tg(method, **data):
    r = requests.post(f"https://api.telegram.org/bot{TOKEN}/{method}", json=data, timeout=70)
    r.raise_for_status()
    return r.json()["result"]

def db(sql, args=()):
    with psycopg.connect(DB) as c:
        cur = c.execute(sql, args)
        return cur.fetchone() if cur.description else None

def seen(link):
    return bool(db("SELECT 1 FROM seen WHERE link=%s", (link,))) if DB else link in memory_seen

def mark(link):
    if DB: db("INSERT INTO seen VALUES (%s) ON CONFLICT DO NOTHING", (link,))
    else: memory_seen.add(link)

memory_notes, quizzes, asked = {}, {}, set()

IST = timezone(timedelta(hours=5, minutes=30))
memory_dates = {}

def today():
    return datetime.now(IST).date()

def send_range(chat, start, end, skip=0):
    if DB:
        with psycopg.connect(DB) as c:
            rows = c.execute(
                "SELECT link, note FROM notes WHERE (added AT TIME ZONE 'Asia/Kolkata')::date "
                "BETWEEN %s AND %s ORDER BY added, link", (start, end)).fetchall()
    else:
        rows = [(l, n) for l, n in memory_notes.items() if start <= memory_dates[l] <= end]
    if not rows:
        return tg("sendMessage", chat_id=chat, text=f"No saved notes from {start} to {end}.")
    for link, note in rows[skip:skip + 10]:
        tg("sendMessage", chat_id=chat, text=f"{note[:3500]}\n\n{link}",
           link_preview_options={"is_disabled": True})
        time.sleep(3)
    done = min(skip + 10, len(rows))
    extra = {}
    if done < len(rows):
        extra["reply_markup"] = {"inline_keyboard": [[
            {"text": "More ▶", "callback_data": f"m:{start}:{end}:{done}"}]]}
    tg("sendMessage", chat_id=chat, text=f"Showing {done} of {len(rows)} notes.", **extra)

def range_command(chat, text):
    parts = text.split()[1:]
    if not parts:
        buttons = [[{"text": t, "callback_data": f"r:{d}"}
                    for t, d in (("Today", 1), ("7 days", 7), ("30 days", 30))]]
        return tg("sendMessage", chat_id=chat,
                  text="Pick a period, or type: /range 01-12-2026 20-12-2026",
                  reply_markup={"inline_keyboard": buttons})
    try:
        start, end = (datetime.strptime(p, "%d-%m-%Y").date() for p in parts)
    except ValueError:
        return tg("sendMessage", chat_id=chat, text="Use: /range 01-12-2026 20-12-2026")
    send_range(chat, min(start, end), max(start, end))

def save_note(link, note):
    if DB: db("INSERT INTO notes (link, note) VALUES (%s,%s) ON CONFLICT DO NOTHING", (link, note))
    else: memory_notes[link], memory_dates[link] = note, today()

def pick_note():
    if DB:
        with psycopg.connect(DB) as c:
            rows = c.execute("SELECT link, note FROM notes ORDER BY added DESC LIMIT 100").fetchall()
    else:
        rows = list(memory_notes.items())[-100:]
    if not rows: return None
    fresh = [r for r in rows if r[0] not in asked]
    if not fresh:
        asked.clear(); fresh = rows
    return random.choice(fresh)

def ask(chat):
    row = pick_note()
    if not row:
        return tg("sendMessage", chat_id=chat, text="No notes yet. Send /now first.")
    link, note = row
    raw = summarize_raw(
        "Write one GPSC-style MCQ using only facts in these notes. Return only JSON: "
        '{"question": "...", "options": ["4 strings"], "answer": 0, "explanation": "..."} '
        "where answer is the index of the correct option.\n\nNOTES:\n" + note)
    q = json.loads(raw[raw.find("{"):raw.rfind("}") + 1])
    options = q["options"]
    correct = options[int(q["answer"])]
    random.shuffle(options)
    qid = str(time.time_ns())
    quizzes[qid] = (options.index(correct), options, q["explanation"], link, note)
    asked.add(link)
    body = q["question"] + "\n\n" + "\n".join(f"{l}) {o}" for l, o in zip("ABCD", options))
    buttons = [[{"text": l, "callback_data": f"a:{qid}:{i}"} for i, l in enumerate("ABCD")]]
    tg("sendMessage", chat_id=chat, text=body, reply_markup={"inline_keyboard": buttons})

def answer(cb):
    tg("answerCallbackQuery", callback_query_id=cb["id"])
    chat = str(cb["message"]["chat"]["id"])
    if chat != CHAT_ID: return
    if cb["data"] == "next": return ask(chat)
    if cb["data"].startswith("r:"):
        days = int(cb["data"][2:])
        return send_range(chat, today() - timedelta(days=days - 1), today())
    if cb["data"].startswith("m:"):
        _, start, end, skip = cb["data"].split(":")
        return send_range(chat, date.fromisoformat(start), date.fromisoformat(end), int(skip))
    _, qid, choice = cb["data"].split(":")
    quiz = quizzes.pop(qid, None)
    if not quiz:
        text = "This question has expired or was already answered. Send /mcq."
    else:
        right, options, why, link, note = quiz
        if int(choice) == right:
            text = f"✅ Correct!\n{why}"
        else:
            text = (f"❌ Wrong. Answer: {'ABCD'[right]}) {options[right]}\n{why}\n\n"
                    f"📖 Revise:\n{note[:2500]}\n\n{link}")
    tg("sendMessage", chat_id=chat, text=text,
       reply_markup={"inline_keyboard": [[{"text": "Next question ▶", "callback_data": "next"}]]})

def run():
    if not lock.acquire(blocking=False):
        return "A fetch is already running."
    sent = done = old = skipped = empty = 0
    counts, errors = [], []
    try:
        items = []
        for source in (pib, cmo, mea):
            try:
                got = list(source())
                items.append(got)
                counts.append(f"{source.__name__}: {len(got)}")
            except Exception as e:
                counts.append(f"{source.__name__}: failed")
                errors.append(f"{source.__name__}: {e}")
                print(source.__name__, "failed:", e, flush=True)
        # take turns between sources so PIB doesn't use up the whole limit
        queue = [group[i] for i in range(50) for group in items if i < len(group)]
        for label, title, link in queue:
            if done >= MAX_ITEMS: break
            try:
                if seen(link):
                    old += 1
                    continue
                done += 1
                text = title if "headline" in label else article(link)
                if len(text) < 30:
                    empty += 1
                    continue
                note = title if "headline" in label else summarize(text)
                if note.upper() != "SKIP":
                    msg = f"<b>{html.escape(label)}</b>\n{html.escape(note[:3500])}\n\n<a href=\"{html.escape(link)}\">Source</a>"
                    tg("sendMessage", chat_id=CHAT_ID, text=msg, parse_mode="HTML",
                       link_preview_options={"is_disabled": True})
                    sent += 1
                    if "headline" not in label: save_note(link, note)
                else:
                    skipped += 1
                mark(link)
                time.sleep(6)  # stay under free-tier rate limits
            except Exception as e:
                errors.append(str(e).replace(TOKEN, "***"))
                print("item failed:", link, str(e).replace(TOKEN, "***"), flush=True)
    finally:
        lock.release()
    report = (f"Sent: {sent}\nFound: {', '.join(counts)}\nAlready seen: {old}\n"
              f"Skipped as not exam-relevant: {skipped}\nNo article text: {empty}\nErrors: {len(errors)}")
    if errors: report += "\nFirst error: " + errors[0][:500]
    print(report, flush=True)
    return report

def scheduler():
    while True:
        try: run()
        except Exception as e: print("run failed:", e, flush=True)
        time.sleep(HOURS * 3600)

class Health(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200); self.end_headers(); self.wfile.write(b"ok")
    def do_HEAD(self):
        self.send_response(200); self.end_headers()
    def log_message(self, *args): pass

def commands():
    offset = 0
    while True:
        try:
            for u in tg("getUpdates", offset=offset, timeout=50):
                offset = u["update_id"] + 1
                if "callback_query" in u:
                    answer(u["callback_query"])
                    continue
                m = u.get("message") or {}
                chat, text = str(m.get("chat", {}).get("id")), m.get("text", "")
                if text.startswith("/id"):
                    tg("sendMessage", chat_id=chat, text=chat)
                elif text.startswith("/mcq") and chat == CHAT_ID:
                    ask(chat)
                elif text.startswith("/range") and chat == CHAT_ID:
                    range_command(chat, text)
                elif text.startswith("/now") and chat == CHAT_ID:
                    tg("sendMessage", chat_id=chat, text="Fetching…")
                    tg("sendMessage", chat_id=chat, text=run())
        except Exception as e:
            print("poll error:", str(e).replace(TOKEN, "***"), flush=True)
            time.sleep(5)

if __name__ == "__main__":
    if DB: db("CREATE TABLE IF NOT EXISTS seen (link TEXT PRIMARY KEY)")
    if DB: db("CREATE TABLE IF NOT EXISTS notes (link TEXT PRIMARY KEY, note TEXT, added TIMESTAMPTZ DEFAULT now())")
    server = HTTPServer(("0.0.0.0", int(os.getenv("PORT", "10000"))), Health)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    threading.Thread(target=scheduler, daemon=True).start()
    commands()
