"""Plus mode: the user's ChatGPT plan does the thinking, through Codex.

Runs the Codex program already installed and signed in on this computer, with
the lockdown of providers/chatgpt.py (no shell, web, apps or MCP servers;
read-only; one tool that hands command lines back). What that module does not
do on Windows is here: finding the program, checking that nobody but the user,
an administrator or Windows can replace it, and the environment it gets.
Sign-in stays Codex's own business: its credentials are never read."""

from __future__ import annotations

import asyncio
import os
import re
import subprocess
from pathlib import Path
from typing import AsyncIterator

from ..providers import chatgpt
from ..providers.base import Message, ProviderError

# The Store package's publisher id. Windows installs it under WindowsApps,
# which only Windows itself can write to.
STORE_FAMILY = re.compile(r"^OpenAI\.Codex_([\d.]+)_\w+__2p2nqsd0c76g0$", re.I)
PACKAGES = r"Software\Classes\Local Settings\Software\Microsoft\Windows\CurrentVersion\AppModel\Repository\Packages"
SYSTEM_SIDS = {
    "SY",
    "S-1-5-18",
    "BA",
    "OW",  # the owner's own rights; the owner is checked separately
    "S-1-3-4",
    "S-1-5-32-544",
    "S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464",  # TrustedInstaller
}
# Rights that let someone change a file or put another in its folder.
WRITES = 0x2 | 0x4 | 0x40 | 0x10000 | 0x40000 | 0x80000 | 0x10000000 | 0x40000000
RIGHTS = {"FA": 0x1F01FF, "FW": 0x120116, "GA": 0x10000000, "GW": 0x40000000, "FR": 0, "FX": 0, "GR": 0, "GX": 0}
RIGHTS |= {"DC": 0x2, "LC": 0x4, "DT": 0x40, "SD": 0x10000, "WD": 0x40000, "WO": 0x80000}
RIGHTS |= {"CC": 0, "SW": 0, "RP": 0, "WP": 0, "LO": 0, "CR": 0, "RC": 0}
ENV_KEEP = {
    "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "USERNAME",
    "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "PROGRAMFILES", "TEMP", "TMP", "NUMBER_OF_PROCESSORS",
    "PROCESSOR_ARCHITECTURE", "OS", "CODEX_HOME", "SSL_CERT_FILE", "SSL_CERT_DIR", "HTTPS_PROXY", "HTTP_PROXY",
    "NO_PROXY", "ALL_PROXY",
}  # fmt: skip


def mask(rights: str) -> int:
    """An SDDL rights field as write bits. Unknown letters count as writing."""
    if rights.lower().startswith("0x"):
        return int(rights, 16)
    return sum(RIGHTS.get(rights[i : i + 2], WRITES) & WRITES for i in range(0, len(rights), 2))


def sddl_is_safe(sddl: str, me: str) -> bool:
    """Owned by Windows, an administrator or `me`, and writable by no one else."""
    trusted = SYSTEM_SIDS | {me}
    owner = re.match(r"O:(S-[\d-]+|[A-Z]{2})", sddl)
    if owner is None or owner[1] not in trusted or "D:" not in sddl:
        return False
    dacl = sddl.split("D:", 1)[1]
    if dacl.startswith("NO_ACCESS_CONTROL"):
        return False  # no list at all: everyone may write
    for kind, flags, rights, sid in re.findall(r"\((\w+);(\w*);([^;]*);[^;]*;[^;]*;([^;)]+)", dacl):
        if kind in ("D", "OD", "XD") or "IO" in [flags[i : i + 2] for i in range(0, len(flags), 2)]:
            continue  # a denial, or a rule for new children only
        if sid not in trusted and mask(rights) & WRITES:
            return False
    return True


def safe(path: Path) -> bool:
    import win32api
    import win32con
    import win32security as ws

    try:
        token = ws.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
        me = ws.ConvertSidToStringSid(ws.GetTokenInformation(token, ws.TokenUser)[0])
        what = ws.OWNER_SECURITY_INFORMATION | ws.DACL_SECURITY_INFORMATION
        sd = ws.GetNamedSecurityInfo(str(path), ws.SE_FILE_OBJECT, what)
        return sddl_is_safe(ws.ConvertSecurityDescriptorToStringSecurityDescriptor(sd, 1, what), me)
    except Exception:
        return False  # cannot tell: not trusted


def trusted(path: str | Path) -> str | None:
    p = Path(path)
    if not p.is_absolute() or p.suffix.lower() != ".exe":
        return None
    try:
        real = p.resolve(strict=True)
    except OSError:
        return None
    return str(real) if real.is_file() and safe(real) and safe(real.parent) else None


def store_copies() -> list[Path]:
    """codex.exe inside the installed Codex desktop app, newest first."""
    import winreg

    apps = str(Path(os.environ.get("PROGRAMFILES", r"C:\Program Files")) / "WindowsApps").lower() + "\\"
    found = []
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, PACKAGES) as k:
            for i in range(winreg.QueryInfoKey(k)[0]):
                name = winreg.EnumKey(k, i)
                if not (m := STORE_FAMILY.match(name)):
                    continue
                with winreg.OpenKey(k, name) as pkg:
                    root = str(winreg.QueryValueEx(pkg, "PackageRootFolder")[0])
                if root.lower().startswith(apps) and ".." not in root:
                    version = tuple(int(x) for x in m[1].split(".") if x)
                    found.append((version, Path(root) / "app" / "resources" / "codex.exe"))
    except OSError:
        return []
    return [p for _, p in sorted(found, reverse=True)]


def find() -> str | None:
    """The Codex program to use, or None. Looks only; installs nothing."""
    home = Path.home()
    npm = Path(os.environ.get("APPDATA", home)) / "npm" / "node_modules" / "@openai"
    candidates = [*store_copies(), home / ".local" / "bin" / "codex.exe"]
    if npm.is_dir():
        candidates += sorted(npm.glob("**/codex.exe"))
    return next((t for c in candidates if (t := trusted(c))), None)


def child_env(codex: str) -> dict[str, str]:
    """What Codex needs to run and reach the network; never an API key."""
    env = {k: v for k, v in os.environ.items() if k.upper() in ENV_KEEP}
    system = os.path.join(os.environ.get("SYSTEMROOT", r"C:\Windows"), "System32")
    env["PATH"] = os.pathsep.join([os.path.dirname(codex), system])
    return env


def run(argv: list[str], timeout: float = 20) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run(
            argv,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            stdin=subprocess.DEVNULL,
            env=child_env(argv[0]),
            cwd=str(Path.home()),
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def status() -> str:
    """A TEXT key: is Codex here and signed in with a ChatGPT plan?"""
    codex = find()
    if codex is None:
        return "err_codex"
    return "plan_ok" if chatgpt.login_status(codex, run) == "chatgpt" else "err_login"


class Process(chatgpt.ProcessTransport):
    def __init__(self, argv: list[str], cwd: str | None):
        super().__init__(argv, cwd, child_env(argv[0]))

    async def start(self) -> None:
        try:
            self.proc = await asyncio.create_subprocess_exec(
                *self.argv,
                cwd=self.cwd,
                env=self.env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=32 * 1024 * 1024,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        except OSError as exc:
            raise ProviderError(f"could not start the Codex CLI ({exc.strerror or exc})") from exc
        chatgpt._LIVE_PIDS.add(self.proc.pid)
        self._err_task = asyncio.create_task(self._drain_stderr())


class PlanProvider(chatgpt.ChatGPTProvider):
    """The plan's model, with the assistant's name and dialect in its prompt."""

    _shared_argv: list[str] | None = None  # listing features takes seconds: once per run

    def __init__(self, model: str, persona: str):
        work = Path.home() / ".freefall" / "chatgpt-workdir"
        super().__init__(model, workdir=str(work), transport_factory=Process)
        self.persona = persona

    def _launch(self) -> list[str]:
        if PlanProvider._shared_argv is None or not os.path.exists(PlanProvider._shared_argv[0]):
            codex = find()
            if codex is None:
                raise ProviderError("codex_not_found")
            PlanProvider._shared_argv = chatgpt.launch_argv(codex, run)
        return PlanProvider._shared_argv

    async def _client(self):
        client = await super()._client()
        if (client.account or {}).get("type") != "chatgpt":
            # An API key signed in to Codex would bill the key, not the plan.
            raise ProviderError("codex_not_plan")
        return client

    async def stream(self, messages, **kw) -> AsyncIterator[str]:
        async for piece in super().stream([*messages, Message("system", self.persona)], **kw):
            yield piece
