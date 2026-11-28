# -*- coding: utf-8 -*-
"""
Lokala datainsamlare (CollectorProtocol) utan tunga beroenden.

Innehåller:
  1. WindowsActiveWindowCollector — läser aktivt Windows-fönster och processnamn direkt via
     Win32 ctypes (user32/kernel32/psapi) med dwell-time debounce (filtrerar alt-tab-flimmer)
     och automatisk detektering av inkognito/privatfönster.
  2. GitWorkspaceCollector — följer klonade/ändrade lokala git-repon i en vald arbetsmapp.
"""

from __future__ import annotations

import ctypes
import os
import platform
import re
import subprocess
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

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


def _get_windows_foreground() -> Optional[Tuple[str, str]]:
    """Returnera (process_name, window_title) på Windows 10/11 via ctypes, eller None på andra OS."""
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
        proc_name = "unknown.exe"

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
        if handle:
            try:
                exe_buf = ctypes.create_unicode_buffer(512)
                if psapi.GetModuleBaseNameW(handle, None, exe_buf, 512):
                    proc_name = exe_buf.value.lower()
                else:
                    size = ctypes.c_ulong(512)
                    if kernel32.QueryFullProcessImageNameW(handle, 0, exe_buf, ctypes.byref(size)):
                        proc_name = Path(exe_buf.value).name.lower()
            finally:
                kernel32.CloseHandle(handle)

        return proc_name, title
    except Exception:
        return None


class WindowsActiveWindowCollector:
    """
    Läser aktivt fönster på Windows med deterministisk dwell-time debounce.
    Sänder bara en händelse när användaren faktiskt stannat i fönstret i minst ``min_dwell_seconds``.
    """

    def __init__(
        self,
        session_id: str = "desktop_session",
        min_dwell_seconds: float = 1.5,
        snapshot_provider: Optional[callable] = None,
    ) -> None:
        self.name = "windows_active_window"
        self.session_id = session_id
        self.min_dwell_seconds = min_dwell_seconds
        self._provider = snapshot_provider or _get_windows_foreground
        self._pending: Optional[Tuple[str, str, float]] = None
        self._last_emitted: Optional[Tuple[str, str]] = None

    def poll(self) -> List[RawContextEvent]:
        snap = self._provider()
        if not snap:
            return []
        proc_name, title = snap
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
        if app_name == "chrome" and CANARY_RE.search(title):
            app_name = "chrome_canary"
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


class GitWorkspaceCollector:
    """
    Bevakar en projektmapp efter nyklonade git-repon och branch-/HEAD-byten.
    """

    def __init__(self, root_dir: str | Path, session_id: str = "desktop_session") -> None:
        self.name = "git_workspace"
        self.root_dir = Path(root_dir)
        self.session_id = session_id
        self._seen_repos: Dict[str, str] = {}

    def poll(self) -> List[RawContextEvent]:
        if not self.root_dir.exists():
            return []
        events: List[RawContextEvent] = []
        for child in sorted(self.root_dir.iterdir()):
            git_dir = child / ".git"
            if not (child.is_dir() and git_dir.exists()):
                continue
            head_file = git_dir / "HEAD"
            head_state = head_file.read_text(encoding="utf-8", errors="ignore").strip() if head_file.exists() else ""
            repo_key = str(child.resolve())

            if repo_key not in self._seen_repos:
                self._seen_repos[repo_key] = head_state
                remote = self._read_origin_url(child)
                events.append(
                    RawContextEvent(
                        timestamp=utc_now(),
                        session_id=self.session_id,
                        source_type=ContextSourceType.IDE,
                        kind=EventKind.REPO_CLONE,
                        app_name="git_watcher",
                        workspace=child.name,
                        url=remote,
                        content=f"Lokalt repo registrerat i arbetsyta: {child.name} ({remote or repo_key})",
                        metadata={"head": head_state, "path": repo_key},
                    )
                )
            elif self._seen_repos[repo_key] != head_state:
                self._seen_repos[repo_key] = head_state
                events.append(
                    RawContextEvent(
                        timestamp=utc_now(),
                        session_id=self.session_id,
                        source_type=ContextSourceType.IDE,
                        kind=EventKind.CODE_CONTEXT,
                        app_name="git_watcher",
                        workspace=child.name,
                        content=f"Git HEAD ändrad i {child.name}: {head_state}",
                        metadata={"head": head_state},
                    )
                )
        return events

    @staticmethod
    def _read_origin_url(repo_path: Path) -> Optional[str]:
        try:
            out = subprocess.check_output(
                ["git", "-C", str(repo_path), "remote", "get-url", "origin"],
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=2,
            ).strip()
            if out.startswith("git@github.com:"):
                out = "https://github.com/" + out.split(":", 1)[1]
            if out.endswith(".git"):
                out = out[:-4]
            return out or None
        except Exception:
            return None
