from collections import Counter
import os, re, time, html, json, random, threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import urljoin, urlparse
from datetime import date, datetime, timedelta, timezone
import hashlib, calendar, base64, io, tempfile
from difflib import SequenceMatcher
import requests, feedparser, psycopg
from bs4 import BeautifulSoup
from pypdf import PdfReader, PdfWriter

TOKEN = os.environ["BOT_TOKEN"]
CHATS = [c.strip() for c in os.environ["CHAT_ID"].split(",") if c.strip()]
CHAT_ID = CHATS[0]  # news updates go only to the first chat
GEMINI_KEY = os.environ["GEMINI_API_KEY"]
MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
DB = os.getenv("DATABASE_URL")
HOURS = float(os.getenv("RUN_EVERY_HOURS", "2"))
MAX_ITEMS = int(os.getenv("MAX_ITEMS", "15"))
PIB_FEEDS = os.getenv("PIB_FEEDS", "https://pib.gov.in/RssMain.aspx?ModId=6&Lang=1&Regid=1").split(",")
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/149 Safari/537.36"}
lock, memory_seen = threading.Lock(), set()

SCOPE = ("Study only government schemes of the Government of India (all-India) or of Gujarat. "
         "Never include a scheme run by any other state or union territory. ")

PROMPT = """You prepare GPSC/UPSC current affairs notes. Use only facts in the text.
If it has no exam value (greetings, condolences, ceremonial or political remarks), reply exactly SKIP.
Ignore website menus and links. If there is no actual news article in the text, reply SKIP.
Schemes: only Government of India or Gujarat government schemes matter. If the news is about another state's scheme, reply SKIP.
Write for a weak student: everyday words, short sentences, expand abbreviations.
Otherwise return only JSON:
{"title": "short headline", "ministry": "...", "summary": "3 short sentences in very easy English: what happened, who did it, why it matters; explain any hard term",
 "points": ["3 to 5 short facts; key names in **bold**, numbers and dates in `backticks`, the most asked fact in ++double plus++; never nest marks"],
 "why": "exam relevance in one line", "gs": "GS2", "tags": ["2 one-word topics"]}

TEXT:
"""

def get(url):
    r = requests.get(url, headers=UA, timeout=30)
    r.raise_for_status()
    return r

texts = {}  # full article text supplied by a feed
MIRRORS = ["https://gkgangavarapu.github.io/pibindia-rss/feed.xml"]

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
                when = e.get("published_parsed")
                if when and time.time() - calendar.timegm(when) > 3 * 86400:
                    continue
                if e.get("content"):
                    texts[e.link] = BeautifulSoup(e.content[0].value, "html.parser").get_text(" ", strip=True)[:12000]
                out.append(("India (PIB)", e.title, e.link))
            if out:
                return out
        print(f"PIB feed had nothing recent: {url} ({len(entries)} entries)", flush=True)
    return headlines("India (PIB)", "site:pib.gov.in")

def headlines(label, query):
    feed = get("https://news.google.com/rss/search?q=" + query + "+when:2d&hl=en-IN&gl=IN&ceid=IN:en")
    return [(f"{label} (headline only)", e.title, e.link)
            for e in feedparser.parse(feed.content).entries[:10]
            if len(e.title.rsplit(" - ", 1)[0]) > 30]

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

real_urls = {}

def send_image(chat, link):
    try:
        soup = BeautifulSoup(get(real_urls.get(link, link)).text, "html.parser")
        tag = soup.find("meta", property="og:image")
        url = urljoin(real_urls.get(link, link), tag["content"]) if tag and tag.get("content") else ""
        if url and not re.search(r"logo|emblem|default|favicon", url, re.I):
            tg("sendPhoto", chat_id=chat, photo=url)
    except Exception as e:
        print("no image:", link, str(e).replace(TOKEN, "***"), flush=True)

def full_article(link):
    """Open the real page behind a Google News link; returns '' if that fails."""
    try:
        from googlenewsdecoder import gnewsdecoder
        r = gnewsdecoder(link, interval=1)
        real = r.get("decoded_url")
        if real: real_urls[link] = real
        return article(real) if real else ""
    except Exception as e:
        print("could not open article:", e, flush=True)
        return ""

def article(link):
    if link in texts:
        return texts[link]
    try:
        soup = BeautifulSoup(get(link).text, "html.parser")
        box = soup.select_one("#PressReleaseStyle, .innner-page-main-about-us-content-right-part")
        nodes = [box] if box else soup.find_all("p")
        text = " ".join(n.get_text(" ", strip=True) for n in nodes)
        if len(text) > 300:
            return text[:12000]
    except Exception as e:
        print("direct fetch failed:", link, e, flush=True)
    # backup: a free reader service opens the page from its own servers
    r = requests.get("https://r.jina.ai/" + link, timeout=60)
    r.raise_for_status()
    return r.text[:20000]

def rich(text):
    links = []
    def hide(m):
        url = m.group("url") or m.group("bare")
        url = url.rstrip(".,;:")
        tail = (m.group("bare") or "")[len(url):] if m.group("bare") else ""
        label = m.group("label") or url.split("/")[2].replace("www.", "")
        links.append(f'<a href="{html.escape(url)}">{html.escape(label)}</a>')
        return f"\x00{len(links) - 1}\x00{tail}"
    text = re.sub(r"\[(?P<label>[^\]\n]+)\]\((?P<url>https?://[^\s)]+)\)|(?P<bare>https?://[^\s<>()\]]+)",
                  hide, str(text))
    out = html.escape(text)
    out = re.sub(r"\*\*\s*`([^`\n]+)`\s*\*\*", r"`\1`", out)  # mono cannot sit inside bold
    out = re.sub(r"(?m)^#{1,4}\s*(.+)$", r"<b><u>\1</u></b>", out)
    out = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", out)
    out = re.sub(r"\+\+(.+?)\+\+", r"<u>\1</u>", out)
    out = re.sub(r"`([^`\n]+)`", r"<code>\1</code>", out)
    return re.sub(r"\x00(\d+)\x00", lambda m: links[int(m.group(1))], out)

def summarize(text):
    raw = summarize_raw(PROMPT + text)
    if raw.strip().upper().startswith("SKIP"):
        return "SKIP"
    d = json.loads(raw[raw.find("{"):raw.rfind("}") + 1])
    points = "\n\n".join("🔹 " + rich(p[:350]) for p in d["points"][:5])
    tags = " ".join("#" + re.sub(r"\W", "", t) for t in [d.get("gs", "")] + d.get("tags", [])[:2] if t)
    return (f"📌 <b>{html.escape(d['title'][:200])}</b>\n"
            f"🏛 <i>{html.escape(d.get('ministry', '')[:150])}</i>\n\n"
            f"🧠 <b>In simple words</b>\n{rich(d.get('summary', '')[:600])}\n\n<b>KEY FACTS</b>\n{points}\n\n"
            f"🎯 <b>Exam angle:</b> {rich(d.get('why', '')[:300])}\n\n{tags}")

def fmt(note):  # notes saved before this update are plain text
    return note if note.startswith("📌") else html.escape(note[:3000])

def key(link):
    return hashlib.md5(link.encode()).hexdigest()[:16]

def keyboard(link, saved_button=True):
    rows = [[{"text": "📖 Read full article", "url": link}]]
    if saved_button:
        rows.append([{"text": "📝 Quiz me", "callback_data": "q:" + key(link)},
                {"text": "🔖 Save", "callback_data": "s:" + key(link)}])
    return {"inline_keyboard": rows}

def find_note(k):
    if DB:
        return db("SELECT link, note FROM notes WHERE substr(md5(link),1,16)=%s", (k,))
    return next(((l, n) for l, n in memory_notes.items() if key(l) == k), None)

memory_saved = set()

def show_saved(chat):
    if DB:
        with psycopg.connect(DB) as c:
            rows = c.execute("SELECT n.link, n.note FROM saved s JOIN notes n USING (link) "
                             "ORDER BY n.added DESC LIMIT 10").fetchall()
    else:
        rows = [(l, memory_notes[l]) for l in list(memory_saved)[-10:] if l in memory_notes]
    if not rows:
        return tg("sendMessage", chat_id=chat, text="Nothing saved yet.")
    for link, note in rows:
        tg("sendMessage", chat_id=chat, text=fmt(note), parse_mode="HTML",
           reply_markup=keyboard(link))
        time.sleep(3)

GROQ_KEY = os.getenv("GROQ_API_KEY")
TAVILY_KEY = os.getenv("TAVILY_API_KEY")
GROQ_MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b")
LANGS = {"en": "very easy English", "gu": "simple Gujarati", "hi": "simple Hindi"}
language = {"code": "en", "chosen": False}

def lang_rule(prompt):
    rule = f"\n\nWrite all readable text in {LANGS[language['code']]}."
    if "JSON" in prompt:
        return rule + " Keep JSON keys, tags, gs values and the word SKIP in English."
    return rule + " Reply in plain text only, never JSON or code blocks."

def groq(prompt, model=None):
    r = requests.post("https://api.groq.com/openai/v1/chat/completions",
        headers={"Authorization": f"Bearer {GROQ_KEY}"},
        json={"model": model or GROQ_MODEL, "messages": [{"role": "user", "content": prompt}]}, timeout=90)
    r.raise_for_status()
    return r.json()["choices"][0]["message"]["content"].strip()

def wrong_script(text):
    """True if the reply uses a script outside the chosen language."""
    text = text.replace("\u0964", "").replace("\u0965", "")  # Indian full stops
    bad = "\u0400-\u04ff\u0600-\u06ff\u0980-\u0a7f\u0b00-\u0dff\u0e00-\u0e7f\u3040-\u30ff\u4e00-\u9fff\uac00-\ud7af"
    if language["code"] != "hi":
        bad += "\u0900-\u097f"
    if language["code"] != "gu":
        bad += "\u0a80-\u0aff"
    return bool(re.search(f"[{bad}]", text))

def summarize_raw(prompt):
    for attempt in range(3):
        out = summarize_once(prompt)
        if not wrong_script(out):
            return out
        print(f"wrong language in reply, retrying ({attempt + 1})", flush=True)
        prompt += (f"\n\nIMPORTANT: write only in {LANGS[language['code']]}. "
                   "Never use Bengali or any other language or script, except English names.")
    raise RuntimeError("AI kept replying in the wrong language")

def summarize_once(prompt):
    try:
        return gemini(prompt + lang_rule(prompt))
    except Exception as e:
        if not GROQ_KEY:
            raise
        print("Gemini failed, using Groq:", e, flush=True)
        return groq(prompt[:15000] + lang_rule(prompt))  # small free-plan token limit

def set_language(chat, text):
    code = text.partition(" ")[2].strip().lower()
    if code not in LANGS:
        buttons = [[{"text": t, "callback_data": "l:" + c}
                    for t, c in (("English", "en"), ("ગુજરાતી", "gu"), ("हिन्दी", "hi"))]]
        return tg("sendMessage", chat_id=chat, text="Choose a language:",
                  reply_markup={"inline_keyboard": buttons})
    language.update(code=code, chosen=True)
    if DB:
        db("INSERT INTO state VALUES ('lang', %s) ON CONFLICT (name) DO UPDATE SET value = EXCLUDED.value",
           (list(LANGS).index(code),))
    tg("sendMessage", chat_id=chat, text={"en": "Language: English", "gu": "ભાષા: ગુજરાતી",
                                          "hi": "भाषा: हिन्दी"}[code])

def gemini(prompt):
    r = requests.post(
        f"https://generativelanguage.googleapis.com/v1beta/models/{MODEL}:generateContent",
        headers={"x-goog-api-key": GEMINI_KEY},
        json={"contents": [{"parts": [{"text": prompt}]}]}, timeout=60)
    r.raise_for_status()
    return "".join(p.get("text", "") for p in r.json()["candidates"][0]["content"]["parts"]).strip()

def tg(method, **data):
    if "text" in data:
        data["text"] = re.sub(r"[ \t]*【[^】\n]*】", "", data["text"])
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
        tg("sendMessage", chat_id=chat, text=fmt(note), parse_mode="HTML",
           link_preview_options={"is_disabled": True}, reply_markup=keyboard(link))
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

topics, topic_cache, memory_log = {}, {}, []
NO_REPEAT = 12 * 3600

HOURS_CHOICES = (4, 6, 12, 24, 48, 72)
gap = {"value": 72}  # hours before a question may come again

def log_table():
    db("CREATE TABLE IF NOT EXISTS mcq_log (chat TEXT, question TEXT, answer TEXT, at TIMESTAMPTZ DEFAULT now())")
    db("ALTER TABLE mcq_log ADD COLUMN IF NOT EXISTS options TEXT")
    db("ALTER TABLE mcq_log ADD COLUMN IF NOT EXISTS why TEXT")

def recent_questions(chat):
    """(question, answer) pairs asked in this chat within the repeat gap."""
    if DB:
        log_table()
        with psycopg.connect(DB) as c:
            return c.execute("SELECT question, answer FROM mcq_log WHERE chat=%s "
                             "AND at > now() - make_interval(hours => %s) ORDER BY at",
                             (chat, gap["value"])).fetchall()
    return [(r[1], r[2]) for r in memory_log if r[0] == chat and time.time() - r[3] < gap["value"] * 3600]

def log_question(chat, question, correct, options, why):
    saved = json.dumps(options, ensure_ascii=False)
    if DB:
        log_table()
        db("INSERT INTO mcq_log (chat, question, answer, options, why) VALUES (%s,%s,%s,%s,%s)",
           (chat, question, correct, saved, why))
    else:
        memory_log.append((chat, question, correct, time.time(), saved, why))

def logged(chat, hours):
    """Full MCQs asked in the last hours, one of each, for revision."""
    if DB:
        log_table()
        with psycopg.connect(DB) as c:
            rows = c.execute("SELECT question, answer, options, why FROM mcq_log WHERE chat=%s AND options "
                             "IS NOT NULL AND at > now() - make_interval(hours => %s)", (chat, hours)).fetchall()
    else:
        rows = [(r[1], r[2], r[4], r[5]) for r in memory_log if r[0] == chat and time.time() - r[3] < hours * 3600]
    return list({r[0]: r for r in rows}.values())

def hour_buttons(prefix):
    return {"inline_keyboard": [[{"text": f"{h}h", "callback_data": f"{prefix}:{h}"} for h in row]
                                for row in (HOURS_CHOICES[:3], HOURS_CHOICES[3:])]}

def chosen_hours(text):
    value = text.partition(" ")[2].strip().lower().rstrip("h")
    return int(value) if value.isdigit() and int(value) in HOURS_CHOICES else None

def set_repeat(chat, text):
    hours = chosen_hours(text)
    if not hours:
        return tg("sendMessage", chat_id=chat, reply_markup=hour_buttons("g"),
                  text=f"A question won't repeat for {gap['value']}h. Choose a new gap:")
    gap["value"] = hours
    if DB:
        db("INSERT INTO state VALUES ('gap', %s) ON CONFLICT (name) DO UPDATE SET value = EXCLUDED.value", (hours,))
    tg("sendMessage", chat_id=chat, text=f"Done. No question repeats for {hours}h.")

def revise_command(chat, text):
    hours = chosen_hours(text)
    if not hours:
        return tg("sendMessage", chat_id=chat, reply_markup=hour_buttons("x"),
                  text="Revise MCQs asked in the last:")
    rows = logged(chat, hours)
    if not rows:
        return tg("sendMessage", chat_id=chat, text=f"No MCQs logged in the last {hours}h.")
    picked = random.sample(rows, min(10, len(rows)))
    tg("sendMessage", chat_id=chat, text=f"🔁 Revision: {len(picked)} of {len(rows)} MCQs from the last {hours}h")
    send_questions(chat, [(q, json.loads(o), a, why, "", "") for q, a, o, why in picked], True, log=False)

def is_repeat(question, correct, old):
    same = lambda a, b, limit: SequenceMatcher(None, a.lower(), b.lower()).ratio() > limit
    return any(same(question, q, 0.8) and same(correct, a, 0.7) for q, a in old)

AR_OPTIONS = ["Both A and R are true, and R explains A", "Both A and R are true, but R does not explain A",
              "A is true, but R is false", "A is false, but R is true"]
# pattern: (fixed options or None, how to write it)
PATTERNS = {
    "direct": (None, "one short question on a single fact (year, amount, age limit, department, beneficiary)"),
    "statements": (["Only I", "Only II", "Both I and II", "Neither I nor II"],
                   "two statements numbered I and II on separate lines, then ask which are correct"),
    "how_many": (["Only one", "Only two", "All three", "None"],
                 "three statements numbered 1 to 3 on separate lines, then ask how many are correct"),
    "match": (None, "match the following: items P, Q, R, S on separate lines, then their partners 1 to 4 in mixed "
                    "order on separate lines; each option is a code such as P-2, Q-4, R-1, S-3"),
    "pairs": (["Only one", "Only two", "All three", "None"],
              "three numbered pairs (scheme or feature - detail) on separate lines, then ask how many pairs are "
              "correctly matched"),
    "assertion": (AR_OPTIONS, "Assertion (A) and Reason (R) on separate lines, then ask for the correct choice"),
    "not": (None, "ask which one of the four options is NOT correct or NOT part of the scheme"),
    "scenario": (None, "describe a person in 1 or 2 lines, then ask which scheme or benefit applies to them"),
    "order": (None, "four events or schemes numbered 1 to 4 on separate lines, to be put in order of year; only "
                    "if the notes give all four years"),
}
# how often each pattern appears for each exam
EXAMS = {
    "gsssb": {"direct": 5, "match": 2, "not": 2, "scenario": 2, "statements": 1},
    "gpsc": {"direct": 2, "statements": 3, "match": 2, "not": 2, "pairs": 1, "assertion": 1, "order": 1},
    "upsc": {"how_many": 3, "statements": 2, "pairs": 2, "assertion": 2, "match": 1, "scenario": 1},
}
EXAMS["mixed"] = {p: sum(mix.get(p, 0) for mix in EXAMS.values()) for p in PATTERNS}
exam, pattern_decks = {"value": "mixed"}, {}

def next_pattern(chat):
    """Deal patterns like cards, so the same type rarely comes twice in a row."""
    deck = pattern_decks.setdefault((chat, exam["value"]), [])
    if not deck:
        deck.extend(p for p, n in EXAMS[exam["value"]].items() for _ in range(n))
        random.shuffle(deck)
    return deck.pop()

def pattern_rules(patterns):
    """The code, not the AI, picks each pattern and which choice is right for fixed-choice ones."""
    lines = []
    for i, name in enumerate(patterns, 1):
        options, how = PATTERNS[name]
        line = f'Question {i}: type "{name}": {how}.'
        if options:
            line += f" Use exactly these options in this order: {json.dumps(options)}. Correct option: " \
                    f'"{random.choice(options)}".'
        lines.append(line)
    return ("\n".join(lines) + "\nMake a false statement by changing one real detail so it looks believable. "
            "Wrong options must be close and believable. If the notes lack the facts for a type, write a "
            '"direct" question instead. ')

def set_exam(chat, text):
    value = text.partition(" ")[2].strip().lower()
    if value not in EXAMS:
        return tg("sendMessage", chat_id=chat,
                  text=f"Current style: {exam['value']}. Use /exam gpsc, /exam gsssb, /exam upsc or /exam mixed")
    exam["value"] = value
    if DB:
        db("INSERT INTO state VALUES ('exam', %s) ON CONFLICT (name) DO UPDATE SET value = EXCLUDED.value",
           (list(EXAMS).index(value),))
    tg("sendMessage", chat_id=chat, text=f"Question style set to {value}.")

def checked(questions, notes):
    """A second AI pass keeps only questions whose marked answer the notes really support."""
    items = [{"id": i, "question": q["question"], "options": q["options"],
              "marked_answer": q["options"][int(q["answer"])], "explanation": q["explanation"]}
             for i, q in enumerate(questions)]
    raw = summarize_raw(
        "Check these MCQs against the NOTES. Fail a question only if its marked answer is wrong or not supported "
        "by the notes, or a second option is also correct. Different wording is fine. In statement questions, "
        "a statement changed on purpose to be false is fine. "
        "Return only a JSON list of the ids that pass.\n\nMCQS:\n" + json.dumps(items, ensure_ascii=False)
        + "\n\nNOTES:\n" + notes)
    passed = {int(i) for i in json.loads(raw[raw.find("["):raw.rfind("]") + 1])}
    return [q for i, q in enumerate(questions) if i in passed]

def make_questions(chat, count, row=None, scope=SCOPE):
    """Return up to count new questions as (question, options, correct, why, link, note).
    row is one (link, note) pair, a list of them, or None for random saved notes."""
    old, found, used = list(recent_questions(chat)), [], []
    for _ in range(3):
        rows = row if isinstance(row, list) else [row] if row else []
        while not row and len(rows) < count:
            r = pick_note()
            if not r or r in rows:
                break
            rows.append(r)
            asked.add(r[0])
        if not rows:
            break
        notes = "\n\n".join(f"NOTE {i}:\n{n[:2800]}" for i, (_, n) in enumerate(rows))
        avoid = "\n".join("- " + q[:150] for q, _a in (old + used)[-30:])
        patterns = [next_pattern(chat) for _ in range(count + 2)]
        raw = summarize_raw(
            scope + f"Write exactly {count + 2} different GPSC-style MCQs using only facts in these notes. "
            f"Spread the questions evenly across all the notes. "
            f"Difficulty level {level['value']} of 7, {LEVELS[level['value']]}. "
            + pattern_rules(patterns) +
            "Return only a JSON list: "
            '[{"note": 0, "type": "direct", "question": "...", "options": ["4 strings"], "answer": 0, '
            '"explanation": "short; for statements say which are false and give the true fact"}]'
            + (f"\n\nDo not repeat or reword these; test different facts:\n{avoid}" if avoid else "")
            + "\n\nNOTES:\n" + notes)
        drafts = [q for q in json.loads(raw[raw.find("["):raw.rfind("]") + 1])
                  if len(q["options"]) == 4 and 0 <= int(q["answer"]) < 4]
        passed = checked(drafts, notes)
        print(f"MCQ drafts: {len(drafts)}, passed check: {len(passed)}", flush=True)
        for q in passed:
            fixed = PATTERNS.get(q.get("type"), (None,))[0]
            options = list(q["options"])
            if len(options) != 4:
                continue
            correct = options[int(q["answer"])]
            if not fixed:
                random.shuffle(options)
            if len(found) == count or is_repeat(q["question"], correct, old + used):
                continue
            used.append((q["question"], correct))
            link, note = rows[min(int(q.get("note", 0)), len(rows) - 1)]
            found.append((q["question"], options, correct, q["explanation"], link, note))
        if len(found) == count:
            break
    return found

def send_questions(chat, questions, numbered, log=True):
    for n, (question, options, correct, why, link, note) in enumerate(questions, 1):
        qid = str(time.time_ns())
        quizzes[qid] = (options.index(correct), options, why, link, note)
        head = f"Q{n}. " if numbered else ""
        body = head + question + "\n\n" + "\n\n".join(f"{l}) {o}" for l, o in zip("ABCD", options))
        tg("sendMessage", chat_id=chat, text=body, reply_markup={"inline_keyboard": [[
            {"text": l, "callback_data": f"a:{qid}:{i}"} for i, l in enumerate("ABCD")]]})
        if log:
            log_question(chat, question, correct, options, why)
        if numbered:
            time.sleep(3)

NO_NEW = "No new questions left here for now. Try another topic, or /mcq for a random one."

def ask(chat, row=None, quiet=False):
    questions = make_questions(chat, 1, row)
    if not questions:
        if not quiet:
            tg("sendMessage", chat_id=chat, text=NO_NEW)
        return False
    send_questions(chat, questions, False)
    return True

def ask_five(chat, row=None, quiet=False):
    if not quiet:
        tg("sendMessage", chat_id=chat, text="🧠 Making 5 questions…")
    questions = make_questions(chat, 5, row)
    if not questions:
        if not quiet:
            tg("sendMessage", chat_id=chat, text=NO_NEW)
        return False
    send_questions(chat, questions, True)
    return True

def next_quiz(chat, make):
    """Stay on this chat's chosen topic; random notes if none is chosen."""
    try:
        topic = topics.get(chat)
        if not topic:
            return make(chat)
        if make is ask_five:
            tg("sendMessage", chat_id=chat, text="🧠 Making 5 questions…")
        for _ in range(3):  # if one scheme gives nothing usable, move to the next
            rows = topic_rows(chat, topic, 3 if make is ask_five else 1)
            if not rows:
                return
            if make(chat, rows, quiet=True):
                return
        tg("sendMessage", chat_id=chat, text=NO_NEW)
    except Exception as e:
        print("quiz failed:", str(e).replace(TOKEN, "***"), flush=True)
        tg("sendMessage", chat_id=chat, text="Couldn't make the quiz. Try again later.")

SCHEME_WORDS = {"scheme", "schemes", "yojana", "yojna", "yojnas", "yojanas", "sarkari", "યોજના", "યોજનાઓ"}
FILLER_WORDS = {"government", "govt", "gujarat", "gujrat", "india", "indian", "central", "of", "the", "ni", "na",
                "ગુજરાત", "ભારત"}
topic_lists, decks = {}, {}
SCHEME_URL = "https://dbtgujarat.guj.nic.in/scheme/schemelist"
BUILT_IN = {
    'Education': "Chief Minister's Scholarship Scheme; RTE Student Assistance; Mukhyamantri Gyan Sadhana Merit Scholarship; PM Poshan Scheme; Shodh Research Scholarship; Shahid Veer Kinariwala Student Group Insurance",
    'Health and Family Welfare': 'Janani Suraksha Yojana; Janani Shishu Suraksha Karyakram; Kasturba Poshan Sahay Yojana; Namo Shree Yojana; Nikshay Poshan Yojana; Pradhan Mantri Matru Vandana Yojana',
    'Women and Child Development': 'Destitute Widow Pension Scheme; Scheme for Adolescent Girls; Supplementary Nutrition Programme under ICDS; Swadhar Greh; National Creche Scheme',
    'Labour and Employment': 'Apprentice Protsahak Stipend Yojana; Mukhyamantri Kaushalya Protsahan Yojana; Shramyogi Accidental Death Assistance',
    'Food and Civil Supply': 'National Food Security Act Gujarat; Pulses Distribution under PDS Gujarat; Double Fortified Salt Distribution Gujarat; Mukhyamantri Garib Kalyan Package',
    'Industries and Mines': 'Shri Vajpayee Bankable Yojana; Dattopant Thengadi Artisan Interest Subsidy Scheme; Jyoti Gramodyog Vikas Yojana; Shravan Tirth Darshan Yojana; Kailash Mansarovar Yatra Assistance Gujarat',
    'Forests and Environment': 'Vruksh Kheti Yojana; Green India Mission Gujarat; National Bamboo Mission Gujarat',
    'Social Justice and Empowerment': 'Dr. Ambedkar Awas Yojana; Mukhyamantri Bal Seva Yojana; Palak Mata Pita Yojana; Sant Surdas Yojana; Saraswati Sadhana Yojana; Indira Gandhi National Old Age Pension Scheme; PM YASASVI Scholarship',
    'Agriculture': 'Mukhyamantri Kisan Sahay Yojana; Kisan Parivahan Yojana; Rashtriya Krishi Vikas Yojana; Soil Health Card Scheme; Paramparagat Krishi Vikas Yojana; Pradhan Mantri Matsya Sampada Yojana; Krishi Rahat Package Gujarat',
    'Tribal Development': 'Vanbandhu Kalyan Yojana; Halpati Housing Scheme; Vidhya Sadhana Bicycle Gift Scheme; Talent Pool School Voucher Scheme; Integrated Dairy Development Project Gujarat',
    'Sports and Culture': 'Khel Mahakumbh; Shaktidoot Yojana; Khel Pratibha Puraskar Yojana; Guru Shishya Parampara Gujarat',
}
scheme_db = [(n.strip(), d) for d, names in BUILT_IN.items() for n in names.split(";")]  # (name, department)
DEPARTMENT_WORDS = {
    "agriculture": "Agriculture", "farmer": "Agriculture", "farmers": "Agriculture", "kisan": "Agriculture",
    "khedut": "Agriculture", "women": "Women", "mahila": "Women", "child": "Women", "tribal": "Tribal",
    "adivasi": "Tribal", "education": "Education", "health": "Health", "labour": "Labour", "shramik": "Labour",
    "sports": "Sports", "industry": "Industries", "forest": "Forest", "food": "Food", "social": "Social"}

def parse_schemes(text):
    """Read 'Department ...: N Scheme(s)' headings and the N names under each."""
    heads = list(re.finditer(r"([^\n]*Department[^\n:]*?|[^\n]*Climate Change[^\n:]*?)\s*:?\s*(\d+)\s*Scheme\(s\)", text))
    found = {}
    for i, head in enumerate(heads):
        dept = head.group(1).strip(" #*\t")
        end = heads[i + 1].start() if i + 1 < len(heads) else len(text)
        left = int(head.group(2))
        for line in text[head.end():end].split("\n"):
            name = re.sub(r"^[\s*•\-]*(\d+\s*[.)])?\s*", "", line)
            name = re.sub(r"\(?\b[A-Z]{2,4}\s?-\s?\d+[A-Za-z0-9/]*\)?", "", name)  # budget codes
            name = re.sub(r"\s+(State|CSS)\s*$", "", " ".join(name.split())).strip(" -*")
            if left and len(name) > 5 and re.search("[A-Za-z]{3}", name):
                left -= 1
                found.setdefault(name, dept)
    return list(found.items())

def page_texts():
    try:
        yield BeautifulSoup(get(SCHEME_URL).text, "html.parser").get_text("\n", strip=True)
    except Exception as e:
        print("scheme page failed:", e, flush=True)
    if TAVILY_KEY:  # second route if the site refuses the server
        r = requests.post("https://api.tavily.com/extract", headers={"Authorization": f"Bearer {TAVILY_KEY}"},
                          json={"urls": [SCHEME_URL], "extract_depth": "advanced"}, timeout=90)
        r.raise_for_status()
        yield "\n".join(x.get("raw_content") or "" for x in r.json()["results"])

def discover_schemes():
    """When the portal is down: collect scheme names that trusted pages really print."""
    found = []
    for dept in BUILT_IN:
        try:
            r = requests.post("https://api.tavily.com/search", headers={"Authorization": f"Bearer {TAVILY_KEY}"},
                              json={"query": f"Gujarat government {dept} schemes list yojana", "max_results": 6,
                                    "include_domains": TRUSTED, "include_raw_content": True}, timeout=60)
            r.raise_for_status()
            text = "\n\n".join((x.get("raw_content") or x.get("content") or "")[:4000]
                                for x in r.json()["results"] if trusted(x["url"]))
            if not text:
                continue
            raw = summarize_raw("From the TEXT, list names of schemes run in Gujarat by the Gujarat or India "
                                "government. Copy each name exactly as written. Skip other states. Return only "
                                "a JSON list of strings.\n\nTEXT:\n" + text)
            for name in json.loads(raw[raw.find("["):raw.rfind("]") + 1]):
                name = " ".join(str(name).split())
                if 5 < len(name) < 120 and name.lower() in " ".join(text.split()).lower():  # no invented names
                    found.append((name, dept))
        except Exception as e:
            print(f"discovery failed for {dept}:", str(e).replace(TOKEN, "***"), flush=True)
    return found

def add_schemes(rows):
    """Merge into the list; a scheme already there is not added twice."""
    have = {name.lower() for name, _ in scheme_db}
    new = []
    for name, dept in rows:
        if name.lower() not in have:
            have.add(name.lower())
            new.append((name, dept))
    scheme_db.extend(new)
    if DB:
        with psycopg.connect(DB) as c:
            c.cursor().executemany("INSERT INTO scheme_db (name, dept) VALUES (%s,%s) "
                                   "ON CONFLICT (name) DO UPDATE SET at = now()", rows)
    return len(new)

def refresh_schemes():
    """Read the official portal; if it fails, use other trusted sites. Returns (source, new names)."""
    try:
        for text in page_texts():
            rows = parse_schemes(text)
            if len(rows) >= 200:  # shorter means a broken page
                return "the official portal", add_schemes(rows)
    except Exception as e:
        print("portal failed:", str(e).replace(TOKEN, "***"), flush=True)
    rows = discover_schemes() if TAVILY_KEY else []
    if rows:
        return "other trusted sites", add_schemes(rows)
    return None, 0

def load_schemes():
    """At start: use the saved list, and read the portal again if it is missing or over 7 days old."""
    try:
        old = True
        if DB:
            db("CREATE TABLE IF NOT EXISTS scheme_db (name TEXT PRIMARY KEY, dept TEXT, at TIMESTAMPTZ DEFAULT now())")
            with psycopg.connect(DB) as c:
                saved = c.execute("SELECT name, dept FROM scheme_db").fetchall()
            have = {name.lower() for name, _ in scheme_db}
            scheme_db.extend(row for row in saved if row[0].lower() not in have)
            old = db("SELECT coalesce(max(at) < now() - interval '7 days', true) FROM scheme_db")[0]
        if old:
            refresh_schemes()
    except Exception as e:
        print("scheme list not loaded:", e, flush=True)

def schemes_command(chat, text):
    if text.startswith("/refresh"):
        tg("sendMessage", chat_id=chat, text="Looking for schemes. This can take a few minutes…")
        source, new = refresh_schemes()
        tg("sendMessage", chat_id=chat, text=f"Added {new} new schemes from {source}." if source else
           "Couldn't reach any source now. The saved list still works.")
    counts = Counter(dept for _, dept in scheme_db)
    tg("sendMessage", chat_id=chat, text=f"{len(gujarat_pool())} schemes for Gujarat questions:\n\n"
       + "\n".join(f"{d}: {n}" for d, n in counts.most_common()))

def gujarat_pool():
    return list(dict.fromkeys(GUJARAT_SCHEMES + [name for name, _ in scheme_db]))

def shuffled(names):
    """Deck order: well-known schemes (asked most) alternate with the rest of the database."""
    top = [n for n in names if n in GUJARAT_SCHEMES or n in INDIA_SCHEMES]
    rest = [n for n in names if n not in top]
    random.shuffle(top)
    random.shuffle(rest)
    deck = []
    while top or rest:
        deck += [group.pop() for group in (top, rest) if group]
    return deck[::-1]  # cards are taken from the end

def topic_schemes(topic):
    """Return (names, trusted). A broad topic gives many schemes; a specific one gives only itself."""
    words = set(re.findall(r"[^\s,.-]+", topic.lower()))
    if words <= SCHEME_WORDS | FILLER_WORDS:
        if words & {"gujarat", "gujrat", "ગુજરાત"}:
            return gujarat_pool(), True
        if words & {"india", "indian", "central", "ભારત"}:
            return INDIA_SCHEMES, True
        return list(dict.fromkeys(gujarat_pool() + INDIA_SCHEMES)), True
    if not words & SCHEME_WORDS:
        return [topic], False
    extra = words - SCHEME_WORDS - FILLER_WORDS
    if words & {"gujarat", "gujrat", "ગુજરાત"} and len(extra) == 1:
        key_word = DEPARTMENT_WORDS.get(next(iter(extra)))
        names = [n for n, d in scheme_db if key_word and key_word in d]
        if names:
            return names, True
    if topic.lower() not in topic_lists:
        try:
            raw = summarize_raw(
                SCOPE + f"A student asked for MCQs on '{topic}'. If this is the name of one scheme, return a JSON "
                "list with only that name. If it is a group of schemes (for example by sector or beneficiary), "
                "return a JSON list of up to 12 real scheme names in that group. Return only the JSON list.")
            names = json.loads(raw[raw.find("["):raw.rfind("]") + 1])
            topic_lists[topic.lower()] = [str(n) for n in names][:12] or [topic]
        except Exception as e:
            print("could not list schemes:", str(e).replace(TOKEN, "***"), flush=True)
            return [topic], False
    return topic_lists[topic.lower()], False

def topic_rows(chat, topic, want):
    """Notes for the next question(s). Every scheme in a group gets a turn before any repeats."""
    names, trusted = topic_schemes(topic)
    deck = decks.setdefault((chat, topic.lower()), [])
    rows, tried = [], set()
    while len(rows) < min(want, len(names)) and len(tried) < len(names):
        if not deck:
            deck.extend(shuffled(names))
        name = deck.pop()
        if name in tried:
            continue
        tried.add(name)
        row = scheme_note(chat, name, trusted)
        if row:
            rows.append(row)
        elif len(tried) >= want + 2:  # do not search forever
            break
    if not rows:
        tg("sendMessage", chat_id=chat, text="No question this time. Only Gujarat and India schemes with a "
                                             "trusted source are covered.")
    return rows

def scheme_note(chat, topic, trusted):
    """Make (or reuse) a note on one topic, so the MCQ buttons work on it."""
    if topic.lower() in topic_cache:
        return topic_cache[topic.lower()]
    link = "https://www.google.com/search?hl=en&q=" + requests.utils.quote(topic)
    saved = find_note(key(link))
    if saved:
        topic_cache[topic.lower()] = tuple(saved)
        return topic_cache[topic.lower()]
    tg("sendMessage", chat_id=chat, text=f"📚 Preparing MCQ on {topic}…")
    prompt = STYLE + f"Give the exam facts on '{topic}'."
    if not trusted:  # our own scheme lists need no scope check
        prompt += " If it is about another state's scheme, reply only OUT OF SCOPE in English."
    try:
        body = grounded(prompt, [f"{topic} official Gujarat India government"])
    except Exception as e:
        print("search unavailable:", e, flush=True)
        tg("sendMessage", chat_id=chat, text=f"Skipped {topic}: no trusted source found.")
        return None
    if body.strip().upper().startswith("OUT OF SCOPE"):
        return None
    note = f"📌 <b>{html.escape(topic)}</b>\n\n{rich(flatten(body)[:2800].rsplit(chr(10), 1)[0])}"
    save_note(link, note)
    topic_cache[topic.lower()] = link, note
    return link, note

def quiz_command(chat, text):
    command, _, topic = text.partition(" ")
    if topic.strip():
        topics[chat] = topic.strip()
    else:
        topics.pop(chat, None)  # plain /mcq goes back to random
    next_quiz(chat, ask_five if command.startswith("/quiz5") else ask)

votes, showing = {}, set()
EXPLAIN_SECONDS = 25

def hide_explanation(chat, message_id, qid):
    showing.discard(qid)
    try:
        tg("deleteMessage", chat_id=chat, message_id=message_id)
    except Exception as e:
        print("could not delete explanation:", str(e).replace(TOKEN, "***"), flush=True)

def quiz_tap(cb, chat):
    """Everyone answers once; the explanation is shown only on request, then deleted."""
    kind, qid, *rest = cb["data"].split(":")
    quiz = quizzes.get(qid)
    def toast(text="", alert=False):
        tg("answerCallbackQuery", callback_query_id=cb["id"], text=text[:200], show_alert=alert)
    if not quiz:
        return toast("This question has expired. Send /mcq.")
    right, options, why, link, note = quiz
    picks = votes.setdefault(qid, {})
    user = cb["from"]["id"]
    def responses():
        return "\n".join(f"{n[:15]}: {'ABCD'[c]} {'✅' if c == right else '❌'}" for n, c in picks.values())
    if kind == "w":
        if user not in picks:
            return toast("Answer first to see what others chose.", True)
        return toast(responses(), True)
    if kind == "v":
        if user not in picks:
            return toast("Answer first, then open the explanation.")
        if qid in showing:
            return toast("The explanation is already on screen.")
        toast()
        text = (f"💡 <b>Answer: {'ABCD'[right]}) {html.escape(options[right])}</b>\n\n{html.escape(why)}\n\n"
                f"<i>⏳ Disappears in {EXPLAIN_SECONDS} seconds</i>")
        sent = tg("sendMessage", chat_id=chat, text=text, parse_mode="HTML",
                  reply_parameters={"message_id": cb["message"]["message_id"]})
        showing.add(qid)
        threading.Timer(EXPLAIN_SECONDS, hide_explanation, (chat, sent["message_id"], qid)).start()
        return
    if user in picks:
        return toast(f"You already chose {'ABCD'[picks[user][1]]}.")
    choice = int(rest[0])
    picks[user] = (cb["from"].get("first_name", ""), choice)
    mine = "✅ Correct!" if choice == right else "❌ Wrong"
    toast(f"{mine}\n\n{responses()}", True)
    question = cb["message"].get("text", "").split("\n\n👥")[0]
    names = ", ".join(n for n, _ in picks.values())
    buttons = [[{"text": l, "callback_data": f"a:{qid}:{i}"} for i, l in enumerate("ABCD")],
               [{"text": "💡 Explanation", "callback_data": f"v:{qid}"},
                {"text": "👥 Responses", "callback_data": f"w:{qid}"}],
               [{"text": "Next question ▶", "callback_data": "next"},
                {"text": "🧠 5 MCQs", "callback_data": "five"}]]
    if note == "exam":
        buttons[-1] = [{"text": "Next exam question ▶", "callback_data": "enext"},
                       {"text": "🧠 5 exam MCQs", "callback_data": "efive"}]
    if note == "latest":
        buttons[-1] = [{"text": "Next latest question ▶", "callback_data": "lnext"},
                       {"text": "🧠 5 latest MCQs", "callback_data": "lfive"}]
    if note == "book":
        buttons[-1] = [{"text": "Next book question ▶", "callback_data": "bnext"},
                       {"text": "🧠 5 book MCQs", "callback_data": "bfive"}]
    tg("editMessageText", chat_id=chat, message_id=cb["message"]["message_id"],
       text=f"{question}\n\n👥 Answered: {names}"[:4096], reply_markup={"inline_keyboard": buttons})

LEVELS = {
    1: "very easy: direct one-fact recall with clearly different options",
    2: "easy: direct questions on important facts",
    3: "medium: normal GPSC standard, mixing direct and two-statement questions",
    4: "hard: statement-based and matching questions with close, confusing options",
    5: "very hard: multi-statement, assertion-reason and matching questions that link several facts, "
       "with very close options",
    6: "expert: every question has tricky statements where one small detail (year, amount, age limit, "
       "department) may be subtly changed",
    7: "toughest: multi-statement questions combining several facts, with very subtle traps and "
       "near-identical choices"}
level = {"value": 3}

def set_level(chat, text):
    value = text.partition(" ")[2].strip()
    if value not in ("1", "2", "3", "4", "5", "6", "7"):
        buttons = [[{"text": str(n), "callback_data": f"d:{n}"} for n in row]
                   for row in ((1, 2, 3, 4), (5, 6, 7))]
        return tg("sendMessage", chat_id=chat,
                  text=f"Current level: {level['value']}. Choose difficulty (1 easiest, 7 hardest):",
                  reply_markup={"inline_keyboard": buttons})
    level["value"] = int(value)
    if DB:
        db("INSERT INTO state VALUES ('level', %s) ON CONFLICT (name) DO UPDATE SET value = EXCLUDED.value",
           (level["value"],))
    tg("sendMessage", chat_id=chat, text=f"Difficulty set to level {value}.")

def answer(cb):
    chat = str(cb["message"]["chat"]["id"])
    row = find_note(cb["data"][2:]) if cb["data"][:2] in ("q:", "s:", "f:") else None
    toast = ""
    if chat in CHATS and cb["data"].startswith(("T:", "N:", "E:")):
        return test_tap(cb, chat)
    if chat in CHATS and cb["data"].startswith(("a:", "v:", "w:")):
        return quiz_tap(cb, chat)
    if chat in CHATS and cb["data"].startswith("s:") and row:
        if DB: db("INSERT INTO saved VALUES (%s) ON CONFLICT DO NOTHING", (row[0],))
        else: memory_saved.add(row[0])
        toast = "Saved ✅ See /saved"
    tg("answerCallbackQuery", callback_query_id=cb["id"], text=toast)
    if chat not in CHATS or cb["data"].startswith("s:"): return
    if cb["data"].startswith("d:"): return set_level(chat, "/level " + cb["data"][2:])
    if cb["data"][:2] in ("t:", "y:", "k:", "j:"): return toggle_item(chat, cb)
    if cb["data"][:2] == "u:": return delete_book(chat, cb["data"][2:], "test")
    if cb["data"][:2] == "z:": return delete_book(chat, cb["data"][2:])
    if cb["data"] in ("bnext", "bfive"): return book_quiz(chat, 1 if cb["data"] == "bnext" else 5)
    if cb["data"] in ("lnext", "lfive"): return latest_quiz(chat, 1 if cb["data"] == "lnext" else 5)
    if cb["data"] in ("enext", "efive"): return exam_quiz(chat, 1 if cb["data"] == "enext" else 5)
    if cb["data"].startswith("g:"): return set_repeat(chat, "/repeat " + cb["data"][2:])
    if cb["data"].startswith("x:"): return revise_command(chat, "/revise " + cb["data"][2:])
    if cb["data"].startswith("l:"): return set_language(chat, "/lang " + cb["data"][2:])
    if cb["data"].startswith("q:"): return ask(chat, row)
    if cb["data"].startswith("f:"): return ask_five(chat, row)
    if cb["data"] == "next": return next_quiz(chat, ask)
    if cb["data"] == "five": return next_quiz(chat, ask_five)
    if cb["data"].startswith("r:"):
        days = int(cb["data"][2:])
        return send_range(chat, today() - timedelta(days=days - 1), today())
    if cb["data"].startswith("m:"):
        _, start, end, skip = cb["data"].split(":")
        return send_range(chat, date.fromisoformat(start), date.fromisoformat(end), int(skip))
    if cb["data"] == "done": return
    _, qid, choice = cb["data"].split(":")
    quiz = quizzes.pop(qid, None)
    if not quiz:
        text = "This question has expired or was already answered. Send /mcq."
    else:
        right, options, why, link, note = quiz
        picked = int(choice)
        marks = {right: " ✅"}
        if picked != right:
            marks[picked] = " ❌"
        body = cb["message"].get("text", "")
        for i, option in enumerate(options):
            line = f"{'ABCD'[i]}) {option}".strip()
            body = body.replace(line, line + marks.get(i, ""), 1)
        name = cb.get("from", {}).get("first_name", "")
        body += f"\n\n👤 {name} chose {'ABCD'[picked]}"
        buttons = [[{"text": l + marks.get(i, ""), "callback_data": "done"} for i, l in enumerate("ABCD")]]
        try:
            tg("editMessageText", chat_id=chat, message_id=cb["message"]["message_id"], text=body,
               reply_markup={"inline_keyboard": buttons})
        except Exception as e:
            print("could not mark answer:", str(e).replace(TOKEN, "***"), flush=True)
        if int(choice) == right:
            text = f"✅ <b>Correct!</b>\n{html.escape(why)}"
        else:
            text = (f"❌ <b>Wrong.</b> Answer: <b>{'ABCD'[right]}) {html.escape(options[right])}</b>\n\n"
                    f"{html.escape(why)}")
    tg("sendMessage", chat_id=chat, text=text, parse_mode="HTML",
       reply_markup={"inline_keyboard": [[{"text": "Next question ▶", "callback_data": "next"}],
                                         [{"text": "🧠 5 MCQs", "callback_data": "five"}]]})

GUJARAT_SCHEMES = ["Namo Lakshmi Yojana", "Namo Saraswati Vigyan Sadhana Yojana", "Vahli Dikri Yojana",
    "Mukhyamantri Yuva Swavalamban Yojana", "Kunwarbai Nu Mameru Yojana", "Mukhyamantri Matrushakti Yojana",
    "Ganga Swarupa Arthik Sahay Yojana", "Kisan Suryoday Yojana", "Manav Garima Yojana",
    "Vanbandhu Kalyan Yojana", "Sujalam Sufalam Jal Abhiyan", "PMJAY-MA health scheme Gujarat",
    "Mukhyamantri Kanya Kelavani Nidhi", "Sat Phera Samuh Lagna Yojana", "Palak Mata Pita Yojana",
    "Dudh Sanjivani Yojana", "Sagarkhedu Sarvangi Kalyan Yojana", "Shramik Annapurna Yojana Gujarat",
    "Mukhyamantri Kisan Sahay Yojana", "Mukhyamantri Amrutam Yojana"]
INDIA_SCHEMES = ["PM-KISAN", "Ayushman Bharat PM-JAY", "PM Awas Yojana", "Jal Jeevan Mission",
    "VB-G RAM G rural employment scheme", "PM Ujjwala Yojana", "PM Mudra Yojana", "PM Jan Dhan Yojana",
    "PM Vishwakarma", "PM Surya Ghar Muft Bijli Yojana", "Poshan Abhiyaan", "Atal Pension Yojana"]
SCHEMES = GUJARAT_SCHEMES + INDIA_SCHEMES
memory_state = {}
STYLE = (SCOPE + "You are a GPSC exam coach. Be DETAILED and complete: give every useful fact (full dates, years, places, "
         "people, amounts, limits, ministry or department, background, changes, related constitutional or legal "
         "points where relevant). Use easy words but never shorten by dropping facts. Start each entry with "
         "### emoji title, then sections with one fact per line, each line starting with a fitting emoji. "
         "Include only fields that apply; do not add empty or irrelevant fields. Put dates and numbers in "
         "`backticks`, key names in **bold**, the most asked fact in ++double plus++. Never nest marks. "
         "For comparisons (class-wise benefits, old vs new, similar schemes or concepts) add a Markdown table with at most 3 columns and short cells, a header row and no blank lines inside it. No JSON, no intro. Never guess: write 'not confirmed'. ")

def groq_search(prompt):
    last = None
    for model in ("openai/gpt-oss-120b", "openai/gpt-oss-20b"):
        r = requests.post("https://api.groq.com/openai/v1/chat/completions",
            headers={"Authorization": f"Bearer {GROQ_KEY}"},
            json={"model": model, "messages": [{"role": "user", "content": prompt}],
                  "tools": [{"type": "browser_search"}], "tool_choice": "required"}, timeout=180)
        if r.ok:
            text = r.json()["choices"][0]["message"]["content"]
            return re.sub(r"[ \t]*【[^】\n]*†[^】\n]*】", "", text).strip()
        last = f"Groq {r.status_code}: {r.text[:200]}"
        print(model, last, flush=True)
    raise RuntimeError(last)

# government sites first; these others are used when official pages are missing or unreachable
TRUSTED = ["gov.in", "nic.in", "vikaspedia.in", "newsonair.gov.in", "thehindu.com", "indianexpress.com",
           "pib.gov.in", "business-standard.com", "livemint.com", "downtoearth.org.in", "deshgujarat.com",
           "drishtiias.com", "prsindia.org"]
UNVERIFIED = "Couldn't confirm this from a trusted source right now, so I won't guess. Try again later."

def host_of(url):
    return (urlparse(url).hostname or "").lower()

def official(url):
    return host_of(url).endswith((".gov.in", ".nic.in"))

def trusted(url):
    return any(host_of(url) == d or host_of(url).endswith("." + d) for d in TRUSTED)

def grounded(prompt, queries):
    """Facts from trusted sites only. Raises if none can be found; never answers from AI memory."""
    try:
        return tavily_answer(prompt, queries)
    except Exception as e:
        why = f"Tavily: {str(e)[:200]}"
        print(why, flush=True)
    if not GROQ_KEY:
        raise RuntimeError(why + " | GROQ_API_KEY not set")
    try:
        body = groq_search(prompt + " Search the web first. Use official .gov.in pages, or if they are not "
                           "reachable only these sites: " + ", ".join(TRUSTED) + ". List the source links. "
                           "Leave out any fact you cannot find there." + lang_rule(""))
    except Exception as e:
        raise RuntimeError(f"{why} | {e}")
    if not any(trusted(u) for u in re.findall(r"https?://[^\s)\]>]+", body)):
        raise RuntimeError(why + " | Groq gave no trusted source")
    return body + "\n\n🔎 Live search by Groq"

def tavily_answer(prompt, queries):
    """Search trusted sites, then let Gemini write ONLY from what was found."""
    if not TAVILY_KEY:
        raise RuntimeError("TAVILY_API_KEY is not set")
    pages, titles = {}, {}
    for q in queries:
        for limit in ({"include_domains": TRUSTED}, {}):  # second try if the site filter finds nothing
            r = requests.post("https://api.tavily.com/search",
                headers={"Authorization": f"Bearer {TAVILY_KEY}"},
                json={"query": q, "max_results": 8, "include_raw_content": True, **limit}, timeout=60)
            r.raise_for_status()
            good = [x for x in r.json()["results"] if trusted(x["url"])]
            for x in sorted(good, key=lambda x: not official(x["url"]))[:5]:
                titles[x["url"]] = re.sub(r"[\[\]\n]", " ", x.get("title") or "Source")[:90]
                pages[x["url"]] = (x.get("raw_content") or x.get("content") or "")[:6000]
            if good:
                break
    for url, title, text in site_pages(queries[0]):
        pages[url], titles[url] = text, title
    if not pages:
        raise RuntimeError("no trusted source found")
    ordered = sorted(pages, key=lambda u: not official(u))
    sources = "\n\n".join(f"SOURCE {u}\n{pages[u]}" for u in ordered)
    body = summarize_raw(prompt + "\nUse ONLY the sources below, not your memory. When they disagree, official "
                         "(.gov.in) sources win; if there is no official one, leave that detail out.\n\n" + sources)
    return body + "\n\n🔗 Sources checked:\n" + "\n".join(f"📄 [{titles[u]}]({u})" for u in ordered[:6] if u.startswith("http")) \
        + "".join(f"\n📄 {titles[u]} (your PDF)" for u in ordered if u.startswith("file:"))

TABLE = re.compile(r"(?:^[ \t]*\|.*\|[ \t]*(?:\n|$)){2,}", re.M)

def table_rows(block):
    rows = [[c.strip() for c in line.strip().strip("|").split("|")] for line in block.strip().split("\n")]
    return [r for r in rows if not all(re.fullmatch(r":?-{2,}:?|", c) for c in r)]

def flatten(text):  # table as a plain list, for saved notes and as a fallback
    def cards(m):
        head, *rows = table_rows(m.group(0))
        return "".join("🔹 " + " | ".join(f"{h}: {c}" for h, c in zip(head, r)) + "\n" for r in rows)
    return TABLE.sub(cards, text)

def send_long(chat, text, markup=None):
    segments, last = [], 0
    for m in TABLE.finditer(text):
        segments += [(False, text[last:m.start()]), (True, m.group(0))]
        last = m.end()
    segments.append((False, text[last:]))
    segments = [(t, x) for t, x in segments if x.strip()]
    for i, (is_table, part) in enumerate(segments):
        end = markup if i == len(segments) - 1 else None
        if not is_table:
            send_text(chat, part, end)
            continue
        cells = "".join(
            "<tr>" + "".join(f"<{tag}>{rich(c)}</{tag}>" for c in row) + "</tr>"
            for n, row in enumerate(table_rows(part)) for tag in ["th" if n == 0 else "td"])
        try:
            extra = {"reply_markup": end} if end else {}
            tg("sendRichMessage", chat_id=chat,
               rich_message={"html": f"<table bordered striped>{cells}</table>"}, **extra)
            time.sleep(3)
        except Exception as e:
            print("table failed:", str(e).replace(TOKEN, "***"), flush=True)
            send_text(chat, flatten(part), end)

def send_text(chat, text, markup=None):
    text = re.sub(r"(?m)^\s*[•*-]\s+", "🔹 ", text)
    text = re.sub(r"\n\s*\n?", "\n\n", text.strip())  # one blank line between lines
    chunks, current = [], ""
    for line in text.split("\n"):
        if current and len(current) + len(line) > 3000:
            chunks.append(current)
            current = ""
        current += line[:3000] + "\n"
    chunks.append(current)
    for i, chunk in enumerate(chunks):
        extra = {"reply_markup": markup} if markup and i == len(chunks) - 1 else {}
        try:
            tg("sendMessage", chat_id=chat, text=rich(chunk.strip()), parse_mode="HTML",
               link_preview_options={"is_disabled": True}, **extra)
        except Exception as e:
            print("formatted send failed, sending plain:", str(e).replace(TOKEN, "***"), flush=True)
            tg("sendMessage", chat_id=chat, text=chunk.strip()[:4000], **extra)
        time.sleep(3)

def dates(text, back, ahead):
    parts = text.split()[1:]
    if not parts:
        return today() - timedelta(days=back), today() + timedelta(days=ahead)
    start, end = sorted(datetime.strptime(p, "%d-%m-%Y").date() for p in parts[:2]) if len(parts) > 1 \
        else [datetime.strptime(parts[0], "%d-%m-%Y").date()] * 2
    if (end - start).days > 31:
        raise ValueError("Choose 31 days or less.")
    return start, end

def days_command(chat, text):
    start, end = dates(text, 0, 6)
    tg("sendMessage", chat_id=chat, text="Finding important days…")
    prompt = (STYLE + f"List important national, international and Gujarat days from {start:%d %B %Y} "
              f"to {end:%d %B %Y} useful for GPSC. For each: date and name; first observed (year); "
              "started or declared by whom; why; theme for that year.")
    try:
        months = sorted({f"{start:%B %Y}", f"{end:%B %Y}"})
        answer_text = grounded(prompt, [q for m in months for q in (
            f"important days in {m} India international with theme",
            f"{m} national and world days theme first observed", f"Gujarat special days {m}")])
    except Exception as e:
        print("search unavailable:", e, flush=True)
        return tg("sendMessage", chat_id=chat, text=UNVERIFIED)
    send_long(chat, answer_text)

def appointments_command(chat, text):
    start, end = dates(text, 30, 0)
    tg("sendMessage", chat_id=chat, text="Finding appointments…")
    prompt = (STYLE + f"List important appointments in India and Gujarat (and major world posts) from "
              f"{start:%d %B %Y} to {end:%d %B %Y}. For each: person; post; which number holder "
              "(for example 15th); successor to whom; term or time period; appointed by whom.")
    try:
        period = f"{start:%d %B %Y} to {end:%d %B %Y}"
        answer_text = grounded(prompt, [f"new appointments in India {period}",
            f"Gujarat new appointment takes charge {period}", f"PIB appointment succeeds {end:%B %Y}"])
    except Exception as e:
        print("search unavailable:", e, flush=True)
        return tg("sendMessage", chat_id=chat, text=UNVERIFIED)
    send_long(chat, answer_text)

def scheme_index():
    if DB:
        row = db("INSERT INTO state VALUES ('scheme', 1) ON CONFLICT (name) "
                 "DO UPDATE SET value = state.value + 1 RETURNING value")
        return row[0] - 1
    memory_state["scheme"] = memory_state.get("scheme", -1) + 1
    return memory_state["scheme"]

def scheme_command(chat, text):
    wanted = text.partition(" ")[2].strip()
    name = wanted or SCHEMES[scheme_index() % len(SCHEMES)]
    tg("sendMessage", chat_id=chat, text=f"Preparing {name}…")
    prompt = (STYLE + f"Explain the government scheme '{name}' for GPSC: government and department; "
              "launch date; background and aim; eligibility; benefits; funding; how to apply; "
              "latest changes; exam facts to remember.")
    prompt += " If this is another state's scheme, reply only OUT OF SCOPE in English."
    try:
        body = grounded(prompt, [f"{name} official eligibility benefits how to apply",
                                 f"{name} latest changes {today().year}"])
    except Exception as e:
        print("search unavailable:", e, flush=True)
        return tg("sendMessage", chat_id=chat, text=UNVERIFIED)
    if body.strip().upper().startswith("OUT OF SCOPE"):
        return tg("sendMessage", chat_id=chat, text="Only Gujarat and Government of India schemes are covered.")
    warning = ""
    link = "https://www.google.com/search?q=" + requests.utils.quote(name + " official site")
    note = f"📌 <b>{html.escape(name)}</b>\n\n{html.escape(warning)}{rich(flatten(body)[:2800].rsplit(chr(10), 1)[0])}"
    save_note(link, note)
    markup = {"inline_keyboard": [
        [{"text": "📝 MCQ on this scheme", "callback_data": "q:" + key(link)},
         {"text": "🧠 5 MCQs", "callback_data": "f:" + key(link)}],
        [{"text": "🔎 Check official site", "url": link},
         {"text": "🔖 Save", "callback_data": "s:" + key(link)}]]}
    send_long(chat, f"📌 **{name}**\n\n{warning}{body}", markup)

def day_command(chat, text):
    name = text.partition(" ")[2].strip()
    if not name:
        return tg("sendMessage", chat_id=chat, text="Use: /day Indian Navy Day")
    year = today().year
    tg("sendMessage", chat_id=chat, text=f"Checking {name}…")
    prompt = (STYLE + f"Explain '{name}' for GPSC: date; theme for {year} with English meaning; first observed; "
              "started by whom; why that date. If sources give different themes, list each and say which "
              "official source, if any, supports it.")
    try:
        body = grounded(prompt, [f"{name} {year} theme", f"{name} {year} theme PIB official",
                                 f"{name} history first observed"])
    except Exception as e:
        print("search unavailable:", e, flush=True)
        return tg("sendMessage", chat_id=chat, text=UNVERIFIED)
    send_long(chat, body)

def learn_command(chat, text):
    topic = text.partition(" ")[2].strip()
    if not topic:
        return tg("sendMessage", chat_id=chat, text="Use: /learn Fundamental Rights")
    tg("sendMessage", chat_id=chat, text=f"📚 Preparing {topic}…")
    prompt = (STYLE + f"Teach the topic '{topic}' to a GPSC student from the basics: simple meaning; background "
              "and history; main features; important articles, years, numbers and persons; Gujarat link if any; "
              "recent developments; common exam traps; quick revision points. "
              "Write references as [page title](url).")
    warning = ""
    try:
        body = grounded(prompt, [f"{topic} explained India GPSC UPSC", f"{topic} official government",
                                 f"{topic} latest {today().year}", f"{topic} Gujarat"])
    except Exception as e:
        print("search unavailable:", e, flush=True)
        return tg("sendMessage", chat_id=chat, text=UNVERIFIED)
    link = "https://www.google.com/search?q=" + requests.utils.quote(topic)
    save_note(link, f"📌 <b>{html.escape(topic)}</b>\n\n{html.escape(warning)}"
                    f"{rich(flatten(body)[:2800].rsplit(chr(10), 1)[0])}")
    send_long(chat, f"📌 **{topic}**\n\n{warning}{body}", {"inline_keyboard": [
        [{"text": "📝 MCQ", "callback_data": "q:" + key(link)},
         {"text": "🧠 5 MCQs", "callback_data": "f:" + key(link)}],
        [{"text": "🔖 Save", "callback_data": "s:" + key(link)}]]})

# ---------- your own sources, syllabus and /exammcq ----------
my_items, attached, page_cache, exam_decks, exam_notes = {}, {"doc": None}, {}, {}, {}
EXAM_LIKE = "GPSC, GSSSB, UPSC or similar Indian government exams"

def items_table():
    db("CREATE TABLE IF NOT EXISTS my_items (id TEXT PRIMARY KEY, kind TEXT, name TEXT, data TEXT, "
       "active BOOLEAN DEFAULT TRUE)")

def items(kind, active_only=False):
    if DB:
        items_table()
        with psycopg.connect(DB) as c:
            rows = c.execute("SELECT id, name, data, active FROM my_items WHERE kind=%s ORDER BY name",
                             (kind,)).fetchall()
        found = [{"id": i, "name": n, "data": json.loads(d), "active": a} for i, n, d, a in rows]
    else:
        found = sorted((v for v in my_items.values() if v["kind"] == kind), key=lambda v: v["name"])
    return [x for x in found if x["active"] or not active_only]

def put_item(kind, name, data):
    ident = key(kind + name.lower())
    if DB:
        items_table()
        db("INSERT INTO my_items VALUES (%s,%s,%s,%s,TRUE) ON CONFLICT (id) DO UPDATE SET "
           "data = EXCLUDED.data, active = TRUE", (ident, kind, name, json.dumps(data, ensure_ascii=False)))
    else:
        my_items[ident] = {"id": ident, "kind": kind, "name": name, "data": data, "active": True}

def tick_buttons(kind, prefix):
    return {"inline_keyboard": [[{"text": ("✅ " if x["active"] else "⬜ ") + x["name"][:40],
                                  "callback_data": f"{prefix}:{x['id']}"}] for x in items(kind)]}

def toggle_item(chat, cb):
    prefix, ident = cb["data"].split(":")
    if DB:
        db("UPDATE my_items SET active = NOT active WHERE id=%s", (ident,))
    elif ident in my_items:
        my_items[ident]["active"] = not my_items[ident]["active"]
    tg("editMessageReplyMarkup", chat_id=chat, message_id=cb["message"]["message_id"],
       reply_markup=tick_buttons({"t": "site", "y": "syllabus", "k": "book", "j": "test"}[prefix], prefix))

def remove_item(chat, text):
    command, _, name = text.partition(" ")
    kind = "syllabus" if "syllabus" in command else "book" if "book" in command else "test" if "test" in command else "site"
    hit = [x for x in items(kind) if x["name"].lower() == name.strip().lower()]
    if not hit:
        return tg("sendMessage", chat_id=chat, text=f"Write the exact name, like: {command} My Name")
    if DB: db("DELETE FROM my_items WHERE id=%s", (hit[0]["id"],))
    else: my_items.pop(hit[0]["id"], None)
    tg("sendMessage", chat_id=chat, text=f"Removed {hit[0]['name']}.")

def parse_json(raw, open_, close):
    return json.loads(raw[raw.find(open_):raw.rfind(close) + 1])

def pdf_bytes(doc):
    if doc.get("file_size", 0) > 20 * 1024 * 1024:
        raise RuntimeError("PDF is over 20 MB. Split it and send again.")
    path = tg("getFile", file_id=doc["file_id"])["file_path"]
    r = requests.get(f"https://api.telegram.org/file/bot{TOKEN}/{path}", timeout=120)
    r.raise_for_status()
    return r.content

def pdf_ask(data, prompt):
    r = requests.post(f"https://generativelanguage.googleapis.com/v1beta/models/{MODEL}:generateContent",
        headers={"x-goog-api-key": GEMINI_KEY},
        json={"contents": [{"parts": [
            {"inline_data": {"mime_type": "application/pdf", "data": base64.b64encode(data).decode()}},
            {"text": prompt}]}], "generationConfig": {"maxOutputTokens": 32768}}, timeout=300)
    r.raise_for_status()
    return "".join(p.get("text", "") for p in r.json()["candidates"][0]["content"]["parts"]).strip()

def read_url(url):
    """Text of a web page, RSS feed or online PDF."""
    if url in page_cache and time.time() - page_cache[url][0] < 3600:
        return page_cache[url][1]
    text = ""
    try:
        r = get(url)
        if "pdf" in r.headers.get("content-type", "") or url.lower().endswith(".pdf"):
            text = pdf_ask(r.content, "Write out the facts in this PDF as plain text.")
        else:
            feed = feedparser.parse(r.content)
            if feed.entries:
                text = "\n".join(f"{e.get('title', '')}. {e.get('summary', '')}" for e in feed.entries[:40])
                text = BeautifulSoup(text, "html.parser").get_text(" ", strip=True)
            else:
                text = BeautifulSoup(r.content, "html.parser").get_text(" ", strip=True)
    except Exception as e:
        print("could not open", url, str(e)[:200], flush=True)
    if len(text) < 200 and TAVILY_KEY:  # some sites refuse the server; ask the search service
        try:
            r = requests.post("https://api.tavily.com/extract", headers={"Authorization": f"Bearer {TAVILY_KEY}"},
                              json={"urls": [url]}, timeout=60)
            r.raise_for_status()
            text = " ".join(x.get("raw_content") or "" for x in r.json()["results"]) or text
        except Exception as e:
            print("extract failed:", str(e)[:200], flush=True)
    page_cache[url] = time.time(), text[:30000]
    return text[:30000]

X_TOKEN = os.getenv("X_BEARER_TOKEN")  # paid X API key; without it X handles can't be read
social_cache, x_ids = {}, {}

def social(text):
    """('telegram' or 'x', handle) if the text is a channel link, profile link or @handle."""
    m = re.search(r"(?:https?://)?(?:www\.)?(?:t|telegram)\.me/(?:s/)?([A-Za-z]\w{3,31})\b", text)
    if m:
        return "telegram", m.group(1)
    m = re.search(r"(?:https?://)?(?:www\.)?\b(?:x|twitter)\.com/(\w{1,15})\b", text) \
        or re.search(r"(?<![\w.])@(\w{1,15})\b", text)
    return ("x", m.group(1)) if m else None

def social_address(kind, handle):
    return f"https://t.me/s/{handle}" if kind == "telegram" else f"https://x.com/{handle}"

def telegram_posts(handle):
    """Newest first, from the channel's public web preview."""
    soup = BeautifulSoup(get(social_address("telegram", handle)).text, "html.parser")
    posts = []
    for box in soup.select(".tgme_widget_message_wrap"):
        body, when = box.select_one(".tgme_widget_message_text"), box.select_one("time[datetime]")
        if body:
            posts.append(f"[{when['datetime'][:10] if when else ''}] {body.get_text(' ', strip=True)}")
    return posts[::-1]

def x_posts(handle):
    def call(path, **params):
        r = requests.get("https://api.x.com/2/" + path, params=params,
                         headers={"Authorization": f"Bearer {X_TOKEN}"}, timeout=30)
        r.raise_for_status()
        return r.json()
    if handle not in x_ids:
        x_ids[handle] = call(f"users/by/username/{handle}")["data"]["id"]
    data = call(f"users/{x_ids[handle]}/tweets", max_results=10, exclude="retweets,replies",
                **{"tweet.fields": "created_at"}).get("data", [])
    return [f"[{t.get('created_at', '')[:10]}] {t['text']}" for t in data]

def social_posts(kind, handle):
    keep = 1800 if kind == "telegram" else 6 * 3600  # X charges for every post read
    cached = social_cache.get((kind, handle))
    if cached and time.time() - cached[0] < keep:
        return cached[1]
    posts = telegram_posts(handle) if kind == "telegram" else x_posts(handle)
    text = "\n".join(posts)[:12000]
    social_cache[(kind, handle)] = time.time(), text
    return text

def latest_quiz(chat, count):
    """Questions from the newest posts of ticked Telegram and X sources."""
    feeds = [x for x in items("site", active_only=True) if x["data"].get("social")]
    if not feeds:
        return tg("sendMessage", chat_id=chat, text="Add or tick a Telegram channel first: /addsite Name t.me/channel")
    tg("sendMessage", chat_id=chat, text="📰 Reading the latest posts…")
    rows = []
    for feed in random.sample(feeds, min(3, len(feeds))):
        try:
            posts = social_posts(*feed["data"]["social"])
            body = summarize_raw(
                "From these posts keep only facts an Indian or Gujarat government exam (GPSC, GSSSB, UPSC) could "
                "ask, newest first, with dates. Use only what the posts say. Drop greetings, praise and other "
                "states' schemes. If nothing is useful, reply only NONE.\n\nPOSTS:\n" + posts[:6000]) if posts else "NONE"
            if not body.strip().upper().startswith("NONE"):
                rows.append((social_address(*feed["data"]["social"]), f"{feed['name']}\n{body[:2800]}"))
        except Exception as e:
            print("latest posts failed:", str(e).replace(TOKEN, "***")[:200], flush=True)
    questions = make_questions(chat, count, rows, scope="Ask about recent news in these notes. ") if rows else []
    if not questions:
        return tg("sendMessage", chat_id=chat, text="Nothing new and exam-useful in those posts right now.")
    send_questions(chat, [q[:5] + ("latest",) for q in questions], count > 1)

def read_command(chat, text):
    """A PDF is read only when asked: caption /read, or reply /read to it."""
    if not attached["doc"]:
        return tg("sendMessage", chat_id=chat, text="Attach a PDF with the caption /read, or reply /read to a PDF.")
    try:
        pakshik(chat, attached["doc"])
    except Exception as e:
        print("pdf failed:", str(e).replace(TOKEN, "***"), flush=True)
        tg("sendMessage", chat_id=chat, text="Couldn't process that PDF. Check the Render log.")

def latest_command(chat, text):
    value = text.partition(" ")[2].strip()
    latest_quiz(chat, min(max(int(value), 1), 5) if value.isdigit() else 1)

def web_search(query, limit=4, **extra):
    r = requests.post("https://api.tavily.com/search", headers={"Authorization": f"Bearer {TAVILY_KEY}"},
                      json={"query": query, "max_results": limit, "include_raw_content": True, **extra},
                      timeout=60)
    r.raise_for_status()
    return r.json()["results"]

def site_pages(query):
    """(address, title, text) from every ticked source that has something on this query."""
    words = {w for w in re.findall(r"\w{4,}", query.lower()) if not w.isdigit()}
    score = lambda t: sum(w in t.lower() for w in words)
    found = []
    for site in items("site", active_only=True)[:6]:
        name, data = site["name"], site["data"]
        try:
            if data.get("text"):  # an uploaded PDF
                chunks = [data["text"][i:i + 1500] for i in range(0, len(data["text"]), 1500)]
                best = [c for c in sorted(chunks, key=score, reverse=True)[:3] if score(c)]
                if best:
                    found.append(("file:" + site["id"], name, "\n".join(best)))
                continue
            if data.get("social"):
                text = social_posts(*data["social"])
                if text:
                    found.append((social_address(*data["social"]), name, text[:5000]))
                continue
            url = data["url"]
            if urlparse(url).path.strip("/"):  # a particular page or feed
                text = read_url(url)
                if score(text):
                    found.append((url, name, text[:6000]))
            if TAVILY_KEY:
                for x in web_search(query, 2, include_domains=[host_of(url).removeprefix("www.")]):
                    text = x.get("raw_content") or x.get("content") or ""
                    found.append((x["url"], name, text[:4000]))
        except Exception as e:
            print(f"source {name} failed:", str(e).replace(TOKEN, "***")[:200], flush=True)
    return found

def add_site(chat, text):
    rest = text.partition(" ")[2].strip()
    doc = attached["doc"]
    match = re.search(r"https?://\S+|\b(?:[\w-]+\.)+[a-z]{2,}(?:/\S*)?", rest, re.I)
    url = match.group(0).rstrip(".,)") if match else ""
    name = (rest.replace(match.group(0), "") if match else rest).strip(" -:|=,")
    feed = None if doc else social(rest)
    if re.search(r"(?:t|telegram)\.me/(?:\+|joinchat)", rest):
        return tg("sendMessage", chat_id=chat, text="That is a private invite link. Only public channels work.")
    if feed:
        kind, handle = feed
        if kind == "x" and not X_TOKEN:
            return tg("sendMessage", chat_id=chat, text="X needs a paid API key. Add X_BEARER_TOKEN in Render, "
                                                        "then try again. Telegram channels work without one.")
        name = re.sub(r"\S*(?:t\.me|telegram\.me|x\.com|twitter\.com)/\S+|@\w+", "", rest).strip(" -:|=,") or handle
        tg("sendMessage", chat_id=chat, text=f"Checking {name}…")
        sample = social_posts(kind, handle)
        if not sample:
            return tg("sendMessage", chat_id=chat, text="Not added: no public posts could be read.")
        verdict = parse_json(summarize_raw(
            f"Do these posts often carry facts useful for {EXAM_LIKE}, from a reasonably reliable account? "
            'Return only JSON: {"useful": true, "reason": "one short line"}\n\nPOSTS:\n' + sample[:5000]), "{", "}")
        if verdict.get("useful") is not True:
            return tg("sendMessage", chat_id=chat, text=f"Not added: {verdict.get('reason', 'not useful for exams')}")
        data = {"social": [kind, handle]}
    elif doc:
        name = name or doc.get("file_name", "PDF")[:40]
        tg("sendMessage", chat_id=chat, text=f"Reading {name}…")
        sample = pdf_ask(pdf_bytes(doc), f"Write out, as plain text, only the facts useful for {EXAM_LIKE}. "
                                         "If there are none, reply only NONE.")
        if sample.upper().startswith("NONE"):
            return tg("sendMessage", chat_id=chat, text="Not added: I found nothing useful for exams in it.")
        data = {"text": sample[:200000]}
    else:
        if not url and name and TAVILY_KEY:  # only a name was given: find the site
            results = web_search(name + " official website", 1)
            url = "https://" + host_of(results[0]["url"]) if results else ""
        if not url:
            return tg("sendMessage", chat_id=chat,
                      text="Use: /addsite Name website (or attach a PDF with the caption /addsite Name)")
        url = url if url.startswith("http") else "https://" + url
        name = name or host_of(url).removeprefix("www.")
        tg("sendMessage", chat_id=chat, text=f"Checking {name} ({url})…")
        sample = read_url(url)
        if len(sample) < 200 and TAVILY_KEY:
            sample = " ".join(x.get("content") or "" for x in
                              web_search("general knowledge", 5, include_domains=[host_of(url)]))
        if not sample:
            return tg("sendMessage", chat_id=chat, text="Not added: I couldn't read anything from it.")
        verdict = parse_json(summarize_raw(
            f"Is this website a reasonably reliable source of facts useful for {EXAM_LIKE}? Encyclopedias, "
            "government, education and serious news sites count. Shopping, entertainment, gossip, ads and "
            'spam do not. Return only JSON: {"useful": true, "reason": "one short line"}\n\n'
            f"ADDRESS: {url}\nSAMPLE TEXT:\n{sample[:5000]}"), "{", "}")
        if verdict.get("useful") is not True:
            return tg("sendMessage", chat_id=chat, text=f"Not added: {verdict.get('reason', 'not useful for exams')}")
        data = {"url": url}
    put_item("site", name[:60], data)
    tg("sendMessage", chat_id=chat, text="Added ✅ Tap a source to tick or untick it:",
       reply_markup=tick_buttons("site", "t"))

def sites_command(chat, text):
    if not items("site"):
        return tg("sendMessage", chat_id=chat, text="No sources yet. Use: /addsite Wikipedia wikipedia.org")
    tg("sendMessage", chat_id=chat, text="Ticked sources are searched too:", reply_markup=tick_buttons("site", "t"))

def syllabus_command(chat, text):
    name, doc = text.partition(" ")[2].strip(), attached["doc"]
    if not doc:
        if name or not items("syllabus"):
            return tg("sendMessage", chat_id=chat,
                      text="Attach the syllabus PDF with the caption: /syllabus Exam Name")
        return tg("sendMessage", chat_id=chat, text="Ticked syllabuses are used by /exammcq:",
                  reply_markup=tick_buttons("syllabus", "y"))
    name = (name or doc.get("file_name", "Exam").rsplit(".", 1)[0])[:60]
    tg("sendMessage", chat_id=chat, text=f"Reading the {name} syllabus…")
    topics = parse_json(pdf_ask(pdf_bytes(doc),
        "If this is an exam syllabus, list its subject topics, each specific enough to search and understandable "
        "on its own, up to 200, covering every section. Skip instructions and marking rules. Return only a JSON "
        "list of strings. If it is not a syllabus, return []."), "[", "]")
    if not topics:
        return tg("sendMessage", chat_id=chat, text="Not added: I couldn't find syllabus topics in this PDF.")
    put_item("syllabus", name, {"topics": [str(t)[:200] for t in topics][:200]})
    tg("sendMessage", chat_id=chat, text=f"Added {len(topics)} topics ✅ Then send /exammcq",
       reply_markup=tick_buttons("syllabus", "y"))

def exam_note(name, topic):
    """Current facts on one syllabus topic, plus past-question samples for style. Kept for 6 hours."""
    cached = exam_notes.get((name, topic))
    if cached and time.time() - cached[0] < 6 * 3600:
        return cached[1]
    body = grounded(
        f"Make exam notes for '{name}' on the syllabus topic '{topic}': the most asked facts, and recent "
        "developments and official government news about it. Keep only what this exam could ask; drop ads, "
        "opinion and trivia. If nothing in the sources is useful for this exam, reply only NOT USEFUL.",
        [f"{topic} {name} important facts", f"{topic} latest government news {today().year}"])
    if body.strip().upper().startswith("NOT USEFUL"):
        return None
    style = ""
    try:
        samples = web_search(f"{name} previous year questions {topic}", 3) if TAVILY_KEY else []
        style = "\n".join((x.get("raw_content") or x.get("content") or "")[:1200] for x in samples)
    except Exception as e:
        print("past questions not found:", str(e)[:200], flush=True)
    link = "https://www.google.com/search?q=" + requests.utils.quote(topic) + "&exam=1"
    result = (link, f"{topic}\n{flatten(body)[:2800]}"), style
    exam_notes[(name, topic)] = time.time(), result
    return result

def exam_quiz(chat, count, wanted=""):
    """Questions from the ticked syllabus. These notes are never mixed into /mcq."""
    chosen = items("syllabus", active_only=True)
    if not chosen:
        return tg("sendMessage", chat_id=chat, text="Add or tick a syllabus first: /syllabus")
    tg("sendMessage", chat_id=chat, text="📚 Preparing exam questions. This can take a minute…")
    syllabus = random.choice(chosen)
    name, topics = syllabus["name"], syllabus["data"]["topics"]
    if wanted:
        topics = [t for t in topics if wanted.lower() in t.lower()] or [wanted]
    deck = exam_decks.setdefault((chat, syllabus["id"], wanted.lower()), [])
    normal = exam["value"]
    exam["value"] = next((e for e in ("gsssb", "gpsc", "upsc") if e in name.lower()), normal)
    try:
        for _ in range(3):
            rows, styles, used = [], "", []
            for _ in range(min(3 if count > 1 else 1, len(topics))):
                if not deck:
                    deck.extend(random.sample(topics, len(topics)))
                topic = deck.pop()
                try:
                    result = exam_note(name, topic)
                except Exception as e:
                    print("exam note failed:", str(e).replace(TOKEN, "***")[:300], flush=True)
                    continue
                if result:
                    rows.append(result[0])
                    styles += result[1][:2000]
                    used.append(topic)
            if not rows:
                continue
            scope = f"These are for the exam '{name}'. Ask only what that exam would really ask. "
            if styles:
                scope += ("Copy only the STYLE of these past-question samples, never their facts or wording:\n"
                          f"{styles[:4000]}\nEND OF SAMPLES. ")
            questions = make_questions(chat, count, rows, scope=scope)
            if questions:
                tg("sendMessage", chat_id=chat, text=f"🎯 {name}: " + "; ".join(used))
                return send_questions(chat, [q[:5] + ("exam",) for q in questions], count > 1)
        tg("sendMessage", chat_id=chat, text="Couldn't make a reliable question right now. Try again later.")
    finally:
        exam["value"] = normal

def exam_command(chat, text):
    words = text.split()[1:]
    count = 1
    if words and words[0].isdigit():
        count = min(max(int(words.pop(0)), 1), 5)
    exam_quiz(chat, count, " ".join(words))

# ---------- books: /addbook, /books, /removebook, /bookmcq ----------
PAGES_PER_PART, BOOK_LIMIT_MB = 10, 100
book_lock = threading.Lock()  # one book is read at a time

def update_book(ident, data):
    """Save progress without changing the tick. False if the book was removed meanwhile."""
    if DB:
        with psycopg.connect(DB) as c:
            return c.execute("UPDATE my_items SET data=%s WHERE id=%s",
                             (json.dumps(data, ensure_ascii=False), ident)).rowcount > 0
    if ident not in my_items:
        return False
    my_items[ident]["data"] = data
    return True

def direct_link(url):
    m = re.search(r"drive\.google\.com/(?:file/d/|open\?id=|uc\?.*?id=)([\w-]+)", url)
    return f"https://drive.usercontent.google.com/download?id={m.group(1)}&export=download&confirm=t" if m else url

def download_book(url, path):
    with requests.get(direct_link(url), headers=UA, stream=True, timeout=120) as r:
        r.raise_for_status()
        size = 0
        with open(path, "wb") as f:
            for piece in r.iter_content(1 << 20):
                size += len(piece)
                if size > BOOK_LIMIT_MB << 20:
                    raise RuntimeError(f"Book is over {BOOK_LIMIT_MB} MB. Split it into parts.")
                f.write(piece)
    with open(path, "rb") as f:
        if not f.read(1024).lstrip().startswith(b"%PDF"):
            raise RuntimeError("That link does not give a PDF. For Drive, share it as 'Anyone with the link'.")

def page_part(reader, start, end):
    writer = PdfWriter()
    for n in range(start, end):
        writer.add_page(reader.pages[n])
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()

def objects(raw):
    """Every complete JSON object in the reply, even if the list was cut off."""
    found, pos, dec = [], 0, json.JSONDecoder()
    while (pos := raw.find("{", pos)) != -1:
        try:
            obj, pos = dec.raw_decode(raw, pos)
            found.append(obj)
        except json.JSONDecodeError:
            pos += 1
    return found

BOOK_PROMPT = (
    "These are pages of an exam book; read scanned pages too. Return only a JSON list.\n"
    "1) If the pages contain MCQs, copy every one exactly as printed, in its own language: "
    '{"no": "12", "question": "...", "options": ["4 strings, without A/B/C/D labels"], "answer": 0, '
    '"from_key": true, "explanation": "..."}. Leave out a "Not attempted" option. from_key is true only if '
    "the book itself prints the answer; otherwise solve it and set false.\n"
    "2) If there are no MCQs but there is study text, write up to 10 exam MCQs using only that text, "
    'with "no": "", "from_key": false, "made": true.\n'
    '3) If the pages have an answer key for MCQs, add one object per entry: {"key_no": "12", "key": 0}.\n'
    "Options are counted from 0. Return [] for covers, contents and blank pages.")

def read_part(data, prompt):
    for attempt in range(4):
        try:
            return objects(pdf_ask(data, prompt))
        except Exception as e:
            print(f"book part attempt {attempt + 1}:", str(e)[:200], flush=True)
            if attempt == 3:
                raise
            time.sleep(30 * (attempt + 1))  # the free AI plan limits requests per minute

def add_found(mcqs, found):
    """Add the new MCQs, then fill in answers from any answer-key pages."""
    have = {(m["q"], tuple(m["options"])) for m in mcqs}
    for d in found:
        try:
            options = [str(o) for o in d["options"]]
            question, answer = str(d["question"]).strip(), int(d["answer"])
        except (KeyError, TypeError, ValueError):
            continue
        if len(options) == 4 and 0 <= answer < 4 and question and (question, tuple(options)) not in have:
            have.add((question, tuple(options)))
            source = "made" if d.get("made") else "key" if d.get("from_key") is True else "ai"
            mcqs.append({"no": str(d.get("no", "")), "q": question, "options": options, "answer": answer,
                         "why": str(d.get("explanation", ""))[:600], "source": source})
    for d in found:
        if "key_no" in d and str(d.get("key")) in ("0", "1", "2", "3"):
            for m in mcqs:  # the earliest unkeyed question with this number (numbers restart by chapter)
                if m["no"] == str(d["key_no"]) and m["source"] == "ai":
                    m.update(answer=int(d["key"]), source="key", why="")
                    break

def process_book(chat, name, uid, fetch, kind):
    path = None
    try:
        ident = key(kind + name.lower())
        old = next((b for b in items(kind) if b["id"] == ident), None)
        data = old["data"] if old else {"mcqs": [], "uid": uid, "done": 0, "pages": 0}
        if old and data["uid"] == uid and data["pages"] and data["done"] >= data["pages"]:
            return tg("sendMessage", chat_id=chat, text=f"{name} is already added. See /{kind}s")
        if data["uid"] != uid:  # another part of the same book
            data.update(uid=uid, done=0)
        handle, path = tempfile.mkstemp(suffix=".pdf")
        os.close(handle)
        fetch(path)
        reader = PdfReader(path)
        data["pages"] = len(reader.pages)
        if not old:
            put_item(kind, name, data)
        tg("sendMessage", chat_id=chat, text=f"📚 Reading {name}: {data['pages']} pages, "
           f"{PAGES_PER_PART} at a time, from page {data['done'] + 1}. You can keep using the bot.")
        size = PAGES_PER_PART
        while data["done"] < data["pages"]:
            start = data["done"]
            end = min(start + size, data["pages"])
            part = page_part(reader, start, end)
            if len(part) > 14 << 20:  # too big for one AI request
                if end - start == 1:
                    print(f"page {start + 1} too big, skipped", flush=True)
                    data["done"] = end
                size = max(1, (end - start) // 2)
                continue
            add_found(data["mcqs"], read_part(part, BOOK_PROMPT if kind == "book" else TEST_PROMPT))
            data["done"], size = end, PAGES_PER_PART
            if not update_book(ident, data):
                return  # removed by the user
            if end % 50 == 0 and end < data["pages"]:
                tg("sendMessage", chat_id=chat, text=f"{name}: {end}/{data['pages']} pages, {len(data['mcqs'])} MCQs")
            time.sleep(5)
        count = Counter(m["source"] for m in data["mcqs"])
        tg("sendMessage", chat_id=chat, text=f"✅ {name}: {len(data['mcqs'])} MCQs\n"
           f"{count['key']} with the book's answer key\n{count['ai']} solved by AI (verify)\n"
           f"{count['made']} " + ("made from the book's text\n\nSend /bookmcq" if kind == "book"
                                  else "had options added by AI\n\nSend /tests, then /starttest"))
    except Exception as e:
        print("book failed:", str(e).replace(TOKEN, "***"), flush=True)
        tg("sendMessage", chat_id=chat, text=f"Stopped reading {name}: {str(e).replace(TOKEN, '***')[:300]}\n"
           "Pages already read are saved. Send the same /add{kind} again to continue.")
    finally:
        if path:
            os.remove(path)
        book_lock.release()

def add_book(chat, text):
    command, _, rest = text.partition(" ")
    kind = "test" if command.startswith("/addtest") else "book"
    rest, doc = rest.strip(), attached["doc"]
    link = re.search(r"https?://\S+", rest)
    name = (rest.replace(link.group(0), "") if link else rest).strip(" -:|")
    if not (doc or link):
        return tg("sendMessage", chat_id=chat, text=f"Attach the PDF with the caption /add{kind} Name\n"
                  f"Over 20 MB: /add{kind} Name link (Google Drive link shared with anyone)")
    name = (name or (doc or {}).get("file_name", "Book").rsplit(".", 1)[0])[:40]
    if doc and not link and doc.get("file_size", 0) > 20 << 20:
        return tg("sendMessage", chat_id=chat, text="Telegram lets a bot download only 20 MB. Put the PDF on "
                  f"Google Drive and send /add{kind} {name} link, or send it in parts with the same name.")

    def fetch(path):
        if link:
            return download_book(link.group(0), path)
        with open(path, "wb") as f:
            f.write(pdf_bytes(doc))

    if not book_lock.acquire(blocking=False):
        return tg("sendMessage", chat_id=chat, text="Another book is being read. Send this one after it finishes.")
    uid = link.group(0) if link else doc["file_unique_id"]
    threading.Thread(target=process_book, args=(chat, name, uid, fetch, kind), daemon=True).start()

def books_command(chat, text):
    kind = "test" if text.startswith("/test") else "book"
    found = items(kind)
    if not found:
        return tg("sendMessage", chat_id=chat, text=f"None yet. Attach a PDF with the caption /add{kind} Name")
    tg("sendMessage", chat_id=chat, reply_markup=tick_buttons(kind, "j" if kind == "test" else "k"),
       text=("Tick the tests to take, then /starttest:" if kind == "test" else "Tick the books to ask from:")
       + "\n\n" + "\n".join(f"{b['name']}: {len(b['data']['mcqs'])} questions, "
                             f"{b['data']['done']}/{b['data']['pages']} pages" for b in found))

def remove_book(chat, text):
    if text.partition(" ")[2].strip():
        return remove_item(chat, text)
    kind = "test" if text.startswith("/removetest") else "book"
    prefix = "u" if kind == "test" else "z"
    buttons = [[{"text": "🗑 " + b["name"], "callback_data": f"{prefix}:{b['id']}"}] for b in items(kind)]
    tg("sendMessage", chat_id=chat, text="Tap one to delete it:" if buttons else "Nothing to remove.",
       reply_markup={"inline_keyboard": buttons})

def delete_book(chat, ident, kind="book"):
    hit = [b for b in items(kind) if b["id"] == ident]
    if hit:
        remove_item(chat, f"/remove{kind} " + hit[0]["name"])

def book_quiz(chat, count):
    books = items("book", active_only=True)
    if not books:
        return tg("sendMessage", chat_id=chat, text="Tick a book first: /books")
    recent = {q for q, _ in recent_questions(chat)}
    pool = {m["q"]: (b["name"], m) for b in books for m in b["data"]["mcqs"] if m["q"] not in recent}
    if not pool:
        return tg("sendMessage", chat_id=chat, text="No unasked questions in the ticked books. "
                                                    "Tick another, or use /revise or /repeat.")
    notes = {"key": "Answer from the book's key.", "ai": "⚠️ No answer key found: AI's answer, please verify.",
             "made": "⚠️ AI made this question from the book's text."}
    questions = []
    for name, m in random.sample(list(pool.values()), min(count, len(pool))):
        why = f"{m['why']}\n📖 {name}. {notes[m['source']]}".strip()
        questions.append((m["q"], list(m["options"]), m["options"][m["answer"]], why, "", "book"))
    send_questions(chat, questions, count > 1)

def bookmcq_command(chat, text):
    value = text.partition(" ")[2].strip()
    book_quiz(chat, min(max(int(value), 1), 10) if value.isdigit() else 1)

# ---------- test series: /addtest, /tests, /removetest, /starttest, /resumetest ----------
TEST_PROMPT = (
    "These are pages of an exam test paper; read scanned pages too. Return only a JSON list.\n"
    "Copy every question in order, exactly as printed, in its own language: "
    '{"no": "12", "question": "...", "options": ["4 strings, without A/B/C/D labels"], "answer": 0, '
    '"from_key": true, "explanation": "..."}. Leave out a "Not attempted" option. from_key is true only if '
    "the paper itself prints the answer; otherwise solve it and set false. If a question has no options, keep "
    'its wording, add 4 options with one correct, and add "made": true. Do not invent new questions.\n'
    'If the pages have an answer key, add one object per entry: {"key_no": "12", "key": 0}.\n'
    "Options are counted from 0. Return [] for covers and blank pages.")

def save_session(chat, state):
    put_item("session", chat, state)

def load_session(chat):
    return next((x["data"] for x in items("session") if x["name"] == chat), None)

def current_question(state):
    """(test id, test data, question) at the current position; None if that test was removed."""
    test_id, index = state["queue"][state["pos"]]
    test = next((t for t in items("test") if t["id"] == test_id), None)
    if not test or index >= len(test["data"]["mcqs"]):
        return None
    return test, test["data"]["mcqs"][index]

def solve(m):
    """Explain the answer. Without a printed key, solve it again and search if the two answers differ."""
    ask_text = (
        "Answer this exam MCQ carefully. Return only JSON: {\"answer\": 0, \"why\": \"2 to 4 short sentences\"}. "
        "answer is the option number counted from 0.\n" + json.dumps(
            {"question": m["q"], "options": m["options"]}, ensure_ascii=False))
    try:
        got = parse_json(summarize_raw(ask_text), "{", "}")
        second = int(got["answer"])
        if m["source"] == "key":
            note = "✅ From the paper's answer key." if second == m["answer"] else \
                f"⚠️ Paper's key used, but AI thinks it is {'ABCD'[second]}. Please check."
        elif second == m["answer"]:
            note = "🤖 AI answer, same result twice. No answer key in the paper."
        else:
            try:
                found = parse_json(grounded(ask_text, [m["q"][:300]]), "{", "}")
                m["answer"], got = int(found["answer"]), found
                note = "🔎 AI answer, checked on trusted sites."
            except Exception as e:
                print("could not confirm answer:", str(e)[:200], flush=True)
                note = f"⚠️ AI is unsure ({'ABCD'[m['answer']]} or {'ABCD'[second]}). Please verify."
                got = {"why": ""}
        if m["source"] == "made":
            note += " AI added the options."
        m["solved"] = f"{str(got.get('why', ''))[:600]}\n{note}".strip()
    except Exception as e:
        print("solve failed:", str(e).replace(TOKEN, "***")[:200], flush=True)
        return (m["why"] + "\n⚠️ Answer not double-checked.").strip()  # tried again next time
    return m["solved"]

def test_buttons(token):
    return {"inline_keyboard": [
        [{"text": l, "callback_data": f"T:{token}:{i}"} for i, l in enumerate("ABCD")],
        [{"text": "🤷 Show answer", "callback_data": f"T:{token}:9"}],
        [{"text": "Next ▶", "callback_data": f"N:{token}"}, {"text": "⏹ End test", "callback_data": f"E:{token}"}]]}

def show_question(chat, state):
    while state["pos"] < len(state["queue"]) and not current_question(state):
        state["pos"] += 1
    if state["pos"] >= len(state["queue"]):
        return finish_test(chat, state)
    test, m = current_question(state)
    if "solved" not in m:
        solve(m)
        update_book(test["id"], test["data"])
    state.update(answers={}, revealed=False, token=f"{state['run']}-{state['pos']}")
    save_session(chat, state)
    body = (f"📝 {test['name']}  •  Q{state['pos'] + 1}/{len(state['queue'])}\n\n{m['q']}\n\n"
            + "\n\n".join(f"{l}) {o}" for l, o in zip("ABCD", m["options"])))
    tg("sendMessage", chat_id=chat, text=body[:4096], reply_markup=test_buttons(state["token"]))
    log_question(chat, m["q"], m["options"][m["answer"]], m["options"], m.get("solved", m["why"]))

def finish_test(chat, state):
    total = state["pos"] + bool(state.get("answers"))
    total = min(total, len(state["queue"]))
    lines = [f"{name}: ✅ {right}  ❌ {wrong}  ⬜ {max(total - right - wrong, 0)}"
             for name, right, wrong in state["scores"].values()]
    state.update(pos=len(state["queue"]), token="")
    save_session(chat, state)
    tg("sendMessage", chat_id=chat, text=f"🏁 Test over. Questions asked: {total}\n\n"
       + ("\n".join(lines) or "No answers given."))

def test_tap(cb, chat):
    def toast(text="", alert=False):
        tg("answerCallbackQuery", callback_query_id=cb["id"], text=text[:200], show_alert=alert)
    kind, token, *rest = cb["data"].split(":")
    state = load_session(chat)
    if not state or state.get("token") != token:
        return toast("That question is closed. /resumetest shows the current one.")
    found = current_question(state)
    if kind == "E":
        toast()
        return finish_test(chat, state)
    if kind == "N" or not found:
        toast()
        state["pos"] += 1
        return show_question(chat, state)
    test, m = found
    user, choice = str(cb["from"]["id"]), int(rest[0])
    if user in state["answers"]:
        return toast("You already answered this one.")
    state["answers"][user] = choice
    score = state["scores"].setdefault(user, [cb["from"].get("first_name", "")[:15], 0, 0])
    right = choice == m["answer"]
    if choice != 9:  # 9 = show answer, counted as not attempted
        score[1 if right else 2] += 1
    toast("✅ Correct!" if right else "Answer is below." if choice == 9 else "❌ Wrong. Answer is below.")
    if not right and not state["revealed"]:
        state["revealed"] = True
        tg("sendMessage", chat_id=chat, parse_mode="HTML",
           reply_parameters={"message_id": cb["message"]["message_id"]},
           text=f"<b>Correct answer: {'ABCD'[m['answer']]}) {html.escape(m['options'][m['answer']])}</b>\n\n"
                f"{html.escape(m.get('solved', m['why']))}")
    save_session(chat, state)

def start_test(chat, text):
    chosen = items("test", active_only=True)
    queue = [[t["id"], i] for t in chosen for i in range(len(t["data"]["mcqs"]))]
    if not queue:
        return tg("sendMessage", chat_id=chat, text="Tick a test first: /tests")
    tg("sendMessage", chat_id=chat, text="Starting: " + ", ".join(t["name"] for t in chosen)
       + f"\n{len(queue)} questions. Stop any time and continue with /resumetest.")
    show_question(chat, {"queue": queue, "pos": 0, "scores": {}, "run": str(int(time.time()))})

def resume_test(chat, text):
    state = load_session(chat)
    if not state or state["pos"] >= len(state["queue"]):
        return tg("sendMessage", chat_id=chat, text="No unfinished test. Send /starttest")
    show_question(chat, state)

COMMANDS = {"/addsite": add_site, "/sites": sites_command, "/removesite": remove_item, "/syllabus": syllabus_command, "/removesyllabus": remove_item, "/exammcq": exam_command, "/latest": latest_command, "/addbook": add_book, "/books": books_command, "/removebook": remove_book, "/bookmcq": bookmcq_command, "/addtest": add_book, "/tests": books_command, "/removetest": remove_book, "/starttest": start_test, "/resumetest": resume_test, "/read": read_command, "/repeat": set_repeat, "/revise": revise_command, "/exam": set_exam, "/schemes": schemes_command, "/refresh": schemes_command, "/learn": learn_command, "/lang": set_language, "/level": set_level, "/day": day_command, "/days": days_command, "/appointments": appointments_command, "/scheme": scheme_command}

PDF_SCHEMA = {"type": "ARRAY", "items": {"type": "OBJECT",
    "properties": {"title": {"type": "STRING"}, "page": {"type": "INTEGER"},
                   "points": {"type": "ARRAY", "items": {"type": "STRING"}}, "why": {"type": "STRING"}},
    "required": ["title", "page", "points", "why"]}}

def salvage(raw):
    """Keep every complete item even if the JSON list is broken or cut off."""
    items, pos, dec = [], 0, json.JSONDecoder()
    while (pos := raw.find("{", pos)) != -1:
        try:
            obj, pos = dec.raw_decode(raw, pos)
        except json.JSONDecodeError:
            pos += 1
            continue
        if isinstance(obj, dict) and obj.get("title") and obj.get("points"):
            items.append(obj)
    return items

def pdf_items(body):
    best, last = [], "no reply"
    for attempt in range(3):
        try:
            r = requests.post(f"https://generativelanguage.googleapis.com/v1beta/models/{MODEL}:generateContent",
                              headers={"x-goog-api-key": GEMINI_KEY}, json=body, timeout=300)
            r.raise_for_status()
            c = r.json()["candidates"][0]
            raw = "".join(p.get("text", "") for p in c["content"]["parts"])
            found = salvage(raw)
            if len(found) > len(best):
                best = found
            json.loads(raw)
            if found:
                return found
            last = "empty list"
        except Exception as e:
            last = str(e)[:300]
        print(f"pdf attempt {attempt + 1} failed: {last}", flush=True)
        time.sleep(20)
    if best:
        return best
    raise RuntimeError(last)

def pakshik(chat, doc):
    if doc.get("file_size", 0) > 20 * 1024 * 1024:
        return tg("sendMessage", chat_id=chat, text="PDF is over 20 MB. Compress or split it and send again.")
    tg("sendMessage", chat_id=chat, text="📖 PDF વાંચી રહ્યો છું… થોડી મિનિટ લાગી શકે.")
    path = tg("getFile", file_id=doc["file_id"])["file_path"]
    pdf = requests.get(f"https://api.telegram.org/file/bot{TOKEN}/{path}", timeout=120)
    pdf.raise_for_status()
    prompt = (SCOPE + "This is an issue of Gujarat Pakshik magazine. Pick up to 15 items most useful for GPSC "
              "(schemes, policies, projects, awards, numbers, places, culture). Skip greetings and political "
              "praise. Use only facts printed in the PDF. Return only a JSON list: "
              '[{"title": "...", "page": 1, "points": ["3 to 5 facts"], "why": "exam relevance"}]')
    body = {"contents": [{"parts": [
                {"inline_data": {"mime_type": "application/pdf", "data": base64.b64encode(pdf.content).decode()}},
                {"text": prompt + "\nWrite the text in " + LANGS[language['code'] if language['chosen'] else 'gu']}]}],
            "generationConfig": {"responseMimeType": "application/json", "responseSchema": PDF_SCHEMA,
                                 "maxOutputTokens": 32768}}
    items = pdf_items(body)
    for i, d in enumerate(items[:15]):
        points = "\n\n".join("🔹 " + html.escape(str(p)[:350]) for p in d["points"][:5])
        note = (f"📌 <b>{html.escape(d['title'][:200])}</b>\n📖 ગુજરાત પાક્ષિક, PDF page {int(d.get('page', 0))}"
                f"\n\n{points}\n\n🎯 {html.escape(d.get('why', '')[:300])}")
        link = f"https://gujaratinformation.gujarat.gov.in/#{doc['file_unique_id']}-{i}"
        save_note(link, note)
        tg("sendMessage", chat_id=chat, text=note, parse_mode="HTML", reply_markup={"inline_keyboard": [[
            {"text": "📝 MCQ", "callback_data": "q:" + key(link)},
            {"text": "🔖 Save", "callback_data": "s:" + key(link)}]]})
        time.sleep(3)
    tg("sendMessage", chat_id=chat, text=f"✅ {len(items[:15])} notes saved.")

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
                if re.search(r"photo gallery|pakshik|visit detail|edition", title, re.I):
                    mark(link)
                    continue
                if "headline" in label:
                    text = full_article(link)
                    label = label.replace(" (headline only)", "")
                    if len(text) <= 300:
                        empty += 1  # not marked, so it is retried next run
                        continue
                else:
                    text = article(link)
                if len(text) < 30:
                    empty += 1
                    continue
                note = summarize(text)
                if note.upper() != "SKIP":
                    save_note(link, note)
                    flag = "🇮🇳" if "India" in label else "🌍" if "World" in label else "🦁"
                    send_image(CHAT_ID, link)
                    tg("sendMessage", chat_id=CHAT_ID,
                       text=f"{flag} <b>{html.escape(label.upper())}</b>\n━━━━━━━━━━━━\n{note}",
                       parse_mode="HTML", link_preview_options={"is_disabled": True},
                       reply_markup=keyboard(link))
                    sent += 1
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
                doc = m.get("document") or {}
                caption = m.get("caption", "")
                is_command = caption.startswith(("/read", "/syllabus", "/addsite", "/addbook", "/addtest"))  # other PDFs are ignored
                source = doc or (m.get("reply_to_message") or {}).get("document") or {}
                attached["doc"] = source if source.get("mime_type") == "application/pdf" else None
                if is_command:
                    text = caption
                if text.startswith("/id"):
                    tg("sendMessage", chat_id=chat, text=chat)
                elif text.startswith(("/quiz5", "/mcq")) and chat in CHATS:
                    quiz_command(chat, text)
                elif text.startswith("/range") and chat in CHATS:
                    range_command(chat, text)
                elif text.startswith("/saved") and chat in CHATS:
                    show_saved(chat)
                elif text.startswith(("/help", "/start")):
                    tg("sendMessage", chat_id=chat, text="/now - fetch updates\n/mcq [topic] - practice\n/quiz5 [topic] - 5 MCQs\n/learn - teach a topic\n"
                       "/range - notes by date\n/days - important days\n/day - one day with theme\n/lang - language\n/level - MCQ difficulty 1-7\n/exam - gpsc, gsssb, upsc or mixed style\n/schemes - scheme database\n/refresh - reload schemes\n/repeat - hours before a repeat\n/revise - redo past MCQs\n/addsite - add your source\n/sites - tick sources\n/removesite - delete a source\n/syllabus - add or tick syllabus\n/removesyllabus - delete syllabus\n/exammcq - MCQ from syllabus\n/latest - MCQ from channel posts\n/read - notes from a PDF\n/addbook - add a book\n/books - tick books\n/removebook - delete a book\n/bookmcq - MCQ from ticked books\n/addtest - add a test paper\n/tests - tick tests\n/removetest - delete a test\n/starttest - take ticked tests\n/resumetest - continue test\n/appointments - appointments\n/scheme - next scheme\n/saved - bookmarks\n/id - chat ID")
                elif text.startswith("/redo") and chat in CHATS:
                    if DB: db("DELETE FROM seen WHERE link NOT IN (SELECT link FROM notes)")
                    else: memory_seen.intersection_update(memory_notes)
                    tg("sendMessage", chat_id=chat, text="Retrying items without notes…")
                    tg("sendMessage", chat_id=chat, text=run())
                elif chat in CHATS and text.split(" ")[0].split("@")[0] in COMMANDS:
                    try:
                        COMMANDS[text.split(" ")[0].split("@")[0]](chat, text)
                    except ValueError as e:
                        tg("sendMessage", chat_id=chat,
                           text=f"Use DD-MM-YYYY DD-MM-YYYY, up to 31 days. ({e})")
                    except Exception as e:
                        print("command failed:", str(e).replace(TOKEN, "***"), flush=True)
                        tg("sendMessage", chat_id=chat, text="That failed: " + str(e).replace(TOKEN, "***")[:600])
                elif text.startswith("/now") and chat in CHATS:
                    tg("sendMessage", chat_id=chat, text="Fetching…")
                    tg("sendMessage", chat_id=chat, text=run())
        except Exception as e:
            print("poll error:", str(e).replace(TOKEN, "***"), flush=True)
            time.sleep(5)

if __name__ == "__main__":
    if DB: db("CREATE TABLE IF NOT EXISTS seen (link TEXT PRIMARY KEY)")
    if DB: db("CREATE TABLE IF NOT EXISTS notes (link TEXT PRIMARY KEY, note TEXT, added TIMESTAMPTZ DEFAULT now())")
    if DB: db("CREATE TABLE IF NOT EXISTS saved (link TEXT PRIMARY KEY)")
    if DB: db("CREATE TABLE IF NOT EXISTS state (name TEXT PRIMARY KEY, value INT)")
    if DB:
        row = db("SELECT value FROM state WHERE name='lang'")
        if row: language.update(code=list(LANGS)[row[0]], chosen=True)
        row = db("SELECT value FROM state WHERE name='level'")
        if row: level["value"] = row[0]
        row = db("SELECT value FROM state WHERE name='exam'")
        if row: exam["value"] = list(EXAMS)[row[0]]
        row = db("SELECT value FROM state WHERE name='gap'")
        if row: gap["value"] = row[0]
    threading.Thread(target=load_schemes, daemon=True).start()
    server = HTTPServer(("0.0.0.0", int(os.getenv("PORT", "10000"))), Health)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    threading.Thread(target=scheduler, daemon=True).start()
    commands()
