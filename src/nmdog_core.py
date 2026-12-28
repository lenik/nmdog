#!/usr/bin/env python3
# Copyright (C) 2026 Lenik <nmdog@bodz.net>
# SPDX-License-Identifier: AGPL-3.0-or-later

from __future__ import annotations

import fnmatch
import gettext
import json
import locale
import os
import re
import socket
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable, Optional

TEXT_DOMAIN = "nmdog"
SNAPSHOT_VERSION = 1

_trans: gettext.NullTranslations = gettext.NullTranslations()


def _(msg: str) -> str:
    return _trans.gettext(msg)


def init_i18n(argv0: str) -> gettext.NullTranslations:
    global _trans
    try:
        locale.setlocale(locale.LC_ALL, "")
    except locale.Error:
        pass

    localedir = os.environ.get("NMDOG_LOCALEDIR")
    if not localedir and "/" in argv0:
        build_po = Path(argv0).resolve().parent / "po"
        if build_po.is_dir():
            localedir = str(build_po)

    _trans = gettext.translation(TEXT_DOMAIN, localedir=localedir, fallback=True)
    _trans.install()
    return _trans


class NmdogError(Exception):
    pass


# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

DEBUG, INFO, WARNING, ERROR = 10, 20, 30, 40
_LEVEL_NAMES = {DEBUG: "debug", INFO: "info", WARNING: "warning", ERROR: "error"}
_SYSLOG_PRIO = {DEBUG: 7, INFO: 6, WARNING: 4, ERROR: 3}


class Logger:
    def __init__(self, level: int = INFO, stream=None, timestamps: bool = False):
        self.level = level
        self.stream = stream
        self.timestamps = timestamps
        self.journal = bool(os.environ.get("JOURNAL_STREAM"))

    def log(self, level: int, msg: str) -> None:
        if level < self.level:
            return
        out = self.stream or sys.stderr
        if self.journal:
            line = f"<{_SYSLOG_PRIO[level]}>{msg}"
        elif self.timestamps:
            stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            line = f"{stamp} nmdog: {_LEVEL_NAMES[level]}: {msg}"
        else:
            line = f"nmdog: {msg}"
        out.write(line + "\n")
        out.flush()

    def debug(self, msg: str) -> None:
        self.log(DEBUG, msg)

    def info(self, msg: str) -> None:
        self.log(INFO, msg)

    def warning(self, msg: str) -> None:
        self.log(WARNING, msg)

    def error(self, msg: str) -> None:
        self.log(ERROR, msg)


def log_level(verbose: int, quiet: bool, default: int = INFO) -> int:
    if quiet:
        return ERROR
    if verbose > 0:
        return DEBUG
    return default


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_DURATION_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(ms|s|m|h)?\s*$")
_DURATION_UNITS = {None: 1.0, "ms": 0.001, "s": 1.0, "m": 60.0, "h": 3600.0}


def parse_duration(value: str) -> float:
    m = _DURATION_RE.match(value)
    if not m:
        raise ValueError(_("invalid duration: {value}").format(value=value))
    return float(m.group(1)) * _DURATION_UNITS[m.group(2)]


def fmt_duration(seconds: float) -> str:
    if seconds >= 3600 and seconds % 3600 == 0:
        return f"{int(seconds // 3600)}h"
    if seconds >= 60 and seconds % 60 == 0:
        return f"{int(seconds // 60)}m"
    return f"{seconds:g}s"


TYPE_ALIASES = {
    "ethernet": "802-3-ethernet",
    "eth": "802-3-ethernet",
    "wifi": "802-11-wireless",
    "wireless": "802-11-wireless",
    "wlan": "802-11-wireless",
    "olpc-mesh": "802-11-olpc-mesh",
}

CONTROLLER_TYPES = {"bridge", "bond", "team", "ovs-bridge", "ovs-port"}
OVERLAY_TYPES = {"vpn", "wireguard"}
HARDWARE_TYPES = {"802-3-ethernet", "802-11-wireless", "infiniband", "gsm", "cdma"}


def normalize_type(value: str) -> str:
    v = value.strip().lower()
    return TYPE_ALIASES.get(v, v)


def split_terse(line: str) -> list[str]:
    """Split one line of `nmcli -t` output, honoring backslash escapes."""
    fields: list[str] = []
    buf: list[str] = []
    i = 0
    n = len(line)
    while i < n:
        ch = line[i]
        if ch == "\\" and i + 1 < n:
            buf.append(line[i + 1])
            i += 2
            continue
        if ch == ":":
            fields.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
        i += 1
    fields.append("".join(buf))
    return fields


def unescape_terse(value: str) -> str:
    return re.sub(r"\\(.)", r"\1", value)


# ---------------------------------------------------------------------------
# NetworkManager access
# ---------------------------------------------------------------------------

@dataclass
class Connection:
    id: str
    uuid: str
    type: str = ""
    device: str = ""
    active: bool = False
    state: str = ""
    autoconnect: bool = False
    port: bool = False
    check: list = field(default_factory=list)

    @property
    def label(self) -> str:
        return f"{self.id} ({self.device})" if self.device else self.id

    @property
    def up(self) -> bool:
        return self.active and self.state in ("activated", "")

    def to_dict(self) -> dict:
        d = {"id": self.id, "uuid": self.uuid, "type": self.type, "device": self.device}
        if self.port:
            d["port"] = True
        if self.check:
            d["check"] = self.check[0] if len(self.check) == 1 else list(self.check)
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "Connection":
        if not isinstance(d, dict):
            raise NmdogError(_("connection entry must be an object"))
        cid = d.get("id") or d.get("name") or ""
        uuid = d.get("uuid") or ""
        if not isinstance(cid, str) or not isinstance(uuid, str) or not (cid or uuid):
            raise NmdogError(_("connection entry needs an id or uuid"))
        ctype = d.get("type") or ""
        device = d.get("device") or ""
        if not isinstance(ctype, str) or not isinstance(device, str):
            raise NmdogError(_("invalid connection entry: {id}").format(id=cid or uuid))
        check = d.get("check") or []
        if isinstance(check, str):
            check = [check]
        if not isinstance(check, list) or not all(isinstance(c, str) and c for c in check):
            raise NmdogError(_("invalid connection entry: {id}").format(id=cid or uuid))
        return cls(id=cid or uuid, uuid=uuid, type=ctype, device=device, port=bool(d.get("port")),
                   check=list(check))

    @property
    def key(self) -> str:
        return self.uuid or self.id


@dataclass
class Device:
    name: str
    type: str
    state: str
    uuid: str = ""

    @property
    def external(self) -> bool:
        return "externally" in self.state

    @property
    def unavailable(self) -> bool:
        return self.state.startswith("unavailable")

    @property
    def unmanaged(self) -> bool:
        return self.state.startswith("unmanaged")

    @property
    def connected(self) -> bool:
        return self.state.startswith("connected")


@dataclass
class General:
    running: bool
    networking: bool = True
    wifi: bool = True
    wifi_hw: bool = True
    wwan: bool = True
    state: str = ""


@dataclass
class Result:
    code: int
    out: str = ""
    err: str = ""

    @property
    def ok(self) -> bool:
        return self.code == 0

    @property
    def message(self) -> str:
        return (self.err or self.out).strip() or f"exit status {self.code}"


Runner = Callable[[list, float], Result]


def _command_env() -> dict:
    env = dict(os.environ)
    env.pop("LANGUAGE", None)
    env.pop("LC_ALL", None)
    env["LANG"] = "C.UTF-8"
    env["LC_CTYPE"] = "C.UTF-8"
    env["LC_MESSAGES"] = "C"
    return env


def run_command(cmd: list, timeout: float) -> Result:
    try:
        p = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            env=_command_env(),
            encoding="utf-8",
            errors="replace",
        )
    except FileNotFoundError:
        return Result(127, "", _("command not found: {cmd}").format(cmd=cmd[0]))
    except subprocess.TimeoutExpired:
        return Result(124, "", _("command timed out: {cmd}").format(cmd=" ".join(cmd)))
    except OSError as e:
        return Result(126, "", str(e))
    return Result(p.returncode, p.stdout, p.stderr)


class NetworkManager:
    CONN_FIELDS = "NAME,UUID,TYPE,DEVICE,ACTIVE,STATE,AUTOCONNECT"

    def __init__(self, runner: Runner = run_command, timeout: float = 30.0):
        self.runner = runner
        self.timeout = timeout
        self.nmcli = os.environ.get("NMDOG_NMCLI", "nmcli")
        self.systemctl = os.environ.get("NMDOG_SYSTEMCTL", "systemctl")

    def _nm(self, *args: str, wait: Optional[float] = None) -> Result:
        wait = self.timeout if wait is None else wait
        secs = max(1, int(round(wait)))
        cmd = [self.nmcli, "-c", "no", "-w", str(secs), *args]
        return self.runner(cmd, secs + 5)

    def _query(self, *args: str) -> list[list[str]]:
        r = self._nm("-t", *args)
        if not r.ok:
            raise NmdogError(_("nmcli failed: {error}").format(error=r.message))
        return [split_terse(line) for line in r.out.splitlines() if line]

    def general(self) -> General:
        r = self._nm("-t", "-f", "RUNNING,STATE,NETWORKING,WIFI,WIFI-HW,WWAN", "general")
        if not r.ok:
            if r.code == 127:
                raise NmdogError(r.message)
            return General(running=False, state=r.message)
        lines = [l for l in r.out.splitlines() if l]
        if not lines:
            return General(running=False)
        f = split_terse(lines[0]) + [""] * 6
        return General(
            running=f[0] == "running",
            state=f[1],
            networking=f[2] != "disabled",
            wifi=f[3] != "disabled",
            wifi_hw=f[4] != "disabled",
            wwan=f[5] != "disabled",
        )

    def connections(self) -> list[Connection]:
        result = []
        for f in self._query("-f", self.CONN_FIELDS, "connection", "show"):
            if len(f) < 7:
                continue
            result.append(Connection(
                id=f[0], uuid=f[1], type=f[2], device=f[3],
                active=f[4] == "yes", state=f[5],
                autoconnect=f[6] == "yes",
            ))
        return result

    def devices(self) -> dict[str, Device]:
        result = {}
        for f in self._query("-f", "DEVICE,TYPE,STATE,CON-UUID", "device", "status"):
            if len(f) < 4:
                continue
            result[f[0]] = Device(name=f[0], type=f[1], state=f[2], uuid=f[3])
        return result

    def fill_details(self, conns: list[Connection]) -> None:
        """Fill interface name and port status from the stored profiles."""
        by_uuid = {c.uuid: c for c in conns}
        uuids = list(by_uuid)
        for start in range(0, len(uuids), 50):
            chunk = uuids[start:start + 50]
            args = ["-t", "-f", "connection.uuid,connection.interface-name,connection.slave-type",
                    "connection", "show"]
            for u in chunk:
                args += ["uuid", u]
            r = self._nm(*args)
            if not r.ok:
                continue
            current: Optional[Connection] = None
            for line in r.out.splitlines():
                key, sep, value = line.partition(":")
                if not sep:
                    continue
                value = unescape_terse(value)
                if key == "connection.uuid":
                    current = by_uuid.get(value)
                elif current is None:
                    continue
                elif key == "connection.interface-name" and value and not current.device:
                    current.device = value
                elif key == "connection.slave-type" and value:
                    current.port = True

    def up(self, conn: Connection, ifname: str = "") -> Result:
        target = ["uuid", conn.uuid] if conn.uuid else ["id", conn.id]
        args = ["connection", "up", *target]
        if ifname:
            args += ["ifname", ifname]
        return self._nm(*args)

    def networking_on(self) -> Result:
        return self._nm("networking", "on")

    def radio_on(self, radio: str) -> Result:
        return self._nm("radio", radio, "on")

    def manage(self, device: str) -> Result:
        return self._nm("device", "set", device, "managed", "yes")

    def gateway(self, device: str) -> str:
        r = self._nm("-g", "IP4.GATEWAY,IP6.GATEWAY", "device", "show", device)
        if not r.ok:
            return ""
        for line in r.out.splitlines():
            value = unescape_terse(line.strip())
            if value and value != "--":
                return value
        return ""

    def ping(self, host: str, device: str, timeout: float) -> Result:
        cmd = [os.environ.get("NMDOG_PING", "ping"), "-n", "-q", "-c", "1", "-W", str(max(1, int(round(timeout))))]
        if device:
            cmd += ["-I", device]
        cmd += ["--", host]
        return self.runner(cmd, timeout + 3)

    def start_daemon(self) -> Result:
        return self.runner([self.systemctl, "start", "NetworkManager.service"], self.timeout + 60)


# ---------------------------------------------------------------------------
# Snapshot
# ---------------------------------------------------------------------------

def restore_order(conns: Iterable[Connection]) -> list[Connection]:
    def rank(c: Connection) -> int:
        t = normalize_type(c.type)
        if t in CONTROLLER_TYPES:
            return 0
        if t in OVERLAY_TYPES:
            return 3
        if c.port:
            return 2
        return 1
    return sorted(conns, key=rank)


def make_snapshot(conns: Iterable[Connection]) -> dict:
    return {
        "version": SNAPSHOT_VERSION,
        "host": socket.gethostname(),
        "saved_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        "connections": [c.to_dict() for c in restore_order(conns)],
    }


def dump_snapshot(snapshot: dict) -> str:
    return json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n"


def write_file_atomic(path: str, text: str) -> None:
    target = Path(path)
    directory = target.parent if str(target.parent) else Path(".")
    fd, tmp = tempfile.mkstemp(prefix=f".{target.name}.", dir=str(directory))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        if target.exists():
            os.chmod(tmp, target.stat().st_mode & 0o7777)
        else:
            mask = os.umask(0)
            os.umask(mask)
            os.chmod(tmp, 0o666 & ~mask)
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def parse_snapshot(text: str, source: str = "<stdin>") -> list[Connection]:
    try:
        data = json.loads(text)
    except json.JSONDecodeError as e:
        raise NmdogError(_("{source}: invalid snapshot: {error}").format(source=source, error=e))
    if isinstance(data, list):
        entries = data
    elif isinstance(data, dict):
        version = data.get("version", SNAPSHOT_VERSION)
        if version != SNAPSHOT_VERSION:
            raise NmdogError(_("{source}: unsupported snapshot version {version}").format(
                source=source, version=version))
        entries = data.get("connections")
    else:
        entries = None
    if not isinstance(entries, list):
        raise NmdogError(_("{source}: snapshot has no connections list").format(source=source))
    try:
        conns = [Connection.from_dict(e) for e in entries]
    except NmdogError as e:
        raise NmdogError(f"{source}: {e}")
    if not conns:
        raise NmdogError(_("{source}: snapshot contains no connections").format(source=source))
    seen = set()
    unique = []
    for c in conns:
        if c.key not in seen:
            seen.add(c.key)
            unique.append(c)
    return restore_order(unique)


def read_snapshot(path: Optional[str]) -> list[Connection]:
    if path is None or path == "-":
        if sys.stdin.isatty():
            raise NmdogError(_("no FILE given and standard input is a terminal"))
        return parse_snapshot(sys.stdin.read(), "<stdin>")
    try:
        text = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        raise NmdogError(str(e))
    return parse_snapshot(text, path)


# ---------------------------------------------------------------------------
# Filtering
# ---------------------------------------------------------------------------

def _matches(value: str, patterns: Iterable[str]) -> bool:
    return any(fnmatch.fnmatchcase(value, p) for p in patterns)


@dataclass
class Filter:
    names: list = field(default_factory=list)
    excludes: list = field(default_factory=list)
    uuids: list = field(default_factory=list)
    types: list = field(default_factory=list)
    devices: list = field(default_factory=list)
    selectors: list = field(default_factory=list)
    include_inactive: bool = False
    include_external: bool = False
    autoconnect: bool = False

    def select(self, conns: Iterable[Connection], devices: dict) -> list[Connection]:
        types = {normalize_type(t) for t in self.types}
        chosen = []
        for c in conns:
            dev = devices.get(c.device) if c.device else None
            external = normalize_type(c.type) == "loopback" or (dev is not None and dev.external)
            explicit = c.uuid in self.uuids or c.uuid in self.selectors or c.id in self.selectors
            if not c.active and not self.include_inactive and not explicit:
                continue
            if external and not self.include_external and not explicit:
                continue
            if self.selectors and not (c.uuid in self.selectors or _matches(c.id, self.selectors)):
                continue
            if self.names and not _matches(c.id, self.names):
                continue
            if self.uuids and c.uuid not in self.uuids:
                continue
            if types and normalize_type(c.type) not in types:
                continue
            if self.devices and not (c.device and _matches(c.device, self.devices)):
                continue
            if self.autoconnect and not c.autoconnect:
                continue
            if self.excludes and (_matches(c.id, self.excludes) or c.uuid in self.excludes):
                continue
            chosen.append(c)
        return chosen


def resolve(saved: Connection, conns: Iterable[Connection]) -> Optional[Connection]:
    conns = list(conns)
    if saved.uuid:
        for c in conns:
            if c.uuid == saved.uuid:
                return c
    by_name = [c for c in conns if c.id == saved.id]
    if len(by_name) == 1:
        return by_name[0]
    return None


# ---------------------------------------------------------------------------
# Recovery
# ---------------------------------------------------------------------------

@dataclass
class Policy:
    dry_run: bool = False
    restart_nm: bool = True
    enable_networking: bool = True
    skip_busy: Optional[bool] = None  # None: skip busy Wi-Fi devices only

    def skips_busy(self, ctype: str) -> bool:
        if self.skip_busy is None:
            return normalize_type(ctype) == "802-11-wireless"
        return self.skip_busy


class Restorer:
    def __init__(self, nm: NetworkManager, log: Logger, policy: Policy):
        self.nm = nm
        self.log = log
        self.policy = policy

    def _act(self, what: str, fn: Callable[[], Result]) -> Result:
        if self.policy.dry_run:
            self.log.info(_("[dry-run] would {action}").format(action=what))
            return Result(0)
        self.log.info(what)
        return fn()

    def ensure_nm(self, announce: bool = True) -> Optional[General]:
        """Make sure NetworkManager is running and networking is enabled."""
        g = self.nm.general()
        if not g.running:
            if announce:
                self.log.warning(_("NetworkManager is not running"))
            if not self.policy.restart_nm:
                return None
            r = self._act(_("start NetworkManager.service"), self.nm.start_daemon)
            if not r.ok:
                self.log.error(_("failed to start NetworkManager: {error}").format(error=r.message))
                return None
            if self.policy.dry_run:
                return None
            g = self.nm.general()
            if not g.running:
                self.log.error(_("NetworkManager is still not running"))
                return None
        if not g.networking:
            if announce:
                self.log.warning(_("NetworkManager networking is disabled"))
            if not self.policy.enable_networking:
                return None
            r = self._act(_("enable networking"), self.nm.networking_on)
            if not r.ok:
                self.log.error(_("failed to enable networking: {error}").format(error=r.message))
                return None
            if self.policy.dry_run:
                return None
            g = self.nm.general()
            if not g.networking:
                self.log.error(_("networking is still disabled"))
                return None
        return g

    def blocked(self, saved: Connection, cur: Connection, devices: dict,
                g: Optional[General] = None) -> Optional[str]:
        dev = devices.get(saved.device) if saved.device else None
        if dev is None:
            return None
        if dev.unavailable:
            ctype = normalize_type(cur.type or saved.type)
            radio_off = g is not None and self.policy.enable_networking and (
                (ctype == "802-11-wireless" and not g.wifi and g.wifi_hw)
                or (ctype in ("gsm", "cdma") and not g.wwan))
            if not radio_off:
                return "unavailable"
        if (dev.uuid and dev.uuid != cur.uuid and dev.connected
                and self.policy.skips_busy(cur.type or saved.type)):
            return "busy"
        return None

    def bring_up(self, saved: Connection, cur: Connection, devices: dict, g: General) -> bool:
        ctype = normalize_type(cur.type or saved.type)
        dev = devices.get(saved.device) if saved.device else None

        if self.policy.enable_networking:
            if ctype == "802-11-wireless" and not g.wifi and g.wifi_hw:
                r = self._act(_("enable wifi radio"), lambda: self.nm.radio_on("wifi"))
                if r.ok:
                    g.wifi = True
                else:
                    self.log.warning(_("failed to enable wifi radio: {error}").format(error=r.message))
            if ctype in ("gsm", "cdma") and not g.wwan:
                r = self._act(_("enable wwan radio"), lambda: self.nm.radio_on("wwan"))
                if r.ok:
                    g.wwan = True
                else:
                    self.log.warning(_("failed to enable wwan radio: {error}").format(error=r.message))

        if dev is not None and dev.unmanaged:
            r = self._act(_("set device {device} managed").format(device=dev.name),
                          lambda: self.nm.manage(dev.name))
            if not r.ok:
                self.log.warning(_("failed to manage device {device}: {error}").format(
                    device=dev.name, error=r.message))

        ifname = dev.name if dev is not None and ctype in HARDWARE_TYPES else ""
        r = self._act(_("bring up {conn}").format(conn=saved.label),
                      lambda: self.nm.up(cur, ifname))
        if not r.ok:
            self.log.error(_("failed to bring up {conn}: {error}").format(conn=saved.label, error=r.message))
            return False
        return True


def load(nm: NetworkManager, conns: list[Connection], log: Logger, policy: Policy,
         force: bool = False) -> int:
    restorer = Restorer(nm, log, policy)
    g = restorer.ensure_nm()
    if g is None:
        return 1
    failures = 0
    for saved in conns:
        current = nm.connections()
        devices = nm.devices()
        cur = resolve(saved, current)
        if cur is None:
            log.error(_("connection not found: {conn}").format(conn=saved.label))
            failures += 1
            continue
        if cur.up and not force:
            log.info(_("{conn} is already up").format(conn=saved.label))
            continue
        reason = restorer.blocked(saved, cur, devices, g)
        if reason == "busy" and not force:
            log.warning(_("skipping {conn}: device is in use by another connection").format(conn=saved.label))
            continue
        if not restorer.bring_up(saved, cur, devices, g):
            failures += 1
    return 1 if failures else 0
