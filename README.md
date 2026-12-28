# nmdog

`nmdog` is a NetworkManager connection watchdog. It records the connections
that should stay online and brings them back up when they are dropped, for
example by an operations script that takes a connection down by mistake.

## Usage

```bash
# Save the currently active connections
nmdog save > connections.json
nmdog save -o connections.json --type ethernet --device 'eth*'

# Bring the saved connections back up once
cat connections.json | sudo nmdog load
sudo nmdog load connections.json

# Watch them continuously
sudo nmdog watch --interval 10s --max-tries 5 connections.json
```

### save

By default `save` records the active connections managed by NetworkManager,
skipping loopback and externally managed ones.

- `-o, --output FILE` write to FILE instead of stdout
- `-c, --name PATTERN` / `-x, --exclude PATTERN` include or exclude by name glob
- `-u, --uuid UUID` select by UUID
- `-t, --type TYPE` filter by type (`ethernet`, `wifi`, `bridge`, ...)
- `-d, --device PATTERN` filter by device glob
- `-a, --all` include inactive connections
- `--external` include loopback and externally managed connections
- `--autoconnect` only connections with autoconnect enabled
- `--check TARGET` record a health check for the saved connections

### load

Reads a snapshot from FILE or stdin and brings up any connection that is down.
`--force` reactivates connections that are already up.

### watch

- `-i, --interval TIME` time between checks (default `10s`)
- `-m, --max-tries N` recovery attempts per outage, `0` = unlimited (default `5`)
- `-F, --fault-threshold N` consecutive failed checks before recovering (default `2`)
- `-c, --cooldown TIME` wait after giving up before retrying (default `5m`)
- `--check TARGET` health check: `gateway`, a host to ping, or `tcp://HOST:PORT`
- `--check-timeout TIME` timeout for each health check (default `2s`)
- `--debounce TIME` delay after a NetworkManager event (default `2s`)
- `--no-monitor` only poll instead of listening to `nmcli monitor`
- `--once` run one check cycle and exit

`watch` reacts to `nmcli monitor` events and falls back to polling every
`--interval`. Health checks are off by default; when one fails, the connection
is reactivated. A snapshot entry can also carry its own `"check"` field.

`load` and `watch` also accept `--dry-run`, `--timeout`, `--no-restart-nm`
and `--no-enable-networking`.

If another connection is active on the same device, nmdog leaves Wi-Fi devices
alone and takes over other devices. `--skip-busy` leaves every busy device
alone, and `--takeover` takes over every busy device.

## systemd services

Each snapshot gets its own `nmdog@NAME.service` instance, which watches the
snapshot file in place.

```bash
nmdog save > /srv/office.json
sudo nmdog install /srv/office.json   # enable the service
sudo nmdog up /srv/office.json        # start it
nmdog status                          # show services and connections
sudo nmdog down /srv/office.json      # stop it
sudo nmdog remove /srv/office.json    # stop and disable it
```

Leave out `FILE` to act on all nmdog services. `nmdog install --now FILE` also
starts the service, `--copy` stores a copy in `/etc/nmdog`, and `--force`
replaces an existing service with the same name. `remove` keeps the snapshot
files. `nmdog status --json` prints machine-readable output.

### Maintenance

```bash
sudo nmdog pause 30m -r "switch upgrade"   # pause all watchers for 30 minutes
sudo nmdog pause /srv/office.json          # pause one watcher until resumed
sudo nmdog resume
```

Shared options live in `/etc/default/nmdog` (`NMDOG_OPTS`); per-service options
go in `/etc/nmdog/NAME.conf`. A service reloads its snapshot automatically when
it changes. Logs: `journalctl -u 'nmdog@*' -f`.

## Repository layout

- `src/` - Python sources (`nmdog.py` CLI, `nmdog_core.py` core logic, `nmdog_watch.py` watchdog, `nmdog_pause.py` pauses, `nmdog_service.py` systemd control)
- `data/` - systemd unit and default service configuration
- `tests/` - Python unit tests (`unittest`)
- `debian/` - Debian packaging metadata
- `po/` - gettext message catalogs
- `man/` - AsciiDoc man page sources (`man/*.adoc`)
- `meson.build` - install rules, tests, and helper targets

## Build and test

### Build dependencies (Debian example)

```bash
sudo apt install meson ninja-build python3 gettext asciidoctor
```

### Configure and build

Use the absolute build directory `/build`:

```bash
meson setup /build
ninja -C /build
```

### Run tests

```bash
meson test -C /build
```

Meson runs `python3 -m unittest discover` against `tests/test_*.py`.

An integration test against real NetworkManager and systemd runs in Docker:

```bash
tests/integration/run.sh /build
```

## i18n (gettext)

`nmdog` uses gettext translations under `po/` (`*.po` + generated `.mo` files).

- Installed runtime loads translations from system locale dir.
- Dev runtime (`/build/nmdog`) prefers project-local translations from `/build/po` if present.

### Sync translation catalogs

Use `posync` to update catalogs from current source strings:

```bash
ninja -C /build posync
```

`posync` will:

- add missing messages into each language from `po/LINGUAS`
- remove obsolete messages no longer used in source

### Build translation files

```bash
ninja -C /build
```

### Quick locale testing

Prefer `LANGUAGE=<lang>` for predictable gettext selection in dev shells:

```bash
LANGUAGE=ja /build/nmdog -h
LANGUAGE=zh_CN /build/nmdog -h
```

`LANG=<lang>.<encoding>` may depend on whether that locale is generated on your system.

## Install / symlink helpers

Normal install:

```bash
meson install -C /build
```

Debug symlink workflow (under configured prefix):

```bash
ninja -C /build install-symlinks
ninja -C /build uninstall-symlinks
```

## Debian package

```bash
dpkg-buildpackage -us -uc
```

## License

Copyright (C) 2026 Lenik <nmdog@bodz.net>

Licensed under **AGPL-3.0-or-later**.  
This project explicitly opposes AI exploitation and AI hegemony, and rejects
mindless MIT-style licensing and politically naive BSD-style licensing.  
See `LICENSE` for the full text and supplemental project terms.
