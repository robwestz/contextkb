# -*- coding: utf-8 -*-
"""
Lokala datainsamlare (CollectorProtocol) utan tunga beroenden.

Innehåller:
  1. WindowsActiveWindowCollector — läser aktivt Windows-fönster och processnamn direkt via
     Win32 ctypes (user32/kernel32/psapi) med dwell-time debounce (filtrerar alt-tab-flimmer)
     och automatisk detektering av inkognito/privatfönster.
  2. GitWorkspaceCollector — följer klonade/ändrade lokala git-repon i en vald arbetsmapp, med
     minne mellan starter så att ett repo bara rapporteras när något faktiskt har hänt.

Insamlare anger ingen session; motorn delar in händelserna i arbetspass.
"""

from __future__ import annotations

import ctypes
import fnmatch
import hashlib
import os
import platform
import re
import subprocess
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from .models import ContextSourceType, EventKind, RawContextEvent, utc_now


PROCESS_SOURCE_MAP: Dict[str, Tuple[str, ContextSourceType]] = {
    "chrome.exe": ("chrome", ContextSourceType.BROWSER),
    "msedge.exe": ("edge", ContextSourceType.BROWSER),
    "firefox.exe": ("firefox", ContextSourceType.BROWSER),
    "brave.exe": ("brave", ContextSourceType.BROWSER),
    "code.exe": ("vscode", ContextSourceType.IDE),
    "cursor.exe": ("cursor", ContextSourceType.IDE),
    "windsurf.exe": ("windsurf", ContextSourceType.IDE),
    "sublime_text.exe": ("sublime_text", ContextSourceType.IDE),
    "pycharm64.exe": ("pycharm", ContextSourceType.IDE),
    "windowsterminal.exe": ("windows_terminal", ContextSourceType.TERMINAL),
    "powershell.exe": ("powershell", ContextSourceType.TERMINAL),
    "pwsh.exe": ("powershell", ContextSourceType.TERMINAL),
    "mintty.exe": ("git_bash", ContextSourceType.TERMINAL),
    "cmd.exe": ("cmd", ContextSourceType.TERMINAL),
}

INCOGNITO_TITLE_RE = re.compile(r"\b(incognito|inkognito|inprivate|private\s+browsing)\b", re.IGNORECASE)
CANARY_RE = re.compile(r"chrome[\s_-]*canary", re.IGNORECASE)


def _get_windows_foreground() -> Optional[Tuple[str, str, str]]:
    """Returnera (processnamn, fönstertitel, programmets sökväg) på Windows via ctypes, eller None på andra OS."""
    if platform.system() != "Windows":
        return None
    try:
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        psapi = ctypes.windll.psapi

        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return None

        length = user32.GetWindowTextLengthW(hwnd)
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        title = buf.value.strip()

        pid = ctypes.c_ulong()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        proc_name, exe_path = "unknown.exe", ""

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
        if handle:
            try:
                exe_buf = ctypes.create_unicode_buffer(1024)
                size = ctypes.c_ulong(1024)
                if kernel32.QueryFullProcessImageNameW(handle, 0, exe_buf, ctypes.byref(size)):
                    exe_path = exe_buf.value
                    proc_name = Path(exe_path).name.lower()
                elif psapi.GetModuleBaseNameW(handle, None, exe_buf, 1024):
                    proc_name = exe_buf.value.lower()
            finally:
                kernel32.CloseHandle(handle)

        return proc_name, title, exe_path
    except Exception:
        return None


class WindowsActiveWindowCollector:
    """
    Läser aktivt fönster på Windows med deterministisk dwell-time debounce.
    Sänder bara en händelse när användaren faktiskt stannat i fönstret i minst ``min_dwell_seconds``.
    """

    def __init__(
        self,
        session_id: str = "auto",
        min_dwell_seconds: float = 1.5,
        snapshot_provider: Optional[callable] = None,
        browser_reported: Optional[Callable[[], bool]] = None,
    ) -> None:
        self.name = "windows_active_window"
        self.session_id = session_id
        self.min_dwell_seconds = min_dwell_seconds
        self._provider = snapshot_provider or _get_windows_foreground
        # Sant när webbläsartillägget just rapporterat samma aktivitet. Då tiger insamlaren om webbläsaren.
        self._browser_reported = browser_reported or (lambda: False)
        self._pending: Optional[Tuple[str, str, float]] = None
        self._last_emitted: Optional[Tuple[str, str]] = None

    def poll(self) -> List[RawContextEvent]:
        snap = self._provider()
        if not snap:
            return []
        proc_name, title = snap[0], snap[1]
        exe_path = snap[2] if len(snap) > 2 else ""
        now = time.monotonic()

        if self._last_emitted == (proc_name, title):
            self._pending = None
            return []

        if self._pending is None or self._pending[:2] != (proc_name, title):
            self._pending = (proc_name, title, now)
            return []

        if (now - self._pending[2]) < self.min_dwell_seconds:
            return []

        self._last_emitted = (proc_name, title)
        self._pending = None

        app_name, source_type = PROCESS_SOURCE_MAP.get(
            proc_name.lower(), (proc_name.replace(".exe", "").lower(), ContextSourceType.SYSTEM)
        )
        # Canary känns igen på var programmet ligger ("Chrome SxS"); titeln är bara en reserv.
        if app_name == "chrome" and ("chrome sxs" in exe_path.lower() or CANARY_RE.search(title)):
            app_name = "chrome_canary"
        if source_type == ContextSourceType.BROWSER and self._browser_reported():
            return []
        is_incognito = bool(INCOGNITO_TITLE_RE.search(title))

        return [
            RawContextEvent(
                timestamp=utc_now(),
                session_id=self.session_id,
                source_type=source_type,
                kind=EventKind.APP_SWITCH,
                app_name=app_name,
                window_title=title,
                is_incognito=is_incognito,
                content=f"Aktivt fönster: {title or app_name}",
                metadata={"process": proc_name},
            )
        ]


def _digest(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()


def normalize_git_url(url: str) -> Optional[str]:
    """git@värd:ägare/repo.git och https med inloggning blir https://värd/ägare/repo."""
    url = url.strip()
    match = re.match(r"^(?:ssh://)?git@([^:/]+)[:/](.+)$", url)
    if match:
        url = f"https://{match.group(1)}/{match.group(2)}"
    url = re.sub(r"^(https?://)[^/@]+@", r"\1", url)
    if url.endswith(".git"):
        url = url[:-4]
    return url.rstrip("/") or None


class GitWorkspaceCollector:
    """
    Bevakar en projektmapp (mappen själv och dess undermappar) efter git-repon.

    Rapporterar bara det som faktiskt hänt:
      - ``repo_clone`` när ett repo dyker upp och dess ``.git`` är nyskapad (högst ``fresh_clone_seconds`` gammal),
      - ``code_context`` när ett sedan tidigare befintligt repo ses första gången, vid ny commit och vid grenbyte.

    Minnet mellan starter (``memory``) lagras genom motorn som kontrollsummor av sökväg, gren och
    commit. Det sparas först när motorn tagit emot händelserna (``acknowledge``).
    """

    def __init__(
        self,
        root_dir: str | Path,
        session_id: str = "auto",
        memory: Optional[object] = None,
        fresh_clone_seconds: float = 900.0,
    ) -> None:
        self.name = "git_workspace"
        self.root_dir = Path(root_dir)
        self.session_id = session_id
        self.fresh_clone_seconds = fresh_clone_seconds
        self._memory = memory
        self._seen: Dict[str, str] = {}
        self._pending: Dict[str, str] = {}

    def _known_state(self, key: str) -> Optional[str]:
        if key in self._pending:
            return self._pending[key]
        if key not in self._seen and self._memory is not None:
            stored = self._memory.get(key)
            if stored is not None:
                self._seen[key] = stored
        return self._seen.get(key)

    def acknowledge(self) -> None:
        """Spara att de senast rapporterade repolägena är mottagna."""
        if not self._pending:
            return
        if self._memory is not None:
            self._memory.set_many(dict(self._pending))
        self._seen.update(self._pending)
        self._pending = {}

    def _repos(self) -> List[Path]:
        candidates = [self.root_dir] + sorted(p for p in self.root_dir.iterdir() if p.is_dir())
        return [p for p in candidates if (p / ".git").exists()]

    def poll(self) -> List[RawContextEvent]:
        if not self.root_dir.exists():
            return []
        events: List[RawContextEvent] = []
        for repo in self._repos():
            git_dir = self._git_dir(repo)
            if git_dir is None:
                continue
            branch, commit = self._head(git_dir)
            key = _digest(str(repo.resolve()))
            state = f"{_digest(branch)}:{_digest(commit)}"
            known = self._known_state(key)
            if known == state:
                continue

            name = repo.name
            remote = self._origin_url(git_dir)
            where = remote or str(repo.resolve())
            if known is None:
                fresh = (time.time() - git_dir.stat().st_ctime) <= self.fresh_clone_seconds
                kind = EventKind.REPO_CLONE if fresh else EventKind.CODE_CONTEXT
                content = (
                    f"Klonade {name} ({where}), gren {branch}"
                    if fresh
                    else f"Lokalt repo {name} finns i arbetsytan ({where}), gren {branch}"
                )
            else:
                kind = EventKind.CODE_CONTEXT
                if known.split(":", 1)[0] != _digest(branch):
                    content = f"Bytte till gren {branch} i {name}"
                else:
                    subject = self._commit_subject(repo)
                    content = f"Ny commit i {name} på gren {branch}: {subject} ({commit[:7]})" if subject else (
                        f"Ny commit i {name} på gren {branch} ({commit[:7]})"
                    )
            self._pending[key] = state
            events.append(
                RawContextEvent(
                    timestamp=utc_now(),
                    session_id=self.session_id,
                    source_type=ContextSourceType.IDE,
                    kind=kind,
                    app_name="git_watcher",
                    workspace=name,
                    url=remote,
                    content=content,
                    metadata={"path": str(repo.resolve()), "branch": branch, "commit": commit[:12]},
                )
            )
        return events

    @staticmethod
    def _git_dir(repo: Path) -> Optional[Path]:
        """``.git`` är en mapp, eller i en worktree en fil som pekar på den."""
        git = repo / ".git"
        if git.is_dir():
            return git
        try:
            text = git.read_text(encoding="utf-8", errors="ignore").strip()
        except OSError:
            return None
        if text.startswith("gitdir:"):
            target = Path(text[7:].strip())
            target = target if target.is_absolute() else (repo / target)
            return target if target.is_dir() else None
        return None

    @staticmethod
    def _head(git_dir: Path) -> Tuple[str, str]:
        """(gren, commit) utan att starta git. Fristående HEAD ger grenen "(fristående)"."""
        try:
            head = (git_dir / "HEAD").read_text(encoding="utf-8", errors="ignore").strip()
        except OSError:
            return "(okänd)", ""
        if not head.startswith("ref:"):
            return "(fristående)", head
        ref = head[4:].strip()
        branch = ref[len("refs/heads/"):] if ref.startswith("refs/heads/") else ref
        ref_file = git_dir / ref
        if ref_file.is_file():
            return branch, ref_file.read_text(encoding="utf-8", errors="ignore").strip()
        packed = git_dir / "packed-refs"
        if packed.is_file():
            for line in packed.read_text(encoding="utf-8", errors="ignore").splitlines():
                parts = line.split(" ", 1)
                if len(parts) == 2 and parts[1].strip() == ref:
                    return branch, parts[0].strip()
        return branch, ""

    @staticmethod
    def _origin_url(git_dir: Path) -> Optional[str]:
        try:
            config = (git_dir / "config").read_text(encoding="utf-8", errors="ignore")
        except OSError:
            return None
        match = re.search(r'\[remote "origin"\][^\[]*?url\s*=\s*(\S+)', config)
        return normalize_git_url(match.group(1)) if match else None

    @staticmethod
    def _commit_subject(repo: Path) -> str:
        try:
            return subprocess.check_output(
                ["git", "-C", str(repo), "log", "-1", "--format=%s"],
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="ignore",
                timeout=2,
            ).strip()[:120]
        except Exception:
            return ""


DEFAULT_DOCUMENT_PATTERNS = ("*plan*.md", "handoff*.md", "agents.md", "claude.md", "*brief*.md", "*prompt*.md")
_SKIP_DIRS = frozenset({".git", "node_modules", ".venv", "venv", "dist", "build", "__pycache__", ".next", "target"})


class DocumentCollector:
    """
    Bevakar valda mappar efter planer och instruktioner som en agent ska läsa (``patterns``).

    En ny eller ändrad fil ger en ``agent_handoff`` som pekar ut filen; pipelinen granskar då filens
    innehåll och ger den en dom. En fil som redan fanns och inte rörts på länge noteras tyst första
    gången, så att en ny bevakning aldrig börjar med en flod av gamla dokument.
    """

    def __init__(
        self,
        roots: Sequence[str | Path],
        memory: Optional[object] = None,
        patterns: Sequence[str] = DEFAULT_DOCUMENT_PATTERNS,
        min_interval_seconds: float = 15.0,
        max_depth: int = 3,
        fresh_seconds: float = 3600.0,
        target_actor: str = "agent:nästa",
    ) -> None:
        self.name = "document_watcher"
        self.roots = [Path(r) for r in roots]
        self.patterns = tuple(p.lower() for p in patterns)
        self.min_interval_seconds = min_interval_seconds
        self.max_depth = max_depth
        self.fresh_seconds = fresh_seconds
        self.target_actor = target_actor
        self._memory = memory
        self._seen: Dict[str, str] = {}
        self._pending: Dict[str, str] = {}
        self._last_scan: Optional[float] = None

    def _known_state(self, key: str) -> Optional[str]:
        if key in self._pending:
            return self._pending[key]
        if key not in self._seen and self._memory is not None:
            stored = self._memory.get(key)
            if stored is not None:
                self._seen[key] = stored
        return self._seen.get(key)

    def acknowledge(self) -> None:
        if not self._pending:
            return
        if self._memory is not None:
            self._memory.set_many(dict(self._pending))
        self._seen.update(self._pending)
        self._pending = {}

    def _files(self) -> List[Path]:
        found: List[Path] = []
        for root in self.roots:
            if not root.is_dir():
                continue
            base_depth = len(root.resolve().parts)
            for current, dirs, files in os.walk(root):
                depth = len(Path(current).resolve().parts) - base_depth
                dirs[:] = sorted(d for d in dirs if d.lower() not in _SKIP_DIRS) if depth < self.max_depth else []
                for name in sorted(files):
                    if any(fnmatch.fnmatch(name.lower(), pattern) for pattern in self.patterns):
                        found.append(Path(current) / name)
        return found

    @staticmethod
    def _workspace(path: Path) -> str:
        current = path.parent
        for _ in range(8):
            if (current / ".git").exists():
                return current.name
            if current.parent == current:
                break
            current = current.parent
        return path.parent.name

    def poll(self) -> List[RawContextEvent]:
        now = time.monotonic()
        if self._last_scan is not None and (now - self._last_scan) < self.min_interval_seconds:
            return []
        self._last_scan = now
        events: List[RawContextEvent] = []
        for path in self._files():
            try:
                data = path.read_bytes()
                modified = path.stat().st_mtime
            except OSError:
                continue
            key = _digest(str(path.resolve()))
            state = hashlib.sha1(data).hexdigest()
            known = self._known_state(key)
            if known == state:
                continue
            self._pending[key] = state
            if known is None and (time.time() - modified) > self.fresh_seconds:
                continue  # fanns sedan länge: noteras, men är ingen ny överlämning
            lines = data.count(b"\n") + 1
            verb = "Ny" if known is None else "Ändrad"
            events.append(
                RawContextEvent(
                    timestamp=utc_now(),
                    session_id="auto",
                    source_type=ContextSourceType.DOCUMENT,
                    kind=EventKind.AGENT_HANDOFF,
                    app_name="document_watcher",
                    workspace=self._workspace(path),
                    actor="agent:okänd",
                    content=f"{verb} plan eller instruktion: {path.name} ({lines} rader)",
                    metadata={
                        "audit_file": str(path.resolve()),
                        "artifact_ref": str(path.resolve()),
                        "artifact_lines": lines,
                        "target_actor": self.target_actor,
                        "written_by_other_agent": True,
                    },
                )
            )
        return events
