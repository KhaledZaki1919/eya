"""Requests that need no model: open, search, type, press, scroll, click.

`steps(text)` reads a whole Arabic or English request, or returns None and the
plan's model gets it. Each step is ("line", <command line>), ("click", <name>)
for a control to find by its name, or ("say", <what to answer>). The lines run
through the same safety gate as a model's."""

from __future__ import annotations

import datetime
import json
import re
from typing import Any, AsyncIterator, Callable
from urllib.parse import quote_plus

from ..brain.loop import moves_focus
from ..commands import MAX_TYPE_CHARS, MUTATING, Command, parse_line, quote
from ..safety.gate import presses_focus
from .apps import plain

SITES = {
    "youtube": "https://www.youtube.com", "يوتيوب": "https://www.youtube.com", "اليوتيوب": "https://www.youtube.com",
    "google": "https://www.google.com", "جوجل": "https://www.google.com", "قوقل": "https://www.google.com",
    "gmail": "https://mail.google.com", "جيميل": "https://mail.google.com", "الجيميل": "https://mail.google.com",
    "facebook": "https://www.facebook.com", "فيسبوك": "https://www.facebook.com", "الفيسبوك": "https://www.facebook.com",
    "فيس بوك": "https://www.facebook.com", "instagram": "https://www.instagram.com", "انستجرام": "https://www.instagram.com",
    "انستقرام": "https://www.instagram.com", "twitter": "https://x.com", "تويتر": "https://x.com",
    "linkedin": "https://www.linkedin.com", "لينكد ان": "https://www.linkedin.com",
    "chatgpt": "https://chatgpt.com", "شات جي بي تي": "https://chatgpt.com",
    "github": "https://github.com", "جيت هب": "https://github.com", "amazon": "https://www.amazon.com",
    "امازون": "https://www.amazon.com", "خرايط جوجل": "https://maps.google.com", "google maps": "https://maps.google.com",
    "ترجمه جوجل": "https://translate.google.com", "google translate": "https://translate.google.com",
}  # fmt: skip
SEARCH = {
    "youtube": "https://www.youtube.com/results?search_query=",
    "google": "https://www.google.com/search?q=",
    "maps": "https://www.google.com/maps/search/",
}
ENGINES = {
    "youtube": "youtube", "يوتيوب": "youtube", "اليوتيوب": "youtube", "google": "google", "جوجل": "google",
    "قوقل": "google", "كروم": "google", "chrome": "google", "النت": "google", "الانترنت": "google", "internet": "google",
    "الخرايط": "maps", "خرايط": "maps", "maps": "maps",
}  # fmt: skip
OPEN = {"افتح", "افتحي", "افتحلي", "افتحيلي", "فتح", "شغل", "شغلي", "open", "launch", "start"}
FIND = {"ابحث", "ابحثي", "ابحثلي", "ابحثيلي", "دور", "دوري", "دورلي", "دوريلي", "سيرش", "search", "google"}
TYPE = {"اكتب", "اكتبي", "type", "write"}
COMPOSE = {"اكتبلي", "اكتبيلي"}  # "write me ...": usually asks for a text, not for these words
CLICK = {"دوس", "دوسي", "اضغط", "اضغطي", "انقر", "click"}
VERBS = OPEN | FIND | TYPE | CLICK | COMPOSE
# "I want you to open ...": what comes before the request itself.
WANT = re.compile(
    r"^(?:(?:انا )?(?:عايز|عاوز|عايزه|عاوزه|عايزك|عاوزك|عايزاك|عاوزاك|ابغي|ابغاك|ابي|ابيك|محتاج|محتاجك|ممكن|تقدر|تقدري|ياريت)"
    r"|i (?:want|need|would like) (?:you )?to|i'd like (?:you )?to|(?:can|could|would) you)(?: ان| انك)? (?=\S)"
)
# After it the verb is in the present: تفتحي, تكتب.
PRESENT = re.compile(r"^(و?)[تا](فتح|كتب|بحث|دور|ضغط|دوس|شغل|نقر)(ي|لي|يلي)?$")
STEM = {"فتح": "افتح", "كتب": "اكتب", "بحث": "ابحث", "دور": "دور", "ضغط": "اضغط", "دوس": "دوس", "شغل": "شغل", "نقر": "انقر"}
JOINS = {"و", "ثم", "بعدين", "وبعدين", "وبعدها", "and", "then"}
SKIP = {"لي", "ليا", "برنامج", "تطبيق", "موقع", "فولدر", "مجلد", "صفحه", "the", "app"}
POLITE = {"من فضلك", "لو سمحت", "لو سمحتي", "بليز", "please", "طيب", "ممكن", "يلا", "دلوقتي", "الحين", "تكفين"}
# "Type a message to Ahmed" is a job for the model, not text to type.
NOT_TEXT = re.compile(
    r"^(رساله|رد|ايميل|بريد|تقرير|مقال|كود|قصه|ملخص|قصيده|شعر|نكته|فقره|نص|موضوع|قايمه|قائمه|ليسته|لسته|خطاب|وصف|تعليق"
    r"|بوست|منشور|اعتذار|دعوه|خطه|جدول|حاجه|شي|كلام|بحث|سيره|اسمي|عنواني|رقمي|التاريخ|الوقت|تاريخ|لي |لاحمد"
    r"|a |an |the |me |my |some|something|code |down |to |about )"
)
# "The word X", "in it X": these words are about the text, not part of it.
LABEL = re.compile(r"^(?:(?:كلمه|عباره|جمله|the words?|the phrase|the text|in it|there|فيها|فيه|هناك|جواها|جواه) )+")
NOTEPAD = {"المفكره", "مفكره", "النوت باد", "نوت باد", "نوتباد", "النوتباد", "notepad", "the notepad"}
WHERE = re.compile(r"^(.+?) (?:في|فى|ف|جوه|داخل|علي|in|into|on) (?:برنامج |تطبيق )?(\S+(?: \S+)?)$")
# Written there means more than opening it: a new document, a chat, a page.
ELSEWHERE = {"وورد", "الوورد", "word", "اكسل", "الاكسل", "excel", "واتساب", "الواتساب", "whatsapp", "كروم", "chrome",
             "جوجل", "google", "الايميل", "email", "outlook", "تيليجرام", "telegram", "المتصفح", "browser"}  # fmt: skip
QUOTES = "\"'«»“”"

KEYS = {
    "press ctrl+c": "انسخ|انسخي|نسخ|copy",
    "press ctrl+v": "الصق|الصقي|لصق|paste",
    "press ctrl+a": "حدد الكل|حددي الكل|سلكت الكل|select all",
    "press ctrl+z": "تراجع|تراجعي|undo",
    "press ctrl+s": "احفظ|احفظي|حفظ|احفظ الملف|save",
    "press ctrl+t": "تاب جديد|تبويب جديد|افتح تاب جديد|افتحي تاب جديد|new tab",
    "press ctrl+w": "اقفل التاب|اقفلي التاب|سكر التاب|اغلق التبويب|close tab",
    "press ctrl+tab": "التاب اللي بعده|التاب التالي|التبويب التالي|next tab",
    "press ctrl+shift+tab": "التاب اللي قبله|التاب السابق|التبويب السابق|previous tab",
    "press alt+left": "ارجع|ارجعي|ارجع لورا|رجوع|الصفحه السابقه|go back|back",
    "press alt+right": "قدام|روح قدام|go forward|forward",
    "press ctrl+r": "حدث الصفحه|حدثي الصفحه|ريفرش|اعمل ريفرش|refresh|reload",
    "press return": "انتر|اضغط انتر|اضغطي انتر|دوس انتر|دوسي انتر|enter|press enter",
    "press escape": "اسكيب|اضغط اسكيب|press escape|escape",
    "press win+d": "وريني سطح المكتب|اظهر سطح المكتب|صغر كل حاجه|show desktop",
    "press win+up": "كبر النافذه|كبري النافذه|كبر الشاشه|maximize",
    "press win+down": "صغر النافذه|صغري النافذه|minimize",
    "press ctrl+=": "كبر الخط|زووم ان|zoom in",
    "press ctrl+-": "صغر الخط|زووم اوت|zoom out",
}
FIXED = {plain(p): line for line, phrases in KEYS.items() for p in phrases.split("|")}
DOWN = "انزل|انزلي|انزل تحت|انزلي تحت|نزل|نزلي|سكرول تحت|scroll down|down"
UP = "اطلع|اطلعي|اطلع فوق|اطلعي فوق|طلع فوق|سكرول فوق|scroll up|up"
SCROLL = {plain(p): 6 for p in DOWN.split("|")} | {plain(p): -6 for p in UP.split("|")}
CLOCK = {plain(p) for p in "الساعه كام|كم الساعه|الساعه كم|كم الساعه الحين|what time is it".split("|")}
TODAY = {plain(p) for p in "النهارده ايه|النهارده كام|وش اليوم|تاريخ اليوم|اليوم كم|what is today".split("|")}
DAYS = ("الاثنين", "الثلاثاء", "الأربعاء", "الخميس", "الجمعة", "السبت", "الأحد")
STRIP = " .،,؛;!؟?\"«»"


def _wanted(text: str) -> str:
    """ "عايزك تفتحي المفكرة وتكتبي مرحبا" as a plain request."""
    m = WANT.match(plain(text) + " ")
    words = text.split()[len(m[0].split()) if m else 0 :]
    if not words or (m is None and not PRESENT.match(plain(words[0]))):
        return text
    if m and plain(words[0]) in ("اكتب", "write", "type") and re.match(r"(انا )?(عايز|عاوز|ابغي|ابي|محتاج)ه? |i ", m[0]):
        if " you " not in m[0]:
            return text  # "I want to write a complaint": the user's own task, for the model
    out, dictated = [], False
    for word in words:
        p = PRESENT.match(plain(word))
        if p is not None and not dictated:
            word = p[1] + STEM[p[2]] + ("لي" if (p[3] or "").endswith("لي") else "")
        verb = plain(word).removeprefix("و")
        dictated = dictated or verb in TYPE  # the rest is the user's own words
        out.append(word)
    return " ".join(out)


def _dictated(words: list[str]) -> tuple[str, str] | None:
    """(text to type, "notepad" or ""), or None when the words describe a text
    or a place and are not themselves what should be typed."""
    typed = " ".join(words).strip()
    if m := LABEL.match(plain(typed) + " "):
        typed = " ".join(typed.split()[len(m[0].split()) :])
    where = ""
    inside = typed.strip(QUOTES)
    if typed[:1] in QUOTES and inside:
        if not any(q in inside for q in QUOTES if q != "'"):
            return inside, ""  # quoted: exactly these words
        # Speech recognition puts quotes around some of the words by itself.
        typed = "".join(ch for ch in typed if ch not in QUOTES or ch == "'")
    if m := WHERE.match(plain(typed)):
        n = len(m[2].split())
        while n and " ".join(m[2].split()[:n]) not in NOTEPAD | ELSEWHERE:
            n -= 1
        if n == len(m[2].split()):
            if m[2] in ELSEWHERE:
                return None
            keep = len(m[1].split())
            typed, where = " ".join(typed.split()[:keep]), "notepad"
    if typed.split() and plain(typed.split()[-1]) in ("فيها", "فيه") and len(typed.split()) > 1:
        typed = " ".join(typed.split()[:-1])
    if not typed or NOT_TEXT.match(plain(typed) + " ") or len(typed) > min(900, MAX_TYPE_CHARS):
        return None
    return typed, where


def _parts(words: list[str]) -> list[list[str]]:
    """Split "open X and search for Y" where a new command begins. Text to
    type is only ended by Enter, so what is dictated stays whole."""
    out: list[list[str]] = [[]]
    for i, word in enumerate(words):
        p = plain(word)
        typing = bool(out[-1]) and plain(out[-1][0]) in TYPE
        rest = plain(" ".join(words[i:]))
        bare = rest[1:] if rest.startswith("و") else rest
        if typing:
            if (rest.startswith("و") or p in JOINS) and FIXED.get(re.sub(r"^(و|ثم|بعدين) ?", "", rest)) == "press return":
                out.append(["انتر"])
                return out
        elif out[-1] and p.startswith("و") and (p[1:] in VERBS or bare in FIXED):
            out.append([word.lstrip(STRIP)[1:]])
            continue
        elif out[-1] and p in JOINS and i + 1 < len(words) and plain(words[i + 1]) in VERBS:
            out.append([])
            continue
        elif p in JOINS and not out[-1]:
            continue
        out[-1].append(word)
    return [x for x in out if x]


def _search(words: list[str]) -> tuple[str, str] | None:
    """(engine, query) of what follows a search verb."""
    engine = ""
    small = [plain(w) for w in words]
    for i in range(len(words) - 1):
        if small[i] in ("في", "على", "علي", "ف", "on", "in") and small[i + 1] in ENGINES:
            if i == 0 or i + 2 == len(words):
                engine = ENGINES[small[i + 1]]
                words = words[:i] + words[i + 2 :]
                break
    while words and plain(words[0]) in ("عن", "علي", "على", "لي", "for", "about"):
        words = words[1:]
    query = " ".join(words).strip(STRIP)
    return (engine, query) if query else None


def _trim(text: str) -> str:
    text = " ".join(text.split()).strip(STRIP)
    again = True
    while again:
        again = False
        for p in POLITE:
            n = len(p.split())
            words = text.split()
            if len(words) > n and plain(" ".join(words[:n])) == plain(p):
                text, again = " ".join(words[n:]).strip(STRIP), True
            elif len(words) > n and plain(" ".join(words[-n:])) == plain(p) and plain(words[0]) not in TYPE:
                text, again = " ".join(words[:-n]).strip(STRIP), True
    return text


OTHER_SCREEN = re.compile(r"^(?:(?:بص|بصي|شوف|شوفي|روح|روحي|انتقل|انتقلي) )?(?:علي |ل)?(?:ال)?شاشه ال(تانيه|ثانيه|اخري)$|^other screen$")
SCREEN_N = re.compile(r"^(?:(?:بص|بصي|شوف|شوفي|روح|روحي) )?(?:علي |ل)?(?:ال)?(?:شاشه|screen) (?:رقم )?([1-9])$")


def steps(
    text: str, known_app: Callable[[str], bool], now: datetime.datetime | None = None, screens: int = 1
) -> list[tuple[str, str]] | None:
    text = _trim(_wanted(_trim(text)))
    whole = plain(text)
    now = now or datetime.datetime.now()
    if screens > 1:
        spoken = whole.replace("للشاشه", "الشاشه")
        if OTHER_SCREEN.match(spoken):
            return [("screen", "other")]
        if m := SCREEN_N.match(spoken):
            return [("screen", m[1])]
    if whole in CLOCK:
        return [("say", f"الساعة {now.hour % 12 or 12}:{now.minute:02d} {'صباحًا' if now.hour < 12 else 'مساءً'}")]
    if whole in TODAY:
        return [("say", f"اليوم {DAYS[now.weekday()]} {now.day}/{now.month}/{now.year}")]
    out: list[tuple[str, str]] = []
    site = ""
    for words in _parts(text.split()):
        phrase = plain(" ".join(words))
        if phrase in FIXED:
            out.append(("line", FIXED[phrase]))
            continue
        if phrase in SCROLL:
            out.append(("line", f"scroll {{x}} {{y}} 0 {SCROLL[phrase]}"))
            continue
        verb, rest = plain(words[0]), words[1:]
        if not out and verb.startswith("و") and verb[1:] in VERBS:
            verb = verb[1:]  # "...and write": said after a pause
        if not rest:
            return None
        if verb in OPEN:
            while len(rest) > 1 and plain(rest[0]) in SKIP:
                rest = rest[1:]
            name = " ".join(rest).strip(STRIP)
            url = SITES.get(plain(name))
            if url:
                out.append(("line", f"open {quote(url)}"))
            elif len(rest) <= 5 and known_app(name):
                out.append(("line", f"open {quote(name)}"))
            else:
                return None
            site = ENGINES.get(plain(name), "")
        elif verb in FIND:
            found = _search(rest)
            if found is None:
                return None
            engine, query = found
            if site:
                out.pop()  # "open YouTube and search for X" is one page
            elif not engine and out:
                return None  # a search inside the app just opened: the model's job
            out.append(("line", f"open {quote(SEARCH[engine or site or 'google'] + quote_plus(query))}"))
            site = ""
        elif verb in TYPE:
            found = _dictated(rest)
            if found is None:
                return None
            typed, where = found
            if where and not any(line.startswith("open ") for _, line in out):
                out.append(("line", f"open {quote(where)}"))
            out.append(("line", f"type {quote(typed)}"))
        elif verb in CLICK:
            while len(rest) > 1 and plain(rest[0]) in ("علي", "على", "on", "زر", "زرار", "كلمه", "the"):
                rest = rest[1:]
            if len(rest) > 5:
                return None
            out.append(("click", " ".join(rest).strip(STRIP)))
        else:
            return None
    return out or None


def follows_on(text: str) -> bool:
    """ "...and write hello": the rest of a request, said after a pause."""
    words = plain(text).split()
    if len(words) < 2:
        return False
    first = words[0].removeprefix("و")
    present = PRESENT.match(words[0])
    joined = words[0].startswith("و") and (first in VERBS or (present is not None and present[1] == "و"))
    return joined or (words[0] in JOINS and words[1] in VERBS)


def click_line(name: str, elements: list[dict]) -> str | None:
    """A click on the one control with this name; None when it is not clear."""
    want = plain(name)
    found = [e for e in elements if plain(str(e.get("title", ""))) == want and e.get("enabled", True)]
    acting = [e for e in found if e["role"] != "AXStaticText"] or found
    if len(acting) != 1:
        return None
    e = acting[0]
    return f"click {e['x'] + e['w'] // 2} {e['y'] + e['h'] // 2}"


CLOSED = re.compile(r'(?<!\\)"$')  # ends with a quotation mark that is not escaped


class QuickFirst:
    """The plan's model, except that a request `steps` could read is answered
    with its lines at once. The brain then asks again with a new picture, and
    that goes to the model: only it can tell whether the request succeeded.

    `done` in a reply that also acts was written before the result could be
    seen. It is dropped, so the model writes it after looking (`live`: in a
    dry run nothing changes, and there it stands).

    Text with a space, and Return, press whatever has focus, so the safety
    gate asks when it does not know what that is. After a click in the same
    reply it cannot know yet. Such a line is held back until the click has
    run and `settle` has seen the focused field; the gate then judges it as
    always. It is used only when every action before it really ran (`acts`
    counts those); after a refused, stale or failed one the model plans again."""

    def __init__(
        self, inner: Any, take: Callable, check: Callable, settle: Callable, held: list[str], acts: Callable, live: bool
    ):
        self.inner, self.take, self.check, self.settle, self.held = inner, take, check, settle, held
        self.acts, self.live = acts, live
        self.needs = 0  # the value of acts() at which the held lines may run

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)

    async def stream(self, messages, **kw) -> AsyncIterator[str]:
        prompt = "\n".join(str(m.content) for m in messages)
        lines, self.held[:] = list(self.held), []
        if not lines or self.acts() != self.needs:
            lines = self.take(prompt) or await self.check(prompt)
        start, sent = self.acts(), 0
        moved = opened = unread = False
        state = "run"  # then "hold" from the first line that must wait, then "drop"
        async for piece in _each(lines) if lines else _whole_answers(self.inner.stream(messages, **kw)):
            cmd = parse_line(piece.strip(), width=1 << 15, height=1 << 15)
            known = isinstance(cmd, Command)
            keys = known and cmd.verb in ("type", "press", "release")
            if state == "run" and known and cmd.verb == "done" and sent and self.live:
                state = "drop"
            if state == "run" and ((known and moved and presses_focus(cmd)) or (opened and keys)):
                state = "drop" if unread else "hold"  # also anything typed into an app that is just opening
                self.needs = start + sent
            if state == "hold":
                # Ready lines all wait their turn; of a model's, only keys and
                # text: what comes later is planned on the new picture.
                if known and (lines or keys):
                    self.held.append(piece.strip())
                elif piece.strip():
                    state = "drop"
            if state != "run":
                continue
            if known:
                if presses_focus(cmd):
                    await self.settle()
                moved, opened = moved or moves_focus(cmd), opened or cmd.verb == "open"
                sent += cmd.verb in MUTATING
            elif piece.strip():
                unread = True  # the brain may refuse it and skip what follows
            if known and cmd.verb == "answer":
                # The brain takes an answer card for an action: it would look
                # again and have the same answer written twice.
                for line in cmd.args["text"].splitlines():
                    if line.strip():
                        yield f"say {json.dumps(line.strip(), ensure_ascii=False)}\n"
                continue
            yield piece


async def _whole_answers(pieces: AsyncIterator[str]) -> AsyncIterator[str]:
    """An answer with real line breaks inside its quotes, as one line. Its
    lines are text to read, so none of them may ever run as a command."""
    held: list[str] = []
    async for piece in pieces:
        line = piece.strip()
        if not held and not (line.startswith('answer "') and not CLOSED.search(line[8:])):
            yield piece
            continue
        held.append(line)
        if len(held) > 1 and CLOSED.search(line):
            yield "\\n".join(held) + "\n"
            held = []
    if held:
        yield "\\n".join(held) + '"\n'


async def _each(lines: list[str]) -> AsyncIterator[str]:
    for line in lines:
        yield line + "\n"
