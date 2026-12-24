# Freefall Voice (Windows)

Say or type what you want, and it does it with the mouse and keyboard, then looks
at the result. It makes no sound: replies are a few words on the bar. It runs on either:

- **a ChatGPT plan** (Plus or higher), through the Codex app signed in on this
  computer. No key; it counts towards your plan's limits. Simple requests (open,
  search, type, scroll, press, click a named button) run at once without a model
  (`quick.py`); others take several seconds. Speech goes through Microsoft Edge
  (`online.py`): fast recognition and natural Saudi or Egyptian voices, both
  online at Microsoft. Settings can keep both on this computer instead: slower
  recognition and a Windows voice.
- **an OpenAI API key**, with the Realtime API: an instant spoken conversation,
  billed by use.

## Setup

```
py -3.12 -m venv .venv
.venv\Scripts\pip install -e ".[pilot,local-stt]"
```

Then double-click `freefall-voice.cmd`. In Settings, read and accept what is
sent, choose what it runs on, and save. For the plan: install Codex from the
Microsoft Store and sign in with ChatGPT. For the key: paste one from
platform.openai.com; a ChatGPT plan does not include API credit.

A clear request runs at once, without "shall I?". It asks only when something is
missing, or before sending, deleting, paying and the like (Safety). "Write hello in
Notepad" opens Notepad and writes "hello"; "write me a poem" is composed by the
model. Put text in quotes to have exactly that typed.

Ask a question and the answer appears as a note at the corner of the screen. It stays
until you close it or the next answer replaces it; drag it, select from it or copy
it. It is left out of the pictures the model gets.

With a plan, it hears **one request, then only its name**: talk around it while it
works does nothing. Say the name (alone, or with the next request, "stop" or "yes"
in the same breath), or press the microphone button. For that the sound is still
read for the name on this computer; Edge stops, and nothing is sent or kept. A
pause of about a second and a half ends a request. Settings can turn this off.

You can speak or type, or only type. Spoken replies are off; Settings > How you
talk can turn them on.

The Windows reply voice needs an Arabic voice for Arabic: Windows Settings > Time
& language > Speech > Add voices > Arabic (Saudi Arabia).

Calling it by name needs one 250 MB download: **Download speech model** in
Settings. Speech is recognised on this computer until the name is heard; the
answer comes about three seconds after you start to speak.

## Use

| | |
|---|---|
| Start or end | Ctrl+Alt+Space, or the microphone button |
| Call it | say its name (Settings, default «نورة»), alone or with the request: «نورة، افتحي كروم» |
| Stop the work | say the name and "stop": «نورة، وقف», or press the Stop button |
| Take over | move the mouse, click or type while it acts; say «كمّل» or a new request to go on |
| End at once | Esc twice |
| Line up requests (plan) | «وبعد كده …» or "after that …" while it works; after a stop they wait for «كمّل» |
| Go on with a stopped request (plan) | «كمّل» or "continue", also after a restart |
| See or delete requests (plan) | «مهامي» / «امسح المهام», "my tasks" / "clear tasks" |
| Look at another screen (plan) | «الشاشة التانية», «شاشة 1», "other screen" |
| Clear drawings | Esc |

Modes: full control, dry run (shows, does nothing), guide (points and draws only).

## Safety

- The brain's safety gate is unchanged. Before input goes out this client also
  reads the control under the pointer: Send, Delete and similar ask first. No
  answer means no.
- A spoken "yes" confirms ordinary steps. Payments, passwords and signatures
  need a click. Anyone near the microphone can say "yes"; turn this off in Settings.
- The API key is kept in Windows Credential Manager, not in a file, the
  environment or a log.
- During a session one whole display goes to OpenAI: the one with the app in
  front, or the one asked for. The microphone goes to OpenAI with a key, and to
  Microsoft (or nowhere, by choice) with a plan.
  Windows of known password managers are blacked out; passwords shown in a
  browser are not.
- With a plan, Codex runs without its shell, web, apps and MCP servers, and only
  from a file that no other user can replace. Its sign-in is never read. The
  safety gate then judges by its offline rules instead of a model.
- The spending limit is an estimate and counts the realtime model only, not the
  helper model (`helper_model` in `~/.freefall/pilot.json`).

- Requests that are not finished are kept in `~/.freefall/voice-tasks.sqlite`:
  the request and the kinds of steps done, never typed text or keys. They are
  deleted when finished or cleared.

## How a request runs

Look at the screen, plan a few steps, run them, look again, and only then say it
is done. With a plan, `done` in a reply that also acts is ignored: the model has to
write it after a new picture. Instant requests follow the same rule. A change on
screen is not taken as success, so the model looks at every result; an app that
was not found is reported and then handed to the model. The model's look is the
only judge: with a plan nothing else checks it, and it can be wrong.

Text after a click waits until the field in focus is known, and is dropped when
the click did not run or the opened app did not come to the front. Your click or
key while it acts stops the work; while it thinks, it lets go of held keys and
looks again. After typing, this client reads the field itself, where Windows lets
it: text that did not arrive, or keys that another program swallows, are reported
and never called done. `inspect` reads a part of the screen at full resolution.
Marks are drawn on a separate layer over the screen they belong to, which clicks
pass through and captures leave out.

A click on a control that cannot be read, or on a button with no name (an
automation id is not one), asks first and needs a real click. An icon or text
inside a button counts as that button.

**Not every such target is protected.** An app that draws its own buttons may
report only the area around them, with no name or with the name of the area
("Chat", "canvas", the page title). That looks the same here as a map, a game or
empty page, so the name of an area is not trusted. Such a click asks when the request itself speaks of sending, deleting,
ordering or paying (the brain's word lists, plus Egyptian and Gulf words in
`words.py`), or right after typing in a chat or mail app. Otherwise it runs, and
only the model has judged what is drawn there: "press the blue button" on a
drawn Pay button is not caught. Asking about every plain area would stop work in
canvases, maps and remote desktops at each click. A list item, tab or text with
an ordinary name is taken at its word, so opening the chat "Ahmed" does not ask,
and neither does a button drawn inside that item without being reported. Word lists also miss words,
and sometimes ask when nothing is at stake.

## Limits

One screen is seen at a time. Apps running as administrator ignore its input. With
spoken replies and speakers, the microphone is closed while it talks aloud; use headphones to talk
over it.
