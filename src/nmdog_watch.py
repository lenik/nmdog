#!/usr/bin/env python3
# Copyright (C) 2026 Lenik <nmdog@bodz.net>
# SPDX-License-Identifier: AGPL-3.0-or-later

from __future__ import annotations

import os
import socket
import subprocess
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Optional
from urllib.parse import urlsplit

from nmdog_core import (
    DEBUG,
    ERROR,
    OVERLAY_TYPES,
    WARNING,
    Connection,
    General,
    Logger,
    NetworkManager,
    NmdogError,
    Policy,
    Restorer,
    _,
    _command_env,
    fmt_duration,
    normalize_type,
    read_snapshot,
    resolve,
    restore_order,
)
from nmdog_pause import PauseStore


# ---------------------------------------------------------------------------
# Health checks
# ---------------------------------------------------------------------------

def validate_check(target: str) -> str:
    target = target.strip()
    if not target or target.startswith("-") or any(c.isspace() for c in target):
        raise ValueError(_("invalid health check: {target}").format(target=target))
    if "://" in target:
        u = urlsplit(target)
        try:
            port = u.port
        except ValueError:
            port = None
        if u.scheme != "tcp" or not u.hostname or not port:
            raise ValueError(_("invalid health check: {target}").format(target=target))
    return target


class HealthChecker:
    def __init__(self, nm: NetworkManager, log: Logger, timeout: float = 2.0):
        self.nm = nm
        self.log = log
        self.timeout = timeout
        self.missing_ping = False

    def _tcp(self, host: str, port: int, device: str) -> bool:
        try:
            infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except OSError:
            return False
        for family, kind, proto, _canon, addr in infos:
            with socket.socket(family, kind, proto) as s:
                s.settimeout(self.timeout)
                if device and hasattr(socket, "SO_BINDTODEVICE"):
                    try:
                        s.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, device.encode())
                    except OSError:
                        pass
                try:
                    s.connect(addr)
                    return True
                except OSError:
                    continue
        return False

    def check(self, targets: list, device: str) -> Optional[str]:
        """Return the first failing target, or None when all pass."""
        for target in targets:
            if target == "gateway":
                host = self.nm.gateway(device) if device else ""
                if not host:
                    self.log.debug(_("no gateway on {device}; skipping health check").format(device=device or "-"))
                    continue
                r = self.nm.ping(host, device, self.timeout)
                if r.code == 127:
                    if not self.missing_ping:
                        self.log.error(r.message)
                        self.missing_ping = True
                    return None
                ok = r.ok
            elif target.startswith("tcp://"):
                u = urlsplit(target)
                ok = self._tcp(u.hostname or "", u.port or 0, device)
            else:
                r = self.nm.ping(target, device, self.timeout)
                if r.code == 127:
                    if not self.missing_ping:
                        self.log.error(r.message)
                        self.missing_ping = True
                    return None
                ok = r.ok
            if not ok:
                return target
        return None


# ---------------------------------------------------------------------------
# nmcli monitor
# ---------------------------------------------------------------------------

class Monitor:
    """Wake the watchdog when NetworkManager reports a change."""

    def __init__(self, nmcli: str, wake: threading.Event, log: Logger):
        self.nmcli = nmcli
        self.wake = wake
        self.log = log
        self.proc: Optional[subprocess.Popen] = None
        self.thread: Optional[threading.Thread] = None
        self.closed = threading.Event()

    def start(self) -> None:
        self.thread = threading.Thread(target=self._run, name="nmdog-monitor", daemon=True)
        self.thread.start()

    def _run(self) -> None:
        while not self.closed.is_set():
            try:
                self.proc = subprocess.Popen(
                    [self.nmcli, "-c", "no", "monitor"],
                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                    env=_command_env(), encoding="utf-8", errors="replace",
                )
            except OSError as e:
                self.log.warning(_("cannot start nmcli monitor: {error}").format(error=e))
                return
            assert self.proc.stdout is not None
            for line in self.proc.stdout:
                if self.closed.is_set():
                    break
                if line.strip():
                    self.log.debug(f"nmcli monitor: {line.strip()}")
                    self.wake.set()
            self.proc.wait()
            if self.closed.wait(5):
                break

    def close(self) -> None:
        self.closed.set()
        proc = self.proc
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(3)
            except subprocess.TimeoutExpired:
                proc.kill()


# ---------------------------------------------------------------------------
# Watchdog
# ---------------------------------------------------------------------------

@dataclass
class WatchConfig:
    interval: float = 10.0
    max_tries: int = 5
    fault_threshold: int = 2
    cooldown: float = 300.0
    monitor: bool = True
    debounce: float = 2.0
    checks: list = field(default_factory=list)
    check_timeout: float = 2.0


@dataclass
class Track:
    faults: int = 0
    tries: int = 0
    activating: int = 0
    exhausted_at: Optional[float] = None
    status: str = ""
    failed: bool = False


class Watchdog:
    def __init__(self, nm: NetworkManager, conns: list[Connection], log: Logger,
                 policy: Policy, config: WatchConfig, clock: Callable[[], float] = time.monotonic,
                 pauses: Optional[PauseStore] = None, scope: Optional[str] = None):
        self.nm = nm
        self.log = log
        self.policy = policy
        self.config = config
        self.clock = clock
        self.pauses = pauses
        self.scope = scope
        self.paused = False
        self.pending = False
        self.confirm = False
        self.restorer = Restorer(nm, log, policy)
        self.health = HealthChecker(nm, log, config.check_timeout)
        self.tracks: dict[str, Track] = {}
        self.nm_track = Track()
        self.stop = threading.Event()
        self.wake = threading.Event()
        self.reload_requested = False
        self.set_connections(conns)

    def set_connections(self, conns: list[Connection]) -> None:
        for c in conns:
            for target in c.check:
                try:
                    validate_check(target)
                except ValueError as e:
                    raise NmdogError(f"{c.label}: {e}")
        self.conns = restore_order(conns)
        self.tracks = {c.key: self.tracks.get(c.key, Track()) for c in self.conns}
        owners: dict[str, str] = {}
        for c in self.conns:
            if not c.device or normalize_type(c.type) in OVERLAY_TYPES:
                continue
            if c.device in owners:
                self.log.warning(_("{a} and {b} share device {device}").format(
                    a=owners[c.device], b=c.id, device=c.device))
            owners.setdefault(c.device, c.id)

    def request_stop(self) -> None:
        self.stop.set()
        self.wake.set()

    def request_reload(self) -> None:
        self.reload_requested = True
        self.wake.set()

    def _status(self, track: Track, status: str, level: int, msg: str) -> None:
        if track.status != status:
            self.log.log(level, msg)
        else:
            self.log.debug(msg)
        track.status = status

    def _healthy(self, track: Track, label: str) -> None:
        if track.status and track.status not in ("up", "activating"):
            self.log.info(_("{conn} is back online").format(conn=label))
        track.faults = 0
        track.tries = 0
        track.failed = False
        track.activating = 0
        track.exhausted_at = None
        track.status = "up"

    def _may_try(self, track: Track, label: str) -> bool:
        cfg = self.config
        if track.exhausted_at is not None:
            if cfg.cooldown <= 0 or self.clock() - track.exhausted_at < cfg.cooldown:
                return False
            self.log.info(_("retrying {conn} after cooldown").format(conn=label))
            track.tries = 0
            track.exhausted_at = None
        if cfg.max_tries > 0 and track.tries >= cfg.max_tries:
            self._exhaust(track, label)
            return False
        return True

    def _exhaust(self, track: Track, label: str) -> None:
        track.exhausted_at = self.clock()
        if self.config.cooldown > 0:
            self.log.error(_("giving up on {conn} after {n} tries; retrying in {delay}").format(
                conn=label, n=track.tries, delay=fmt_duration(self.config.cooldown)))
        else:
            self.log.error(_("giving up on {conn} after {n} tries").format(conn=label, n=track.tries))

    def _record_failure(self, track: Track, label: str) -> None:
        track.failed = True
        if self.config.max_tries > 0 and track.tries >= self.config.max_tries:
            self._exhaust(track, label)

    def _attempt_label(self, track: Track) -> str:
        if self.config.max_tries > 0:
            return f"{track.tries}/{self.config.max_tries}"
        return str(track.tries)

    def _fault(self, track: Track, label: str) -> bool:
        """Count a failed observation; True when a recovery attempt should run."""
        track.faults += 1
        if track.faults < self.config.fault_threshold:
            self.pending = True
            return False
        if not self._may_try(track, label):
            return False
        track.tries += 1
        track.failed = False
        self.log.info(_("recovering {conn} (try {attempt})").format(conn=label, attempt=self._attempt_label(track)))
        return True

    def check_pause(self) -> bool:
        pause = self.pauses.active(self.scope) if self.pauses else None
        if pause is not None:
            if not self.paused:
                self.log.info(pause.describe(self.pauses.clock()))
                self.paused = True
                for t in [self.nm_track, *self.tracks.values()]:
                    t.faults = 0
                    t.tries = 0
                    t.exhausted_at = None
                    t.status = ""
            return True
        if self.paused:
            self.log.info(_("resumed"))
            self.paused = False
        return False

    def check_nm(self) -> Optional[General]:
        g = self.nm.general()
        label = "NetworkManager"
        if g.running and g.networking:
            self._healthy(self.nm_track, label)
            return g
        t = self.nm_track
        state = "down" if not g.running else "disabled"
        msg = _("NetworkManager is not running") if state == "down" else _("NetworkManager networking is disabled")
        self._status(t, state, WARNING, msg)
        if not self._fault(t, label):
            return None
        g = self.restorer.ensure_nm(announce=False)
        if g is None:
            self._record_failure(t, label)
            return None
        self.confirm = True
        return g

    def _checks_for(self, saved: Connection) -> list:
        return saved.check or self.config.checks

    def tick(self) -> bool:
        """Run one check cycle. Returns True when every watched connection is up."""
        confirming = self.confirm and self.config.monitor
        self.pending = False
        self.confirm = False
        if self.check_pause():
            return True
        try:
            g = self.check_nm()
            if g is None:
                return False
            current = self.nm.connections()
            devices = self.nm.devices()
        except NmdogError as e:
            self.log.error(str(e))
            return False

        all_up = True
        for saved in self.conns:
            if self.stop.is_set():
                break
            track = self.tracks[saved.key]
            cur = resolve(saved, current)
            if cur is None:
                all_up = False
                self._status(track, "missing", ERROR,
                             _("connection not found: {conn}").format(conn=saved.label))
                continue

            unhealthy = None
            if cur.up:
                targets = self._checks_for(saved)
                if targets:
                    device = cur.device or saved.device
                    if normalize_type(cur.type or saved.type) == "vpn":
                        device = ""
                    unhealthy = self.health.check(targets, device)
                if unhealthy is None:
                    self._healthy(track, saved.label)
                    self.log.debug(_("{conn} is up").format(conn=saved.label))
                    continue

            all_up = False
            if unhealthy is not None:
                track.activating = 0
                self._status(track, "unhealthy", WARNING, _("{conn}: health check {target} failed").format(
                    conn=saved.label, target=unhealthy))
            else:
                if cur.active and cur.state == "activating":
                    track.activating += 1
                    if track.activating <= max(3, self.config.fault_threshold):
                        self._status(track, "activating", DEBUG,
                                     _("{conn} is activating").format(conn=saved.label))
                        continue
                else:
                    track.activating = 0

                reason = self.restorer.blocked(saved, cur, devices, g)
                if reason == "unavailable":
                    self._status(track, reason, WARNING,
                                 _("{conn}: device is unavailable, waiting").format(conn=saved.label))
                    continue
                if reason == "busy":
                    self._status(track, reason, WARNING,
                                 _("skipping {conn}: device is in use by another connection").format(conn=saved.label))
                    continue
                self._status(track, "down", WARNING, _("{conn} is down").format(conn=saved.label))

            if confirming and track.tries and not track.failed:
                # Dropped again right after a recovery; back off for a full interval.
                track.failed = True
                continue
            if not self._fault(track, saved.label):
                continue
            ok = self.restorer.bring_up(saved, cur, devices, g)
            if not ok:
                self._record_failure(track, saved.label)
            if self.policy.dry_run:
                track.failed = True
                continue
            try:
                current = self.nm.connections()
                devices = self.nm.devices()
            except NmdogError as e:
                self.log.error(str(e))
                return False
            if ok:
                after = resolve(saved, current)
                if after is None or not (after.up or after.state == "activating"):
                    self.log.warning(_("{conn} did not stay up").format(conn=saved.label))
                    self._record_failure(track, saved.label)
                elif unhealthy is None:
                    track.failed = False
                    self.confirm = True
                else:
                    track.failed = True
        return all_up

    def _retrying(self) -> bool:
        return any(t.tries and t.exhausted_at is None for t in [self.nm_track, *self.tracks.values()])

    def _wait(self) -> None:
        cfg = self.config
        short = min(cfg.debounce, cfg.interval)
        failed = any(t.tries and t.exhausted_at is None and t.failed
                     for t in [self.nm_track, *self.tracks.values()])
        if cfg.monitor and not failed and (self.pending or self.confirm):
            # Confirm a new fault or a recovery soon instead of waiting a full interval.
            self.stop.wait(short)
            self.wake.clear()
            return
        deadline = self.clock() + cfg.interval
        # After a recovery attempt, keep retries spaced by the interval.
        listen = cfg.monitor and not self._retrying()
        while not self.stop.is_set():
            left = deadline - self.clock()
            if left <= 0:
                break
            step = min(left, 1.0) if self.pauses else left
            if self.wake.wait(step):
                self.wake.clear()
                if self.stop.is_set() or self.reload_requested:
                    break
                if listen:
                    self.stop.wait(min(short, max(0.0, deadline - self.clock())))
                    break
            if self.pauses is not None:
                now_paused = self.pauses.active(self.scope) is not None
                if now_paused != self.paused:
                    break
        self.wake.clear()

    def run(self, path: Optional[str] = None) -> int:
        stamp = _file_stamp(path) if path else None
        self.log.info(_("watching {n} connection(s) every {interval}").format(
            n=len(self.conns), interval=fmt_duration(self.config.interval)))
        monitor = Monitor(self.nm.nmcli, self.wake, self.log) if self.config.monitor else None
        if monitor:
            monitor.start()
        try:
            while not self.stop.is_set():
                if path:
                    now = _file_stamp(path)
                    if self.reload_requested or (now is not None and now != stamp):
                        self.reload_requested = False
                        stamp = now
                        try:
                            self.set_connections(read_snapshot(path))
                            self.log.info(_("reloaded {path}: {n} connection(s)").format(
                                path=path, n=len(self.conns)))
                        except NmdogError as e:
                            self.log.error(_("reload failed, keeping previous snapshot: {error}").format(error=e))
                self.wake.clear()
                self.tick()
                self._wait()
        finally:
            if monitor:
                monitor.close()
        self.log.info(_("stopping"))
        return 0


def _file_stamp(path: str):
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_ino, st.st_mtime_ns, st.st_size)
