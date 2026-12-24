<h1 align="center">إيا · Eya</h1>

<p align="center"><b>مساعد كمبيوتر لويندوز بالعربي: قول أو اكتب اللي عايزه، وهو ينفّذه بالماوس والكيبورد.</b><br>
A Windows assistant you talk or type to, in Arabic or English. It uses your mouse and keyboard to do the job.</p>

<p align="center"><img src="assets/eya-voice.png" alt="نوت فيها إجابة سؤال، وشريط إيا وهو مستني تناديه بالاسم" width="760"></p>

<div dir="rtl">

## إيا بيعمل إيه؟

- **ينفّذ طلباتك على الجهاز:** يفتح البرامج، يدوّر، يكتب، يضغط وينزل في الصفحات. بعد كل خطوة بيبص على الشاشة ويتأكد من النتيجة.
- **يفهم الكلام والكتابة:** بالمصري أو السعودي أو الإنجليزي، وتقدر تستعمل الاتنين مع بعض.
- **يرد عليك بنوت:** لما تسأل سؤال، الإجابة تظهر في كارت على الشاشة، تنسخها أو تحركها أو تقفلها.
- **المايك مابيتلغبطش:** يسمع طلب واحد، وبعده مايسمعش غير اسمه لحد ما تناديه تاني.
- **يشتغل باشتراك ChatGPT** (Plus أو أعلى) من خلال Codex، أو بمفتاح OpenAI API.
- **يسألك قبل الخطوات الحساسة:** زي الإرسال والحذف والدفع. ولو حركت الماوس أو كتبت وهو شغال، يقف.

### أمثلة

| قول أو اكتب | اللي بيحصل |
|---|---|
| «افتح المفكرة واكتب أهلا» | يفتح Notepad ويكتب الكلمة |
| «إيه أحسن أكل قبل الجيم؟» | الإجابة تظهر في نوت |
| «نورة، وقف» | يوقف الشغل |
| «وبعد كده افتح كروم» | يضيف طلب جديد بعد الحالي |

«نورة» هو اسم النداء الافتراضي، وتقدر تغيّره من الإعدادات.

## التشغيل على ويندوز

محتاج Windows 10 أو 11 وPython 3.12.

</div>

```powershell
git clone https://github.com/KhaledZaki1919/eya
cd eya
py -3.12 -m venv .venv
.venv\Scripts\pip install -e ".[pilot,local-stt]"
.\eya-voice.cmd
```

<div dir="rtl">

بعدها من الإعدادات:

1. اقرا إيه اللي بيتبعت ووافق عليه.
2. اختار طريقة التشغيل: اشتراك ChatGPT (نزّل Codex من Microsoft Store وسجّل دخولك)، أو مفتاح OpenAI API.
3. لو عايز تناديه بالاسم، دوس «تنزيل موديل الصوت».

ابدأ أو اقفل بـ `Ctrl+Alt+Space`، وفي أي وقت دوس `Esc` مرتين عشان توقف كل حاجة.

## الخصوصية والأمان

- وهو شغال، صورة الشاشة بتتبعت لـ OpenAI. الصوت بيروح لـ Microsoft أو OpenAI حسب اختيارك، أو يفضل على جهازك.
- وهو مستني الاسم، الصوت بيتفحص على جهازك بس.
- مفتاح الـ API بيتحفظ في Windows Credential Manager، مش في ملف.
- الموديل ممكن يغلط، وفيه أزرار مايقدرش يعرف وظيفتها. تابعه في الحاجات المهمة، وابدأ بوضع التجربة. التفاصيل في [دليل المساعد](src/eya/pilot/README.md).

## المشروع مبني على إيه؟

إيا من تطوير [خالد زكي](https://github.com/KhaledZaki1919)، ومبني على المشروع المفتوح [Freefall](https://github.com/walidboulanouar/freefall) برخصة MIT. المحرك الأساسي وبرامج ماك ولينكس جايين منه. الإضافة هنا هي مساعد ويندوز الموجود في `src/eya/pilot`، مع دعم العربي والنداء بالاسم والنوت والتشغيل باشتراك ChatGPT.

</div>

---

## In English

Eya is a Windows assistant. Say or type what you want in Arabic (Egyptian or Saudi) or English; it looks at the screen, uses the mouse and keyboard, and looks again before it says it is done.

- **Acts:** opens apps, searches, types, clicks and scrolls.
- **Answers as a note:** the answer to a question stays on the screen until you close it.
- **Hears one request, then only its name,** so talk in the room does not disturb it.
- **Runs on** a ChatGPT plan (Plus or higher, through Codex) or an OpenAI API key.
- **Asks first** before sending, deleting and paying, and stops when you use the mouse or keyboard. It can be wrong, and some buttons cannot be recognised: see [Safety](src/eya/pilot/README.md#safety).

Setup is above; the full guide is [src/eya/pilot/README.md](src/eya/pilot/README.md).

| Folder | What is in it |
|---|---|
| `src/eya/pilot` | The Windows assistant: window, voice, hands and eyes |
| `src/eya` | The engine: planning, safety gate, model providers, command line |
| `app`, `clients` | macOS (Swift) and Windows/Linux (Rust) clients from Freefall; not built since the name change |
| `tests` | Python tests |
| `docs/ENGINE.md` | The engine, live mode, MCP and the other clients, including [Voice that stays on your Mac](docs/ENGINE.md#voice-that-stays-on-your-mac) and [Live mode](docs/ENGINE.md#live-mode-preview) |

## Credits and license

Developed by [Khaled Zaki](https://github.com/KhaledZaki1919), based on [Freefall](https://github.com/walidboulanouar/freefall) by its contributors. [MIT](LICENSE).
