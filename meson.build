project(
    'nmdog',
    version: run_command(
        'sh',
        '-c', '''
        v=$(
            command -v zfr >/dev/null 2>&1 && zfr version 2>/dev/null || true
        )
        if [ -z "$v" ] && [ -f VERSION ]; then
            v=$(head -n1 VERSION | tr -d '\r')
            v=${v#v}
        fi
        if [ -z "$v" ]; then
            v="0.0.0" # FIXED TO 0.0.0, DO NOT MODIFY
        fi
        printf '%s' "$v"
        ''',
        check: false,
    ).stdout().strip(),
    license: 'AGPL-3.0-or-later',
)

project_author = 'Lenik'
project_email = 'nmdog@bodz.net'
project_year = 2026

py = import('python').find_installation('python3')
fs = import('fs')
asciidoctor = find_program('asciidoctor', required: true)

prefix = get_option('prefix')
bindir = prefix / get_option('bindir')
datadir = prefix / get_option('datadir')
localedir = prefix / get_option('localedir')
mandir = prefix / get_option('mandir')
pkgdocdir = datadir / 'doc' / meson.project_name()

subdir('po')

sysconfdir = get_option('sysconfdir')
if not sysconfdir.startswith('/')
    sysconfdir = prefix / sysconfdir
endif
nmdog_confdir = sysconfdir / meson.project_name()

conf = configuration_data()
conf.set('VERSION', meson.project_version())
conf.set('SYSCONFDIR', sysconfdir)

nmdog_conf = configure_file(
    input: 'src/nmdog.py',
    output: 'nmdog.configured',
    configuration: conf,
)

nmdog_exe = custom_target(
    'nmdog',
    input: nmdog_conf,
    output: 'nmdog',
    command: [
        py,
        '-c',
        'import os, shutil, sys; shutil.copyfile(sys.argv[1], sys.argv[2]); os.chmod(sys.argv[2], 0o755)',
        '@INPUT@',
        '@OUTPUT@',
    ],
    build_by_default: true,
    install: true,
    install_dir: bindir,
)

nmdog_core_mod = custom_target(
    'nmdog_core',
    input: 'src/nmdog_core.py',
    output: 'nmdog_core.py',
    command: ['cp', '@INPUT@', '@OUTPUT@'],
    build_by_default: true,
    install: true,
    install_dir: datadir / meson.project_name(),
)

nmdog_service_mod = custom_target(
    'nmdog_service',
    input: 'src/nmdog_service.py',
    output: 'nmdog_service.py',
    command: ['cp', '@INPUT@', '@OUTPUT@'],
    build_by_default: true,
    install: true,
    install_dir: datadir / meson.project_name(),
)

unit_conf = configuration_data()
unit_conf.set('bindir', bindir)
unit_conf.set('confdir', nmdog_confdir)
unit_conf.set('sysconfdir', sysconfdir)

configure_file(
    input: 'data/nmdog@.service.in',
    output: 'nmdog@.service',
    configuration: unit_conf,
    install: true,
    install_dir: prefix / 'lib' / 'systemd' / 'system',
)

subdir('data/default')

install_emptydir(nmdog_confdir)

install_data(
    'nmdog.bash',
    install_dir: datadir / 'bash-completion' / 'completions',
    rename: 'nmdog',
)

install_data(
    [
        'LICENSE',
        'README.md',
        'README-zh_CN.md',
    ],
    install_dir: pkgdocdir,
)

custom_target(
    'nmdog-man',
    input: 'man/nmdog.adoc',
    output: 'nmdog.1',
    command: [
        asciidoctor,
        '-b', 'manpage',
        '-a', 'project-version=' + meson.project_version(),
        '-a', 'project-year=@0@'.format(project_year),
        '-a', 'project-author=' + project_author,
        '-a', 'project-email=' + project_email,
        '-o', '@OUTPUT@',
        '@INPUT@',
    ],
    build_by_default: true,
    install: true,
    install_dir: mandir / 'man1',
)

test(
    'python-unit',
    py,
    args: ['-m', 'unittest', 'discover', '-s', (meson.project_source_root() / 'tests'), '-p', 'test_*.py'],
    env: [
        'PYTHONPATH=' + (meson.project_source_root() / 'src'),
        'NMDOG_LOCALEDIR=' + (meson.project_build_root() / 'po'),
    ],
)

run_target(
    'posync',
    command: ['zfr', 'translate', '--sync'],
)

run_target(
    'look',
    command: [
        'bash',
        '-euc', '''
            tmpdir=$(mktemp -d)
            DESTDIR=$tmpdir meson install -C "@BUILD_ROOT@"
            tree "$tmpdir"
            rm -fr "$tmpdir"
        ''',
    ],
)

run_target(
    'install-symlinks',
    command: [
        'bash',
        '-euc', '''
            prefix="@0@"
            bindir="@1@"
            datadir="@2@"
            mandir="@3@"
            mkdir -p "$bindir" "$datadir/bash-completion/completions" "$mandir/man1"
            sudo ln -sfn "@BUILD_ROOT@/nmdog" "$bindir/nmdog"
            sudo ln -sfn "@BUILD_ROOT@/nmdog.1" "$mandir/man1/nmdog.1"
            sudo ln -sfn "@SOURCE_ROOT@/nmdog.bash" "$datadir/bash-completion/completions/nmdog"
            printf "Symlinks installed under %s\n" "$prefix"
        '''.format(get_option('prefix'), bindir, datadir, mandir),
    ],
)

run_target(
    'uninstall-symlinks',
    command: [
        'bash',
        '-euc', '''
            prefix="@0@"
            bindir="@1@"
            datadir="@2@"
            mandir="@3@"
            for p in "$bindir/nmdog" "$mandir/man1/nmdog.1" "$datadir/bash-completion/completions/nmdog"
            do
                if [ -L "$p" ]; then
                    sudo rm -f "$p"
                    printf "Removed %s\n" "$p"
                else
                    printf "Skipped (not a symlink): %s\n" "$p"
                fi
            done
        '''.format(get_option('prefix'), bindir, datadir, mandir),
    ],
)
