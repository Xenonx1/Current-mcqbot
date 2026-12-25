import os, re, time, html, json, random, threading, io
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import urljoin
from datetime import date, datetime, timedelta, timezone
import hashlib, calendar, base64
from difflib import SequenceMatcher
import requests, feedparser, psycopg
from bs4 import BeautifulSoup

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

SCOPE = ("Any study subject or topic is allowed. Only where government schemes are involved, use schemes "
         "of the Government of India or of Gujarat, never those of another state or union territory. ")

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
topic_uses, upsc = {}, {"on": False}
ASPECTS = ["basics and definitions", "history and timeline", "constitutional and legal points",
           "key people, bodies and reports", "recent changes", "examples and comparisons"]
NO_REPEAT = 12 * 3600

def log_table():
    db("CREATE TABLE IF NOT EXISTS mcq_log (chat TEXT, question TEXT, answer TEXT, at TIMESTAMPTZ DEFAULT now())")
    db("ALTER TABLE mcq_log ADD COLUMN IF NOT EXISTS data TEXT")

def recent_questions(chat):
    """The last 500 (question, answer) pairs, so new MCQs do not overlap with them."""
    if DB:
        log_table()
        with psycopg.connect(DB) as c:
            return c.execute("SELECT question, answer FROM mcq_log WHERE chat=%s "
                             "ORDER BY at DESC LIMIT 500", (chat,)).fetchall()
    return [(q, a) for c, q, a, _ in memory_log if c == chat][-500:]

def log_question(chat, question, correct, options, why, link):
    data = json.dumps([options, why, link], ensure_ascii=False)
    if DB:
        log_table()
        db("INSERT INTO mcq_log (chat, question, answer, data) VALUES (%s,%s,%s,%s)", (chat, question, correct, data))
    else:
        memory_log.append((chat, question, correct, data))

revising, revised = set(), {}

def repeat_question(chat, text=""):
    """Ask one old MCQ at random; every one comes up once before any comes again."""
    if DB:
        log_table()
        with psycopg.connect(DB) as c:
            rows = c.execute("SELECT question, answer, data FROM mcq_log WHERE chat=%s AND data IS NOT NULL",
                             (chat,)).fetchall()
    else:
        rows = [(q, a, d) for c, q, a, d in memory_log if c == chat]
    if not rows:
        return tg("sendMessage", chat_id=chat, text="No logged MCQs yet. Practise with /mcq first.")
    done = revised.setdefault(chat, set())
    left = [r for r in rows if r[0] not in done]
    if not left:
        done.clear()
        left = rows
        tg("sendMessage", chat_id=chat, text="🔁 All revised. Starting a new round.")
    question, correct, data = random.choice(left)
    done.add(question)
    revising.add(chat)
    options, why, link = json.loads(data)
    send_questions(chat, [(question, options, correct, why, link, "")], False, log=False)

def is_repeat(question, correct, old):
    """Same wording, or the same answer to a similar question."""
    ratio = lambda a, b: SequenceMatcher(None, a.lower(), b.lower(), autojunk=False).ratio()
    for q, a in old:
        score = ratio(question, q)
        if "\n" in question:  # statement answers repeat naturally, so compare the statements only
            if score > 0.8:
                return True
        elif score > 0.7 or (score > 0.4 and ratio(correct, a) > 0.85):
            return True
    return False

def statement_rule(total):
    """The code, not the AI, picks which statements are true, so 'both' is not always right."""
    names = ["only statement 1", "only statement 2", "both statements", "neither statement"]
    wanted = ", ".join(f"question {i + 1}: {random.choice(names)}" for i in range(total))
    return ("For any question with two factual statements: put each statement on its own new line, "
            "ask which are correct, set \"statements\": true, and give exactly these options in this order: "
            "only 1, only 2, both 1 and 2, neither 1 nor 2. If question number N is of this type, make its "
            f"correct answer the one listed here ({wanted}). Make a statement false by changing one real "
            "detail so that it looks believable, and give the true fact in the explanation. "
            "Questions of other types have no new lines. ")

def upsc_rule(total):
    kinds = ["three statements, correct answer: only one", "three statements, correct answer: only two",
             "three statements, correct answer: all three", "three statements, correct answer: none",
             "assertion and reason"]
    plan = "; ".join(f"question {i + 1}: {random.choice(kinds)}" for i in range(total))
    return ("Use UPSC Civil Services Prelims style: test concepts and links between them, not trivia. "
            f"Follow this plan: {plan}. Put each statement, assertion and reason on its own new line. "
            "Statement questions ask how many are correct, with options in this order: only one, only two, "
            "all three, none. Assertion-reason questions use the four standard UPSC options. Make false "
            "statements by changing one believable detail, and give the true fact in the explanation. "
            'Set "statements": true. ')

def toggle_upsc(chat, text):
    value = text.partition(" ")[2].strip().lower()
    upsc["on"] = value == "on" if value in ("on", "off") else not upsc["on"]
    if DB:
        db("INSERT INTO state VALUES ('upsc', %s) ON CONFLICT (name) DO UPDATE SET value = EXCLUDED.value",
           (int(upsc["on"]),))
    tg("sendMessage", chat_id=chat, text=f"UPSC mode is {'ON' if upsc['on'] else 'OFF'}.")

def reset_command(chat, text):
    if chat != CHAT_ID:
        return tg("sendMessage", chat_id=chat, text="Use /reset in the main chat only.")
    tg("sendMessage", chat_id=chat, text="Delete all learnt notes? Bookmarks and settings stay.",
       reply_markup={"inline_keyboard": [[{"text": "🗑 Yes, start fresh", "callback_data": "z:yes"}]]})

def fresh_start(chat):
    if DB:
        db("DELETE FROM notes WHERE link NOT IN (SELECT link FROM saved)")
    for link in [l for l in memory_notes if l not in memory_saved]:
        memory_notes.pop(link)
    for store in (topics, topic_cache, topic_uses, quizzes, votes, asked):
        store.clear()
    tg("sendMessage", chat_id=chat, text="Fresh start done. Send /now or /mcq topic to begin.")

def make_questions(chat, count, row=None):
    """Return up to count new questions as (question, options, correct, why, link, note)."""
    old, found, used = list(recent_questions(chat)), [], []
    for _ in range(3):
        rows = [row] if row else []
        while not row and len(rows) < count:
            r = pick_note()
            if not r or r in rows:
                break
            rows.append(r)
            asked.add(r[0])
        if not rows:
            break
        notes = "\n\n".join(f"NOTE {i}:\n{n[:2800]}" for i, (_, n) in enumerate(rows))
        avoid = "\n".join(f"- {q[:150]} (answer: {a[:40]})" for q, a in (old + used)[-40:])
        raw = summarize_raw(
            SCOPE + f"Write exactly {count + 2} different {'UPSC' if upsc['on'] else 'GPSC'}-style MCQs using only facts in these notes. "
            f"Difficulty level {level['value']} of 7, {LEVELS[level['value']]}. "
            + (upsc_rule if upsc["on"] else statement_rule)(count + 2) +
            "Return only a JSON list: "
            '[{"note": 0, "question": "...", "options": ["4 strings"], "answer": 0, '
            '"explanation": "...", "statements": false}]'
            "\nEach explanation is one string of 4 to 7 short lines: why the answer is correct; why each other "
            "option or statement is wrong, with the true fact; then 2 related facts worth remembering for the exam "
            "(year, ministry, amount, eligibility). Never call options by letter or position, name their text. "
            "Extra facts may go beyond the notes only if you are certain of them. Keep it under 900 characters. "
            + (f"\n\nDo not repeat or reword these; test different facts:\n{avoid}" if avoid else "")
            + "\n\nNOTES:\n" + notes)
        for q in json.loads(raw[raw.find("["):raw.rfind("]") + 1]):
            options = q["options"]
            correct = options[int(q["answer"])]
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
        if not question.count("\n"):  # statement questions keep the usual choice order
            random.shuffle(options)
        qid = str(time.time_ns())
        quizzes[qid] = (options.index(correct), options, why, link, note)
        head = f"Q{n}. " if numbered else ""
        body = head + question + "\n\n" + "\n\n".join(f"{l}) {o}" for l, o in zip("ABCD", options))
        tg("sendMessage", chat_id=chat, text=body, reply_markup={"inline_keyboard": [[
            {"text": l, "callback_data": f"a:{qid}:{i}"} for i, l in enumerate("ABCD")]]})
        if log:
            log_question(chat, question, correct, options, why, link)
        if numbered:
            time.sleep(3)

NO_NEW = "No new questions left here for now. Try another topic, or /mcq for a random one."

def ask(chat, row=None):
    questions = make_questions(chat, 1, row)
    if not questions:
        return tg("sendMessage", chat_id=chat, text=NO_NEW)
    send_questions(chat, questions, False)

def ask_five(chat, row=None):
    tg("sendMessage", chat_id=chat, text="🧠 Making 5 questions…")
    questions = make_questions(chat, 5, row)
    if not questions:
        return tg("sendMessage", chat_id=chat, text=NO_NEW)
    send_questions(chat, questions, True)

def next_quiz(chat, make):
    """Stay on this chat's chosen topic; random notes if none is chosen."""
    revising.discard(chat)
    try:
        topic = topics.get(chat)
        if not topic:
            return make(chat)
        row = book_row(chat, topic[5:]) if topic.startswith("book:") else topic_row(chat, topic)
        if row:
            make(chat, row)
    except Exception as e:
        print("quiz failed:", str(e).replace(TOKEN, "***"), flush=True)
        tg("sendMessage", chat_id=chat, text="Couldn't make the quiz. Try again later.")

def topic_row(chat, topic):
    """Make a note on the asked topic, so the MCQ buttons work on it."""
    words = set(re.findall(r"[^\s,.-]+", topic.lower()))
    generic = {"scheme", "schemes", "yojana", "yojna", "yojnas", "yojanas", "government", "govt", "sarkari",
               "gujarat", "gujrat", "india", "indian", "central", "of", "the", "ni", "યોજના", "ગુજરાત", "ભારત"}
    if words <= generic:
        if words & {"gujarat", "gujrat", "ગુજરાત"}:
            pool = GUJARAT_SCHEMES
        elif words & {"india", "indian", "central", "ભારત"}:
            pool = INDIA_SCHEMES
        else:
            pool = SCHEMES
        topic = random.choice(pool)
    key_name = topic.lower()
    uses = topic_uses[key_name] = topic_uses.get(key_name, 0) + 1
    aspect = ASPECTS[(uses - 1) // 3 % len(ASPECTS)]  # new material after every 3 quizzes
    if (key_name, aspect) in topic_cache:
        return topic_cache[key_name, aspect]
    tg("sendMessage", chat_id=chat, text=f"📚 Preparing MCQ on {topic}…")
    prompt = (STYLE + f"Give the exam facts on '{topic}', focusing on {aspect}. Only if it is another state's scheme, "
              "reply only OUT OF SCOPE in English.")
    try:
        body = grounded(prompt, [f"{topic} {aspect}"])
    except Exception as e:
        print("search unavailable:", e, flush=True)
        body = summarize_raw(prompt)
        tg("sendMessage", chat_id=chat, text="⚠️ Not checked by live search. Verify the answers.")
    if body.strip().upper().startswith("OUT OF SCOPE"):
        tg("sendMessage", chat_id=chat, text="Only Gujarat and Government of India schemes are covered.")
        return None
    link = "https://www.google.com/search?q=" + requests.utils.quote(f"{topic} {aspect}")
    note = f"📌 <b>{html.escape(topic)}</b>\n\n{rich(flatten(body)[:2800].rsplit(chr(10), 1)[0])}"
    save_note(link, note)
    topic_cache[key_name, aspect] = link, note
    return link, note

def quiz_command(chat, text):
    command, _, topic = text.partition(" ")
    if topic.strip():
        topics[chat] = topic.strip()
    else:
        topics.pop(chat, None)  # plain /mcq: selected book, else random
        book = active_book()
        if book:
            topics[chat] = "book:" + book[0]
    next_quiz(chat, ask_five if command.startswith("/quiz5") else ask)

votes, showing = {}, set()
EXPLAIN_SECONDS = 120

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
        text = (f"💡 <b>Answer: {'ABCD'[right]}) {html.escape(options[right])}</b>\n\n{rich(why[:2500])}\n\n"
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
    if chat in CHATS and cb["data"].startswith(("a:", "v:", "w:")):
        return quiz_tap(cb, chat)
    if chat in CHATS and cb["data"].startswith("s:") and row:
        if DB: db("INSERT INTO saved VALUES (%s) ON CONFLICT DO NOTHING", (row[0],))
        else: memory_saved.add(row[0])
        toast = "Saved ✅ See /saved"
    tg("answerCallbackQuery", callback_query_id=cb["id"], text=toast)
    if chat not in CHATS or cb["data"].startswith("s:"): return
    if cb["data"].startswith(("k:", "b:")):
        return source_tap(chat, cb["data"], cb["message"]["message_id"])
    if cb["data"].startswith("y:"):
        return scheme_tap(chat, cb["data"], cb["message"]["message_id"])
    if cb["data"] == "z:yes":
        return fresh_start(chat) if chat == CHAT_ID else None
    if cb["data"].startswith("d:"): return set_level(chat, "/level " + cb["data"][2:])
    if cb["data"].startswith("l:"): return set_language(chat, "/lang " + cb["data"][2:])
    if cb["data"].startswith("q:"): return ask(chat, row)
    if cb["data"].startswith("f:"): return ask_five(chat, row)
    if cb["data"] == "next":
        return repeat_question(chat) if chat in revising else next_quiz(chat, ask)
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

GUJARAT_SCHEMES = [
    'Namo Lakshmi Yojana',
    'Namo Saraswati Vigyan Sadhana Yojana',
    'Namo Shri Yojana',
    'Vahli Dikri Yojana',
    'Mukhyamantri Yuva Swavalamban Yojana',
    'Mukhyamantri Gyan Sadhana Merit Scholarship',
    'Mission Schools of Excellence',
    'Saraswati Sadhana Cycle Yojana',
    'Kunwarbai Nu Mameru Yojana',
    'Saat Phera Samuh Lagna Yojana',
    'Mukhyamantri Matrushakti Yojana',
    'Ganga Swarupa Arthik Sahay Yojana',
    'Chiranjeevi Yojana',
    'Bal Sakha Yojana',
    'PMJAY-MA health scheme Gujarat',
    'Kisan Suryoday Yojana',
    'Mukhyamantri Kisan Sahay Yojana',
    'Sat Pagla Khedut Kalyan Na',
    'i-Khedut Portal schemes',
    'Sujalam Sufalam Jal Abhiyan',
    'SAUNI Yojana',
    'Manav Garima Yojana',
    'Manav Kalyan Yojana',
    'Vajpayee Bankable Yojana',
    'Mukhyamantri Apprenticeship Yojana',
    'Shri Vajpayee Shramik Annapurna Yojana',
    'Vanbandhu Kalyan Yojana',
    'Sagarkhedu Sarvangi Kalyan Yojana',
    'Mukhyamantri Gruh Yojana',
    'Dr Ambedkar Awas Yojana',
    'Pandit Deendayal Upadhyay Awas Yojana',
    'Mukhyamantri Amrutum MA Vatsalya Yojana',
    'Niradhar Vrudh Sahay Yojana',
    'Sant Surdas Yojana',
    'SWAGAT Online Grievance Programme',
]
INDIA_SCHEMES = [
    'PM-KISAN',
    'PM Fasal Bima Yojana',
    'Kisan Credit Card',
    'PM Krishi Sinchayee Yojana',
    'Soil Health Card',
    'e-NAM',
    'PM-KUSUM',
    'PM Matsya Sampada Yojana',
    'Ayushman Bharat PM-JAY',
    'Ayushman Arogya Mandir',
    'PM Bhartiya Janaushadhi Pariyojana',
    'Mission Indradhanush',
    'PM Matru Vandana Yojana',
    'Janani Suraksha Yojana',
    'Poshan Abhiyaan',
    'Beti Bachao Beti Padhao',
    'Sukanya Samriddhi Yojana',
    'Mission Shakti',
    'PM Awas Yojana',
    'Jal Jeevan Mission',
    'Swachh Bharat Mission',
    'PM Ujjwala Yojana',
    'PM Surya Ghar Muft Bijli Yojana',
    'VB-G RAM G rural employment scheme',
    'DAY-NRLM',
    'PM Gram Sadak Yojana',
    'SVAMITVA Scheme',
    'PM JANMAN',
    'Vibrant Villages Programme',
    'PM Garib Kalyan Anna Yojana',
    'One Nation One Ration Card',
    'PM Jan Dhan Yojana',
    'PM Mudra Yojana',
    'PM Jeevan Jyoti Bima Yojana',
    'PM Suraksha Bima Yojana',
    'Atal Pension Yojana',
    'PM SVANidhi',
    'PM Vishwakarma',
    'PMEGP',
    'Startup India',
    'Make in India',
    'Production Linked Incentive Scheme',
    'Skill India PM Kaushal Vikas Yojana',
    'PM SHRI Schools',
    'Samagra Shiksha',
    'PM Poshan',
    'PM Vidyalaxmi',
    'Digital India',
    'Smart Cities Mission',
    'AMRUT',
    'PM Gati Shakti',
    'UDAN',
    'Sagarmala',
    'Bharatmala',
]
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

def grounded(prompt, queries):
    try:
        return tavily_answer(prompt, queries)
    except Exception as e:
        why = f"Tavily: {str(e)[:200]}"
        print(why, flush=True)
    if not GROQ_KEY:
        raise RuntimeError(why + " | GROQ_API_KEY not set")
    try:
        body = groq_search(prompt + " Search the web first, prefer .gov.in pages, and list the source links."
                           + lang_rule(""))
    except Exception as e:
        raise RuntimeError(f"{why} | {e}")
    return body + "\n\n🔎 Live search by Groq"

def tavily_answer(prompt, queries):
    """Search the web, then let Gemini write ONLY from what was found."""
    if not TAVILY_KEY:
        raise RuntimeError("TAVILY_API_KEY is not set")
    pages, titles = {}, {}
    trusted = [domain(url) for _, _, url, on in all_sites() if on]
    # search the selected sites first; search everywhere only if they return nothing
    for q, only in [(q, d) for d in ([trusted, []] if trusted else [[]]) for q in queries]:
        if not only and trusted and pages:
            break
        r = requests.post("https://api.tavily.com/search",
            headers={"Authorization": f"Bearer {TAVILY_KEY}"},
            json={"query": q, "max_results": 5, "include_raw_content": True,
                  **({"include_domains": only} if only else {})}, timeout=60)
        r.raise_for_status()
        for x in r.json()["results"]:
            titles[x["url"]] = re.sub(r"[\[\]\n]", " ", x.get("title") or "Source")[:90]
            pages[x["url"]] = (x.get("raw_content") or x.get("content") or "")[:6000]
    if not pages:
        raise RuntimeError("search returned nothing")
    sources = "\n\n".join(f"SOURCE {u}\n{t}" for u, t in pages.items())
    body = summarize_raw(prompt + "\nUse ONLY the sources below, not your memory. Prefer government (.gov.in) "
                         "sources. If a detail is missing or sources disagree, say 'not confirmed'.\n\n" + sources)
    links = sorted(pages, key=lambda u: ".gov.in" not in u)[:4]
    return body + "\n\n🔗 Sources checked:\n" + "\n".join(f"📄 [{titles[u]}]({u})" for u in links)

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
        answer_text = "⚠️ Not checked by live search. Verify, especially themes.\n\n" + summarize_raw(prompt)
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
        query = f"(appointed+OR+takes+charge)+(India+OR+Gujarat)+after:{start}+before:{end + timedelta(days=1)}"
        feed = get("https://news.google.com/rss/search?q=" + query + "&hl=en-IN&gl=IN&ceid=IN:en")
        news = "\n".join(e.title for e in feedparser.parse(feed.content).entries[:40])
        if not news:
            return tg("sendMessage", chat_id=chat, text="No appointment news found for those dates.")
        answer_text = ("⚠️ Made from headlines only, so details may be missing.\n\n" + summarize_raw(
            prompt + " Use ONLY these headlines and skip anything not in them:\n" + news))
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
    checked = True
    try:
        body = grounded(prompt, [f"{name} official eligibility benefits how to apply",
                                 f"{name} latest changes {today().year}"])
    except Exception as e:
        print("search unavailable:", e, flush=True)
        checked, body = False, summarize_raw(prompt)
    if body.strip().upper().startswith("OUT OF SCOPE"):
        return tg("sendMessage", chat_id=chat, text="Only Gujarat and Government of India schemes are covered.")
    warning = "" if checked else "⚠️ Not checked by live search. Confirm on the official site.\n\n"
    link = "https://www.google.com/search?q=" + requests.utils.quote(name + " official site")
    note = f"📌 <b>{html.escape(name)}</b>\n\n{html.escape(warning)}{rich(flatten(body)[:2800].rsplit(chr(10), 1)[0])}"
    save_note(link, note)
    markup = {"inline_keyboard": [
        [{"text": "📝 MCQ on this scheme", "callback_data": "q:" + key(link)},
         {"text": "🧠 5 MCQs", "callback_data": "f:" + key(link)}],
        [{"text": "🔎 Check official site", "url": link},
         {"text": "🔖 Save", "callback_data": "s:" + key(link)}]]}
    send_long(chat, f"📌 **{name}**\n\n{warning}{body}", markup)

PER_PAGE = 8
GROUPS = {"g": ("Gujarat", GUJARAT_SCHEMES), "i": ("India", INDIA_SCHEMES)}

def show_buttons(chat, text, rows, message_id=None):
    data = {"chat_id": chat, "text": text, "reply_markup": {"inline_keyboard": rows}}
    if message_id:
        tg("editMessageText", message_id=message_id, **data)
    else:
        tg("sendMessage", **data)

def schemes_command(chat, text, message_id=None):
    rows = [[{"text": f"{name} schemes ({len(items)})", "callback_data": f"y:p:{g}:0"}]
            for g, (name, items) in GROUPS.items()]
    show_buttons(chat, "🏛 Government schemes. Choose a list:", rows, message_id)

def scheme_tap(chat, data, message_id):
    _, action, *rest = data.split(":")
    if action == "home":
        return schemes_command(chat, "", message_id)
    group, number = rest[0], int(rest[1])
    name, items = GROUPS[group]
    if action == "p":
        pages = (len(items) - 1) // PER_PAGE + 1
        rows = [[{"text": items[i], "callback_data": f"y:s:{group}:{i}"}]
                for i in range(number * PER_PAGE, min((number + 1) * PER_PAGE, len(items)))]
        nav = [{"text": f"{number + 1}/{pages}", "callback_data": "done"}]
        if number > 0:
            nav.insert(0, {"text": "◀ Prev", "callback_data": f"y:p:{group}:{number - 1}"})
        if number < pages - 1:
            nav.append({"text": "Next ▶", "callback_data": f"y:p:{group}:{number + 1}"})
        rows += [nav, [{"text": "⬅ Lists", "callback_data": "y:home"}]]
        return show_buttons(chat, f"🏛 {name} schemes:", rows, message_id)
    scheme = items[number]
    if action == "s":
        rows = [[{"text": "📖 Explain scheme", "callback_data": f"y:e:{group}:{number}"}],
                [{"text": "📝 1 MCQ", "callback_data": f"y:q:{group}:{number}"},
                 {"text": "🧠 5 MCQs", "callback_data": f"y:f:{group}:{number}"}],
                [{"text": "⬅ Back", "callback_data": f"y:p:{group}:{number // PER_PAGE}"}]]
        return show_buttons(chat, f"📌 {scheme}\nWhat do you want?", rows, message_id)
    if action == "e":
        try:
            return scheme_command(chat, "/scheme " + scheme)
        except Exception as e:
            print("scheme failed:", str(e).replace(TOKEN, "***"), flush=True)
            return tg("sendMessage", chat_id=chat, text="Couldn't explain the scheme. Try again later.")
    topics[chat] = scheme  # "Next question" stays on this scheme
    next_quiz(chat, ask if action == "q" else ask_five)

memory_sites, memory_books, book_files, book_done = {}, {}, {}, {}

def all_sites():
    """[(id, name, url, active)]"""
    if DB:
        with psycopg.connect(DB) as c:
            return c.execute("SELECT id, name, url, active FROM sites ORDER BY name").fetchall()
    return sorted(memory_sites.values(), key=lambda r: r[1])

def domain(url):
    return url.split("/")[2].lower().removeprefix("www.")

def sites_command(chat, text="", message_id=None):
    rows = [[{"text": f"{'✅' if on else '⬜'} {name} ({domain(url)})"[:60], "callback_data": "k:t:" + i},
             {"text": "🗑", "callback_data": "k:x:" + i}] for i, name, url, on in all_sites()]
    info = ("🌐 Trusted sites. Tap a name to select or unselect.\nAdd: /addsite name https://link"
            if rows else "No sites yet. Add one: /addsite name https://link")
    show_buttons(chat, info, rows, message_id)

def addsite_command(chat, text):
    parts = text.split()[1:]
    if not parts or not re.match(r"https?://[^/\s]+\.[^/\s]+", parts[-1]):
        return tg("sendMessage", chat_id=chat, text="Use: /addsite name https://link")
    url = parts[-1]
    name = " ".join(parts[:-1])[:30] or domain(url)
    i = key(name.lower())
    if DB:
        db("INSERT INTO sites VALUES (%s,%s,%s,TRUE) ON CONFLICT (id) DO UPDATE SET url=EXCLUDED.url, active=TRUE",
           (i, name, url))
    else:
        memory_sites[i] = (i, name, url, True)
    sites_command(chat)

def change_site(i, remove):
    if DB:
        db("DELETE FROM sites WHERE id=%s" if remove else "UPDATE sites SET active = NOT active WHERE id=%s", (i,))
    elif remove:
        memory_sites.pop(i, None)
    elif i in memory_sites:
        r = memory_sites[i]
        memory_sites[i] = r[:3] + (not r[3],)

def removesite_command(chat, text):
    i = key(text.partition(" ")[2].strip().lower())
    if i not in [r[0] for r in all_sites()]:
        return sites_command(chat)
    change_site(i, True)
    sites_command(chat)

def site_news(name, url):
    """RSS feed if the link is one, otherwise recent Google News headlines from that site."""
    try:
        entries = feedparser.parse(get(url).content).entries[:10]
    except Exception as e:
        print("site failed:", url, e, flush=True)
        entries = []
    if entries:
        return [(name, e.title, e.link) for e in entries]
    return headlines(name, "site:" + domain(url))

def all_books():
    """[(id, name, file_id, active)]"""
    if DB:
        with psycopg.connect(DB) as c:
            return c.execute("SELECT id, name, file_id, active FROM books ORDER BY name").fetchall()
    return sorted(memory_books.values(), key=lambda r: r[1])

def find_book(i):
    return next((r for r in all_books() if r[0] == i), None)

def active_book():
    return next((r for r in all_books() if r[3]), None)

def books_command(chat, text="", message_id=None):
    rows = [[{"text": f"{'✅' if on else '📕'} {name}"[:60], "callback_data": "b:o:" + i}]
            for i, name, _, on in all_books()]
    info = ("📚 Your books. Tap one." if rows else
            "No books yet. Send a PDF with the caption /addbook, or reply /addbook to a PDF.")
    show_buttons(chat, info, rows, message_id)

def add_book(chat, doc, text):
    if doc.get("mime_type") != "application/pdf":
        return tg("sendMessage", chat_id=chat, text="Send a PDF with the caption /addbook, or reply /addbook to a PDF.")
    if doc.get("file_size", 0) > 20 * 1024 * 1024:
        return tg("sendMessage", chat_id=chat, text="PDF is over 20 MB (Telegram's limit for bots). Split it first.")
    name = (text.partition(" ")[2].strip() or doc.get("file_name", "Book"))[:50]
    i = key(doc["file_unique_id"])
    if DB:
        db("INSERT INTO books VALUES (%s,%s,%s,FALSE) ON CONFLICT (id) DO UPDATE SET name=EXCLUDED.name, "
           "file_id=EXCLUDED.file_id", (i, name, doc["file_id"]))
    else:
        memory_books[i] = (i, name, doc["file_id"], False)
    tg("sendMessage", chat_id=chat, text=f"Added: {name}")
    books_command(chat)

def select_book(i):
    """Select one book; tapping the selected book again unselects it."""
    if DB:
        db("UPDATE books SET active = (id = %s AND NOT active)", (i,))
    else:
        for k, r in memory_books.items():
            memory_books[k] = r[:3] + (k == i and not r[3],)

def remove_book(i):
    if DB: db("DELETE FROM books WHERE id=%s", (i,))
    else: memory_books.pop(i, None)
    book_files.clear()

def removebook_command(chat, text):
    name = text.partition(" ")[2].strip().lower()
    for r in all_books():
        if r[1].lower() == name:
            remove_book(r[0])
    books_command(chat)

def book_row(chat, i):
    """Read a few pages not used yet and turn them into a note for MCQs."""
    book = find_book(i)
    if not book:
        tg("sendMessage", chat_id=chat, text="That book was removed. See /books")
        return None
    from pypdf import PdfReader, PdfWriter
    if i not in book_files:
        path = tg("getFile", file_id=book[2])["file_path"]
        r = requests.get(f"https://api.telegram.org/file/bot{TOKEN}/{path}", timeout=120)
        r.raise_for_status()
        book_files.clear()  # keep only one book in memory (small free server)
        book_files[i] = r.content
    pages = PdfReader(io.BytesIO(book_files[i])).pages
    starts = list(range(0, len(pages), 6))
    done = book_done.setdefault(i, set())
    if done.issuperset(starts):
        done.clear()
    start = random.choice([n for n in starts if n not in done])
    end = min(start + 6, len(pages))
    tg("sendMessage", chat_id=chat, text=f"📖 Reading {book[1]}, pages {start + 1}-{end}…")
    writer, out = PdfWriter(), io.BytesIO()
    for n in range(start, end):
        writer.add_page(pages[n])
    writer.write(out)
    prompt = ("List the exam facts printed on these book pages, one per line, with names, years and numbers. "
              "Use only these pages. If there is nothing to study, reply only SKIP." + lang_rule(""))
    r = requests.post(f"https://generativelanguage.googleapis.com/v1beta/models/{MODEL}:generateContent",
                      headers={"x-goog-api-key": GEMINI_KEY}, timeout=180, json={"contents": [{"parts": [
                          {"inline_data": {"mime_type": "application/pdf",
                                           "data": base64.b64encode(out.getvalue()).decode()}},
                          {"text": prompt}]}]})
    r.raise_for_status()
    body = "".join(p.get("text", "") for p in r.json()["candidates"][0]["content"]["parts"]).strip()
    done.add(start)
    if body.upper().startswith("SKIP"):
        tg("sendMessage", chat_id=chat, text="Nothing to study on those pages. Tap again.")
        return None
    link = f"https://t.me/#book-{i}-{start}"
    note = f"📌 <b>{html.escape(book[1])}</b> (pages {start + 1}-{end})\n\n{rich(body[:2800])}"
    save_note(link, note)
    return link, note

def source_tap(chat, data, message_id):
    kind, action, i = data.split(":")
    if kind == "k":
        change_site(i, action == "x")
        return sites_command(chat, message_id=message_id)
    if action == "s":
        select_book(i)
        topics.pop(chat, None)
    if action == "x":
        remove_book(i)
    if action in ("x", "l"):
        return books_command(chat, message_id=message_id)
    if action in ("q", "f"):
        topics[chat] = "book:" + i
        return next_quiz(chat, ask if action == "q" else ask_five)
    book = find_book(i)
    if not book:
        return books_command(chat, message_id=message_id)
    rows = [[{"text": "Unselect" if book[3] else "✅ Select for /mcq", "callback_data": "b:s:" + i}],
            [{"text": "📝 1 MCQ", "callback_data": "b:q:" + i}, {"text": "🧠 5 MCQs", "callback_data": "b:f:" + i}],
            [{"text": "🗑 Remove", "callback_data": "b:x:" + i}, {"text": "⬅ Back", "callback_data": "b:l:" + i}]]
    show_buttons(chat, f"📕 {book[1]}" + (" (selected)" if book[3] else ""), rows, message_id)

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
        body = (f"⚠️ Live search failed ({str(e)[:300]}). This is from AI memory, so verify it.\n\n"
                + summarize_raw(prompt))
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
        warning = "⚠️ Not checked by live search. Verify before memorising.\n\n"
        body = summarize_raw(prompt.replace("Write references as [page title](url).", ""))
    link = "https://www.google.com/search?q=" + requests.utils.quote(topic)
    save_note(link, f"📌 <b>{html.escape(topic)}</b>\n\n{html.escape(warning)}"
                    f"{rich(flatten(body)[:2800].rsplit(chr(10), 1)[0])}")
    send_long(chat, f"📌 **{topic}**\n\n{warning}{body}", {"inline_keyboard": [
        [{"text": "📝 MCQ", "callback_data": "q:" + key(link)},
         {"text": "🧠 5 MCQs", "callback_data": "f:" + key(link)}],
        [{"text": "🔖 Save", "callback_data": "s:" + key(link)}]]})

COMMANDS = {"/learn": learn_command, "/lang": set_language, "/level": set_level, "/upsc": toggle_upsc, "/reset": reset_command, "/day": day_command, "/days": days_command, "/appointments": appointments_command, "/scheme": scheme_command, "/schemes": schemes_command, "/sites": sites_command, "/addsite": addsite_command,
            "/removesite": removesite_command, "/books": books_command, "/removebook": removebook_command,
            "/repeat": repeat_question}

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
        extra = []
        for _, name, url, on in all_sites():
            if on:
                fetch = lambda name=name, url=url: site_news(name, url)
                fetch.__name__ = name
                extra.append(fetch)
        for source in (*extra, pib, cmo, mea):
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
                words = (text or m.get("caption", "")).split()
                command = words[0].split("@")[0].lower() if words else ""
                if command == "/addbook" and chat in CHATS:
                    doc = doc or (m.get("reply_to_message") or {}).get("document") or {}
                    add_book(chat, doc, text or m.get("caption", ""))
                elif command == "/pdf" and chat in CHATS:
                    doc = doc or (m.get("reply_to_message") or {}).get("document") or {}
                    if doc.get("mime_type") != "application/pdf":
                        tg("sendMessage", chat_id=chat, text="Reply /pdf to a PDF, or send the PDF with /pdf as its caption.")
                        continue
                    try:
                        pakshik(chat, doc)
                    except Exception as e:
                        print("pdf failed:", str(e).replace(TOKEN, "***"), flush=True)
                        tg("sendMessage", chat_id=chat, text="Couldn't process that PDF. Check the Render log.")
                elif text.startswith("/id"):
                    tg("sendMessage", chat_id=chat, text=chat)
                elif text.startswith(("/quiz5", "/mcq")) and chat in CHATS:
                    quiz_command(chat, text)
                elif text.startswith("/range") and chat in CHATS:
                    range_command(chat, text)
                elif text.startswith("/saved") and chat in CHATS:
                    show_saved(chat)
                elif text.startswith(("/help", "/start")):
                    tg("sendMessage", chat_id=chat, text="/now - fetch updates\n/mcq [topic] - practice\n/quiz5 [topic] - 5 MCQs\n/learn - teach a topic\n"
                       "/range - notes by date\n/days - important days\n/day - one day with theme\n/lang - language\n/level - MCQ difficulty 1-7\n/upsc - UPSC mode on/off\n/reset - fresh start\n/appointments - appointments\n/scheme - next scheme\n/schemes - scheme list\n/pdf - reply to a PDF to make notes\n/sites /addsite /removesite - trusted sites\n/books /addbook /removebook - study books\n/repeat - revise old MCQs\n/saved - bookmarks\n/id - chat ID")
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
    if DB: db("CREATE TABLE IF NOT EXISTS sites (id TEXT PRIMARY KEY, name TEXT, url TEXT, active BOOLEAN)")
    if DB: db("CREATE TABLE IF NOT EXISTS books (id TEXT PRIMARY KEY, name TEXT, file_id TEXT, active BOOLEAN)")
    if DB: db("CREATE TABLE IF NOT EXISTS state (name TEXT PRIMARY KEY, value INT)")
    if DB:
        row = db("SELECT value FROM state WHERE name='lang'")
        if row: language.update(code=list(LANGS)[row[0]], chosen=True)
        row = db("SELECT value FROM state WHERE name='level'")
        if row: level["value"] = row[0]
        row = db("SELECT value FROM state WHERE name='upsc'")
        if row: upsc["on"] = bool(row[0])
    server = HTTPServer(("0.0.0.0", int(os.getenv("PORT", "10000"))), Health)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    threading.Thread(target=scheduler, daemon=True).start()
    commands()
