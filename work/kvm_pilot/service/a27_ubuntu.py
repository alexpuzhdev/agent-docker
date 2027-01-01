"""Ревизия подготовленного Ubuntu-хоста. Только чтение. Никакого открытия /dev/kvm."""

import os
from pathlib import Path
import re
import time

import a27_policy as policy
import pilot_host as host
from pilot_spec import opened, record, require, sha, small_file

UNAVAILABLE = ['physical_dispatch_disabled', 'independent_supervisor_required',
               'immutable_runtime_required', 'real_isolation_unmeasured']


def distribution(release, system):
    require(system.sysname == 'Linux' and system.machine == 'x86_64', 'wrong_platform')
    match = re.match(r'^([0-9]+)\.([0-9]+)\.', system.release)
    require(match and tuple(map(int, match.groups())) >= (6, 8), 'wrong_kernel')
    lines = release.decode('ascii').splitlines()
    for key, allowed in [('ID', ['ubuntu', '"ubuntu"']), ('VERSION_ID', ['24.04', '"24.04"'])]:
        found = [s[len(key)+1:] for s in lines if s.startswith(key + '=')]
        require(len(found) == 1 and found[0] in allowed, 'wrong_distribution')


def review(pool):
    # Разрешение диагностики из первого компонента само по себе не покрывает новую ревизию службы.
    with opened('permit.json', parent=pool) as fd:
        host.owner_file(fd, 0o640)
        raw = small_file(fd, 2048, 'invalid_permit')
    grant = record(raw)
    host.check_permit(grant, int(time.time()))
    with opened('service-review.json', parent=pool) as fd:
        host.owner_file(fd, 0o640)
        data = record(small_file(fd, 1024, 'invalid_review'))
    expected = dict(version='atrice.pilot.service-review/1', scope='diagnostics-only',
                    service_sha256=policy.specification()['service_sha256'], permit_sha256=sha(raw))
    policy.exact(data, expected, 'review_mismatch')
    return grant, expected


def inspect():
    require(host.unprivileged() and host.management_closed(), 'unsafe_operator')
    policy.principal()
    with host.system_directory(host.POOL) as pool:
        grant, permission = review(pool)
        with host.system_directory(Path('/usr/lib')) as folder:
            with opened('os-release', parent=folder) as fd:
                host.trusted(os.fstat(fd))
                distribution(small_file(fd, 65536, 'wrong_distribution'), os.uname())
        require(host.memory(), 'available_memory')
        group, scratch = host.empty_group(), host.scratch(pool)
        with host.system_directory(host.BIN) as binaries:
            host.check_asset(binaries, host.QEMU, grant['qemu_sha256'])
        host.check_asset(pool, 'base.raw', grant['image_sha256'], image=True)
        host.check_asset(pool, 'bios.bin', grant['bios_sha256'], image=True)
        require(group == host.empty_group() and scratch == host.scratch(pool), 'host_changed')
        policy.exact(review(pool), (grant, permission), 'review_changed')
    return dict(review='static_only', service_sha256=permission['service_sha256'],
                outstanding=UNAVAILABLE)
