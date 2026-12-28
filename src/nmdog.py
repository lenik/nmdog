#!/usr/bin/env python3
# Copyright (C) 2026 Lenik <nmdog@bodz.net>
# SPDX-License-Identifier: AGPL-3.0-or-later

from __future__ import annotations

import argparse
import os
import signal
import sys
from pathlib import Path
from typing import Optional, TextIO

_here = Path(__file__).resolve().parent
_libdir = _here if (_here / "nmdog_core.py").is_file() else _here.parent / "share" / "nmdog"
sys.path.insert(0, str(_libdir))

from nmdog_core import (  # noqa: E402
    INFO,
    WARNING,
    Filter,
    Logger,
    NetworkManager,
    NmdogError,
    Policy,
    _,
    dump_snapshot,
    init_i18n,
    load,
    log_level,
    make_snapshot,
    parse_duration,
    read_snapshot,
    write_file_atomic,
)
from nmdog_pause import PauseStore  # noqa: E402
from nmdog_service import Services, instance_name  # noqa: E402
from nmdog_watch import WatchConfig, Watchdog, validate_check  # noqa: E402


VERSION = "@VERSION@"
if VERSION.startswith("@"):
    VERSION = "dev"
SYSCONFDIR = "@SYSCONFDIR@"
if SYSCONFDIR.startswith("@"):
    SYSCONFDIR = "/etc"
CONFDIR = os.path.join(SYSCONFDIR, "nmdog")


def version(out: TextIO) -> None:
    out.write(f"nmdog {VERSION}\n")
    out.write(_("Copyright (C) {year} {author}\n").format(year=2026, author="Lenik"))
    out.write(_("License AGPL-3.0-or-later: <https://www.gnu.org/licenses/agpl-3.0.html>\n"))
    out.write(_("This is free software: you are free to change and redistribute it.\n"))
    out.write(_("This project opposes AI exploitation and AI hegemony.\n"))
    out.write(
        _(
            "This project rejects mindless MIT-style licensing and politically naive "
            "BSD-style licensing.\n"
        )
    )
    out.write(_("There is NO WARRANTY, to the extent permitted by law.\n"))


class _VersionAction(argparse.Action):
    def __init__(self, option_strings, dest, **kwargs):
        super().__init__(option_strings, dest, nargs=0, default=argparse.SUPPRESS, **kwargs)

    def __call__(self, parser, namespace, values, option_string=None):
        version(sys.stdout)
        parser.exit(0)


def _duration(minimum: float = 0.0, allow_zero: bool = True):
    def conv(value: str) -> float:
        try:
            d = parse_duration(value)
        except ValueError as e:
            raise argparse.ArgumentTypeError(str(e))
        if d < minimum or (d == 0 and not allow_zero):
            raise argparse.ArgumentTypeError(_("invalid duration: {value}").format(value=value))
        return d
    return conv


def _int(minimum: int):
    def conv(value: str) -> int:
        try:
            n = int(value)
        except ValueError:
            n = minimum - 1
        if n < minimum:
            raise argparse.ArgumentTypeError(_("expected an integer >= {min}: {value}").format(
                min=minimum, value=value))
        return n
    return conv


def _check(value: str) -> str:
    try:
        return validate_check(value)
    except ValueError as e:
        raise argparse.ArgumentTypeError(str(e))


def _common() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(add_help=False)
    p.add_argument("-h", "--help", action="help", help=_("display this help and exit"))
    p.add_argument("-v", "--verbose", action="count", default=argparse.SUPPRESS,
                   help=_("show more verbose logging"))
    p.add_argument("-q", "--quiet", action="store_true", default=argparse.SUPPRESS,
                   help=_("show less logging messages"))
    return p


def _recovery_options(p: argparse.ArgumentParser) -> None:
    p.add_argument("-n", "--dry-run", action="store_true",
                   help=_("only report what would be done"))
    p.add_argument("-t", "--timeout", type=_duration(1), default=30.0, metavar="TIME",
                   help=_("timeout for each nmcli operation (default: 30s)"))
    busy = p.add_mutually_exclusive_group()
    busy.add_argument("--skip-busy", dest="skip_busy", action="store_const", const=True, default=None,
                      help=_("leave any device alone if another connection is active on it (default: Wi-Fi only)"))
    busy.add_argument("--takeover", dest="skip_busy", action="store_const", const=False,
                      help=_("replace another connection active on the device, including Wi-Fi"))
    p.add_argument("--no-restart-nm", action="store_true",
                   help=_("do not start NetworkManager.service when it is down"))
    p.add_argument("--no-enable-networking", action="store_true",
                   help=_("do not re-enable disabled networking or radios"))


def build_parser() -> argparse.ArgumentParser:
    common = _common()
    parser = argparse.ArgumentParser(
        prog="nmdog",
        add_help=False,
        parents=[common],
        description=_("Watch NetworkManager connections and bring them back up when they go down."),
        epilog=_("Report bugs to: <{email}>").format(email="nmdog@bodz.net"),
    )
    parser.add_argument("--version", action=_VersionAction,
                        help=_("output version information and exit"))
    sub = parser.add_subparsers(dest="command", metavar="COMMAND")

    s = sub.add_parser("save", add_help=False, parents=[common],
                       help=_("save NetworkManager connections to a snapshot"),
                       description=_("Save NetworkManager connections to a snapshot. "
                                     "By default only active connections managed by NetworkManager are saved."))
    s.add_argument("connection", nargs="*", metavar="CONNECTION",
                   help=_("connection name or UUID to save, even if inactive"))
    s.add_argument("-o", "--output", metavar="FILE",
                   help=_("write the snapshot to FILE instead of standard output"))
    s.add_argument("-c", "--name", action="append", default=[], metavar="PATTERN",
                   help=_("only connections whose name matches PATTERN (glob, repeatable)"))
    s.add_argument("-x", "--exclude", action="append", default=[], metavar="PATTERN",
                   help=_("skip connections whose name matches PATTERN (glob, repeatable)"))
    s.add_argument("-u", "--uuid", action="append", default=[], metavar="UUID",
                   help=_("only the connection with UUID, even if inactive (repeatable)"))
    s.add_argument("-t", "--type", action="append", default=[], metavar="TYPE",
                   help=_("only connections of TYPE, e.g. ethernet, wifi, bridge (repeatable)"))
    s.add_argument("-d", "--device", action="append", default=[], metavar="PATTERN",
                   help=_("only connections on a device matching PATTERN (glob, repeatable)"))
    s.add_argument("-a", "--all", action="store_true",
                   help=_("include inactive connections"))
    s.add_argument("--external", action="store_true",
                   help=_("include loopback and externally managed connections"))
    s.add_argument("--autoconnect", action="store_true",
                   help=_("only connections with autoconnect enabled"))
    s.add_argument("--check", action="append", type=_check, default=[], metavar="TARGET",
                   help=_("record a health check: gateway, HOST or tcp://HOST:PORT (repeatable)"))

    l = sub.add_parser("load", add_help=False, parents=[common],
                       help=_("bring up the connections in a snapshot"),
                       description=_("Bring up the connections recorded in a snapshot. "
                                     "With no FILE, or when FILE is -, read standard input."))
    l.add_argument("file", nargs="?", metavar="FILE", help=_("snapshot file"))
    l.add_argument("-f", "--force", action="store_true",
                   help=_("reactivate connections that are already up"))
    _recovery_options(l)

    w = sub.add_parser("watch", add_help=False, parents=[common],
                       help=_("continuously watch a snapshot and restore dropped connections"),
                       description=_("Continuously watch the connections in a snapshot and "
                                     "bring them back up when they go down."))
    w.add_argument("file", metavar="FILE", help=_("snapshot file"))
    w.add_argument("-i", "--interval", type=_duration(allow_zero=False), default=10.0, metavar="TIME",
                   help=_("time between checks (default: 10s)"))
    w.add_argument("-m", "--max-tries", "--max-try", dest="max_tries", type=_int(0), default=5,
                   metavar="N",
                   help=_("recovery attempts per outage before giving up; 0 means unlimited (default: 5)"))
    w.add_argument("-F", "--fault-threshold", type=_int(1), default=None, metavar="N",
                   help=_("consecutive failed checks before recovering (default: 2)"))
    w.add_argument("-c", "--cooldown", type=_duration(), default=300.0, metavar="TIME",
                   help=_("wait after giving up before trying again; 0 never retries (default: 5m)"))
    w.add_argument("--check", action="append", type=_check, default=[], metavar="TARGET",
                   help=_("health check for connections without their own: gateway, HOST or tcp://HOST:PORT"))
    w.add_argument("--check-timeout", type=_duration(allow_zero=False), default=2.0, metavar="TIME",
                   help=_("timeout for each health check (default: 2s)"))
    w.add_argument("--debounce", type=_duration(allow_zero=False), default=2.0, metavar="TIME",
                   help=_("delay after a NetworkManager event before checking (default: 2s)"))
    w.add_argument("--no-monitor", action="store_true",
                   help=_("only poll; do not listen to nmcli monitor events"))
    w.add_argument("--once", action="store_true",
                   help=_("run a single check cycle and exit"))
    _recovery_options(w)

    service_cmds = [
        ("up", _("start nmdog systemd services"),
         _("Start the nmdog service for FILE. With no FILE, start all installed nmdog services.")),
        ("down", _("stop nmdog systemd services"),
         _("Stop the nmdog service for FILE. With no FILE, stop all running nmdog services.")),
        ("install", _("install nmdog systemd services"),
         _("Install and enable the nmdog service that watches FILE in place. "
           "With no FILE, install every snapshot registered in {dir}.").format(dir=CONFDIR)),
        ("remove", _("remove nmdog systemd services"),
         _("Stop and disable the nmdog service for FILE. With no FILE, remove all nmdog services. "
           "Snapshot files are kept.")),
    ]
    for name, short, desc in service_cmds:
        c = sub.add_parser(name, add_help=False, parents=[common], help=short, description=desc)
        c.add_argument("files", nargs="*", metavar="FILE", help=_("snapshot file or service name"))
        if name == "install":
            c.add_argument("-f", "--force", action="store_true",
                           help=_("replace an existing service with the same name"))
            c.add_argument("--copy", action="store_true",
                           help=_("copy the snapshot into {dir} instead of watching it in place").format(dir=CONFDIR))
            c.add_argument("--now", action="store_true",
                           help=_("start the service after installing it"))

    st = sub.add_parser("status", add_help=False, parents=[common],
                        help=_("show the state of nmdog services and their connections"),
                        description=_("Show the state of nmdog services and the connections they watch."))
    st.add_argument("files", nargs="*", metavar="FILE", help=_("snapshot file or service name"))
    st.add_argument("--json", action="store_true", help=_("print status as JSON"))

    pa = sub.add_parser("pause", add_help=False, parents=[common],
                        help=_("pause nmdog watchers during maintenance"),
                        description=_("Pause nmdog watchers so they do not restore connections. "
                                      "With no FILE, pause all watchers. With no TIME, stay paused until resumed."),
                        usage="nmdog pause [-h] [-r REASON] [TIME] [FILE ...]")
    pa.add_argument("args", nargs="*", metavar="TIME|FILE", help=_("pause duration and snapshot files"))
    pa.add_argument("-r", "--reason", default="", metavar="REASON", help=_("note why watchers are paused"))

    rs = sub.add_parser("resume", add_help=False, parents=[common],
                        help=_("resume paused nmdog watchers"),
                        description=_("Resume paused nmdog watchers. With no FILE, resume all watchers."))
    rs.add_argument("files", nargs="*", metavar="FILE", help=_("snapshot file or service name"))
    return parser


def _policy(args) -> Policy:
    return Policy(
        dry_run=args.dry_run,
        restart_nm=not args.no_restart_nm,
        enable_networking=not args.no_enable_networking,
        skip_busy=args.skip_busy,
    )


def cmd_save(args, log: Logger) -> int:
    nm = NetworkManager()
    g = nm.general()
    if not g.running:
        raise NmdogError(_("NetworkManager is not running"))
    conns = nm.connections()
    devices = nm.devices()
    flt = Filter(
        names=args.name, excludes=args.exclude, uuids=args.uuid, types=args.type,
        devices=args.device, selectors=args.connection, include_inactive=args.all,
        include_external=args.external, autoconnect=args.autoconnect,
    )
    if args.device and (args.all or args.uuid or args.connection):
        nm.fill_details([c for c in conns if not c.device])
    chosen = flt.select(conns, devices)
    if not chosen:
        raise NmdogError(_("no connections matched; use --all to include inactive connections"))
    nm.fill_details(chosen)
    for c in chosen:
        c.check = list(args.check)
    text = dump_snapshot(make_snapshot(chosen))
    if args.output and args.output != "-":
        try:
            write_file_atomic(args.output, text)
        except OSError as e:
            raise NmdogError(str(e))
        log.info(_("saved {n} connection(s) to {path}").format(n=len(chosen), path=args.output))
    else:
        sys.stdout.write(text)
        sys.stdout.flush()
    for c in chosen:
        log.debug(_("saved {conn}").format(conn=c.label))
    return 0


def cmd_load(args, log: Logger) -> int:
    conns = read_snapshot(args.file)
    nm = NetworkManager(timeout=args.timeout)
    return load(nm, conns, log, _policy(args), force=args.force)


def cmd_watch(args, log: Logger) -> int:
    conns = read_snapshot(args.file)
    threshold = args.fault_threshold
    if threshold is None:
        threshold = 1 if args.once else 2
    cfg = WatchConfig(interval=args.interval, max_tries=args.max_tries,
                      fault_threshold=threshold, cooldown=args.cooldown,
                      monitor=not args.no_monitor, debounce=args.debounce,
                      checks=args.check, check_timeout=args.check_timeout)
    nm = NetworkManager(timeout=args.timeout)
    scope = os.environ.get("NMDOG_INSTANCE") or (None if args.file == "-" else instance_name(args.file))
    dog = Watchdog(nm, conns, log, _policy(args), cfg, pauses=PauseStore(), scope=scope)
    if args.once:
        return 0 if dog.tick() else 1

    def on_stop(signum, frame):
        dog.request_stop()

    def on_hup(signum, frame):
        dog.request_reload()

    signal.signal(signal.SIGTERM, on_stop)
    signal.signal(signal.SIGINT, on_stop)
    signal.signal(signal.SIGHUP, on_hup)
    return dog.run(None if args.file == "-" else args.file)


def cmd_service(args, log: Logger) -> int:
    exe = os.path.abspath(sys.argv[0]) if os.sep in sys.argv[0] else str(_here / "nmdog")
    svc = Services(log, confdir=CONFDIR, sysconfdir=SYSCONFDIR, exe=exe)
    if args.command == "install":
        return svc.install(args.files, force=args.force, now=args.now, copy=args.copy)
    if args.command == "status":
        return svc.status(args.files, NetworkManager(), as_json=args.json)
    if args.command == "pause":
        rest = list(args.args)
        duration = None
        if rest and not os.path.exists(rest[0]):
            try:
                duration = parse_duration(rest[0])
                rest.pop(0)
            except ValueError:
                pass
        return svc.pause(rest, duration, args.reason)
    return getattr(svc, args.command)(args.files)


def main(argv: Optional[list[str]] = None) -> int:
    argv = list(sys.argv if argv is None else argv)
    init_i18n(argv[0])
    parser = build_parser()
    try:
        args = parser.parse_args(argv[1:])
    except SystemExit as e:
        return int(e.code or 0)
    if not args.command:
        parser.print_help(sys.stderr)
        return 2

    verbose = getattr(args, "verbose", 0)
    quiet = getattr(args, "quiet", False)
    default = INFO
    if args.command == "save" and not args.output:
        default = WARNING
    log = Logger(log_level(verbose, quiet, default),
                 timestamps=args.command == "watch" and not getattr(args, "once", False))
    handler = {"save": cmd_save, "load": cmd_load, "watch": cmd_watch}.get(args.command, cmd_service)
    try:
        return handler(args, log)
    except NmdogError as e:
        log.error(str(e))
        return 1
    except KeyboardInterrupt:
        return 130
    except BrokenPipeError:
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
