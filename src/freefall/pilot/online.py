"""Fast hearing and natural voices through Microsoft Edge, already on Windows.

A hidden Edge window shows one page that this module serves on 127.0.0.1. The
page uses the browser's own speech features: recognition as you speak, and the
"Natural" voices (Zariyah and Hamed for Saudi Arabic). Edge does both online,
so while it listens the microphone goes to Microsoft, and so do the replies it
reads. Settings says so, and has on-device choices for both.

Edge gets a profile of its own. It may use the microphone without its prompt
(the user agreed in Settings), and only this page, at a secret address, is ever
opened in it. It listens only between `listen` and `stop`."""

from __future__ import annotations

import http.server
import json
import os
import queue
import secrets
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable

VOICES = {"zariyah": "ar-SA", "hamed": "ar-SA", "salma": "ar-EG", "shakir": "ar-EG"}
# Edge writes the names in the language of Windows.
LOCAL = {"zariyah": "زارية", "hamed": "حامد", "salma": "سلمى", "shakir": "شاكر"}
FATAL = {"not-allowed", "service-not-allowed", "audio-capture", "language-not-supported", "network"}

PAGE = """<!doctype html><meta charset="utf-8"><title>Freefall Voice</title><script>
const key=location.pathname.slice(1), post=x=>fetch('/'+key,{method:'POST',body:JSON.stringify(x)}).catch(()=>{});
let want=false, lang='ar-EG', over=false, rec=null, talking=0, turn=0, fails=0;
function stopRec(){ if(rec){const r=rec; rec=null; r.onresult=r.onend=r.onerror=null; try{r.abort()}catch(e){}} }
function startRec(){
  if(!want||rec||(talking&&!over)) return;
  const r=rec=new webkitSpeechRecognition(); r.lang=lang; r.continuous=true; r.interimResults=true;
  let taken={}, timer=0;
  const words=s=>s.trim().split(/\\s+/).filter(Boolean);
  const take=(i,s)=>{const w=words(s), n=taken[i]||0; if(w.length>n){taken[i]=w.length; post({k:'final',text:w.slice(n).join(' ')})}};
  r.onspeechstart=()=>post({k:'speech'});
  r.onresult=e=>{ fails=0; clearTimeout(timer);
    for(let i=e.resultIndex;i<e.results.length;i++){ const s=e.results[i][0].transcript;
      if(e.results[i].isFinal) take(i,s);
      else { const rest=words(s).slice(taken[i]||0).join(' ');
        if(rest) post({k:'interim',text:rest}); timer=setTimeout(()=>{if(rec===r) take(i,s)},1400); } } };
  r.onerror=e=>{ if(e.error!=='no-speech'&&e.error!=='aborted'){fails++; if(e.error!=='network'||fails>2){want=false; post({k:'error',why:e.error})}} };
  r.onend=()=>{ if(rec===r) rec=null; setTimeout(startRec, 150+fails*400) };
  try{ r.start() }catch(e){ rec=null; setTimeout(startRec,400) }
}
function say(c){
  const v=speechSynthesis.getVoices().filter(v=>v.lang===c.lang), pick=v.find(v=>c.names.some(n=>v.name.includes(n)))||v[0];
  if(!pick){ post({k:'novoice',id:c.id}); return }
  const u=new SpeechSynthesisUtterance(c.text), mine=turn; u.voice=pick; u.lang=c.lang; u.rate=1.08;
  talking++; if(!over) stopRec();
  let over1=false; const end=()=>{ if(over1) return; over1=true; if(mine===turn) talking=Math.max(0,talking-1);
    post({k:'said',id:c.id}); if(!talking) setTimeout(startRec,150) };
  u.onend=end; u.onerror=end; speechSynthesis.speak(u);
}
const src=new EventSource('/'+key+'/commands'); let lost=0;
src.onopen=()=>{ lost=0; speechSynthesis.getVoices(); post({k:'ready'}) };
src.onerror=()=>{ if(++lost>5) window.close() };
src.onmessage=m=>{ const c=JSON.parse(m.data);
  if(c.op==='listen'){ lang=c.lang; over=c.over; want=true; fails=0; stopRec(); startRec() }
  if(c.op==='stop'){ want=false; stopRec() }
  if(c.op==='say') say(c);
  if(c.op==='hush'){ turn++; talking=0; speechSynthesis.cancel(); setTimeout(startRec,150) }
};
</script>"""


def edge_path() -> str | None:
    for root in ("PROGRAMFILES(X86)", "PROGRAMFILES", "LOCALAPPDATA"):
        p = Path(os.environ.get(root, "")) / "Microsoft" / "Edge" / "Application" / "msedge.exe"
        if p.is_absolute() and p.is_file():
            return str(p)
    return None


def kill_with_us(process: subprocess.Popen):
    """Tie Edge to this process: if Freefall dies, Windows closes Edge too."""
    import win32job

    job = win32job.CreateJobObject(None, "")
    info = win32job.QueryInformationJobObject(job, win32job.JobObjectExtendedLimitInformation)
    info["BasicLimitInformation"]["LimitFlags"] = win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    win32job.SetInformationJobObject(job, win32job.JobObjectExtendedLimitInformation, info)
    win32job.AssignProcessToJobObject(job, int(process._handle))
    return job


class Online:
    """The page's other end. `on_event(dict)` is called on a server thread."""

    def __init__(self, launch: bool = True, silent: bool = False):
        self.silent = silent  # Edge listens and can make no sound
        self.on_event: Callable[[dict], None] = lambda e: None
        self.key = secrets.token_urlsafe(24)
        self.q: queue.Queue = queue.Queue()
        self.pending: dict[int, float] = {}  # replies being read: id -> give up at
        self.n = 0
        self.ready = threading.Event()
        self.closed = False
        self.job = self.process = None
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _mine(self, path: str) -> bool:
                host = f"127.0.0.1:{outer.server.server_port}"
                ok = secrets.compare_digest(self.path.encode(), path.encode()) and self.headers.get("Host") == host
                if not ok:
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                return ok

            def do_GET(self):
                if self.path.endswith("/commands"):
                    if self._mine(f"/{outer.key}/commands"):
                        outer._stream(self)
                elif self._mine(f"/{outer.key}"):
                    body = PAGE.encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

            def do_POST(self):
                if self._mine(f"/{outer.key}"):
                    body = self.rfile.read(min(20_000, int(self.headers.get("Content-Length") or 0)))
                    self.send_response(204)
                    self.end_headers()
                    try:
                        event = json.loads(body)
                    except ValueError:
                        return
                    if isinstance(event, dict):
                        outer._event(event)

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, name="pilot-online", daemon=True).start()
        if launch:
            self._launch()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_port}/{self.key}"

    def _launch(self) -> None:
        edge = edge_path()
        if edge is None:
            raise OSError("Microsoft Edge was not found")
        profile = Path.home() / ".freefall" / "edge-voice"
        profile.mkdir(parents=True, exist_ok=True)
        self.process = subprocess.Popen(
            [
                edge,
                "--headless=new",
                f"--app={self.url}",
                f"--user-data-dir={profile}",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-extensions",
                "--autoplay-policy=no-user-gesture-required",
                "--use-fake-ui-for-media-stream",  # answers this page's microphone prompt with yes
                *(["--mute-audio"] if self.silent else []),
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            self.job = kill_with_us(self.process)
        except Exception:
            pass  # close() still ends it

    def _stream(self, h) -> None:
        h.send_response(200)
        h.send_header("Content-Type", "text/event-stream")
        h.send_header("Cache-Control", "no-store")
        h.end_headers()
        try:
            while not self.closed:
                try:
                    data = "data: " + json.dumps(self.q.get(timeout=5)) + "\n\n"
                except queue.Empty:
                    data = ": still here\n\n"
                h.wfile.write(data.encode())
                h.wfile.flush()
        except OSError:
            pass
        h.close_connection = True

    def _event(self, e: dict) -> None:
        kind = e.get("k")
        if kind == "ready":
            self.ready.set()
        elif kind in ("said", "novoice"):
            self.pending.pop(e.get("id"), None)
        self.on_event(e)

    @property
    def alive(self) -> bool:
        return not self.closed and self.process is not None and self.process.poll() is None

    def listen(self, lang: str, over: bool) -> None:
        self.q.put({"op": "listen", "lang": lang, "over": over})

    def stop(self) -> None:
        self.q.put({"op": "stop"})

    def say(self, text: str, voice: str) -> None:
        self.n += 1
        self.pending[self.n] = time.monotonic() + 6 + len(text) / 8
        names = [voice.title(), LOCAL[voice]]
        self.q.put({"op": "say", "id": self.n, "text": text[:600], "lang": VOICES[voice], "names": names})

    def hush(self) -> None:
        self.pending.clear()
        self.q.put({"op": "hush"})

    @property
    def busy(self) -> bool:
        now = time.monotonic()
        return any(end > now for end in list(self.pending.values()))

    def close(self) -> None:
        self.closed = True
        self.job = None  # closing the job ends every Edge process in it
        if self.process is not None and self.process.poll() is None:
            subprocess.run(
                ["taskkill", "/PID", str(self.process.pid), "/T", "/F"],
                capture_output=True,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        threading.Thread(target=self.server.shutdown, daemon=True).start()


class OnlineVoice:
    """The same calls as talk.Voice, read by Edge."""

    def __init__(self, online: Online, voice: str):
        self.online, self.voice = online, voice

    def say(self, text: str) -> None:
        self.online.say(text, self.voice)

    def hush(self) -> None:
        self.online.hush()

    def close(self) -> None:
        self.online.hush()

    @property
    def busy(self) -> bool:
        return self.online.busy
