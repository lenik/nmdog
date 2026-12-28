#!/usr/bin/env python3
# Copyright (C) 2026 Lenik <nmdog@bodz.net>
# SPDX-License-Identifier: AGPL-3.0-or-later

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

from nmdog_core import NmdogError, _, fmt_duration, write_file_atomic

ALL = ".all"


@dataclass
class Pause:
    scope: str
    until: Optional[float] = None
    reason: str = ""

    def remaining(self, now: float) -> Optional[float]:
        return None if self.until is None else max(0.0, self.until - now)

    def describe(self, now: Optional[float] = None) -> str:
        now = time.time() if now is None else now
        if self.until is None:
            text = _("paused until resumed")
        else:
            when = datetime.fromtimestamp(self.until).strftime("%Y-%m-%d %H:%M:%S")
            left = fmt_duration(round(self.remaining(now)))
            text = _("paused until {when} ({left} left)").format(when=when, left=left)
        if self.reason:
            text += f": {self.reason}"
        return text


class PauseStore:
    def __init__(self, rundir: Optional[str] = None, clock: Callable[[], float] = time.time):
        self.dir = Path(os.environ.get("NMDOG_RUNDIR") or rundir or "/run/nmdog") / "pause"
        self.clock = clock

    def _path(self, scope: str) -> Path:
        return self.dir / f"{scope}.json"

    def set(self, scope: str, duration: Optional[float] = None, reason: str = "") -> Pause:
        until = None if not duration else self.clock() + duration
        pause = Pause(scope, until, reason)
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            write_file_atomic(str(self._path(scope)),
                              json.dumps({"until": until, "reason": reason}, ensure_ascii=False) + "\n")
        except OSError as e:
            raise NmdogError(str(e))
        return pause

    def clear(self, scope: str) -> bool:
        try:
            self._path(scope).unlink()
            return True
        except FileNotFoundError:
            return False
        except OSError as e:
            raise NmdogError(str(e))

    def scopes(self) -> list[str]:
        if not self.dir.is_dir():
            return []
        return sorted(p.name[:-5] for p in self.dir.glob("*.json"))

    def get(self, scope: str) -> Optional[Pause]:
        path = self._path(scope)
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            return None
        try:
            data = json.loads(text) if text.strip() else {}
            until = data.get("until")
            until = None if until is None else float(until)
            reason = str(data.get("reason") or "")
        except (ValueError, TypeError, AttributeError):
            # A hand-made pause file still pauses.
            until, reason = None, ""
        if until is not None and until <= self.clock():
            try:
                path.unlink()
            except OSError:
                pass
            return None
        return Pause(scope, until, reason)

    def active(self, scope: Optional[str] = None) -> Optional[Pause]:
        own = self.get(scope) if scope else None
        return own or self.get(ALL)
