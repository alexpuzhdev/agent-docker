"""Валидатор наблюдений ОС. Отсутствие измерения запрещает передачу, остановку не угадываем."""

import re

from a27_policy import LEAF, SERVICE, WORKER, digest, exact, profile
import pilot_bridge as bridge
from pilot_machine import EXIT_OK, LIMITS
from pilot_spec import PROFILE, require


def number(n, low, high=2**63-1):
    require(type(n) is int and low <= n <= high, 'invalid_measurement')
    return n


def fields(value, expected):
    require(type(value) is dict and value.keys() == set(expected.split()), 'incomplete_evidence')


def event_values(text):
    """Формат файлов ядра. Не принимать повтор, неизвестное поле или пропущенную строку."""
    result = {}
    require(type(text) is str and 1 <= len(text) <= 1024 and text.endswith('\n'), 'invalid_events')
    for row in text[:-1].split('\n'):
        match = re.fullmatch(r'([a-z._]+) ([0-9]{1,19})', row)
        require(match and match[1] not in result, 'invalid_events')
        result[match[1]] = number(int(match[2]), 0)
    return result


def reservation(data, grant, pins):
    fields(data, 'boot grant_sha256 unit cgroup_inode authorities binaries namespaces guard')
    exact(data['boot'], grant['boot'], 'wrong_boot')
    exact(data['grant_sha256'], digest(grant), 'wrong_grant')
    exact(data['unit'], digest(['unit', grant['task'], grant['instance']]), 'wrong_unit')
    number(data['cgroup_inode'], 1)
    exact(data['authorities'], dict(operator=grant['operator'], supervisor=SERVICE, worker=WORKER),
          'wrong_principal')
    fields(pins, 'qemu_sha256 bios_sha256 runtime_sha256 filter_sha256 image_sha256')
    require(all(type(v) is str and re.fullmatch('[0-9a-f]{64}', v) for v in pins.values())
            and pins['image_sha256'] == grant['image_sha256'], 'invalid_pins')
    exact(data['binaries'], pins, 'untrusted_runtime')
    exact(data['guard'], dict(policy_sha256=digest(profile()), pidfd=True, watchdog=True,
                              independent_collector=True, owner_active=True, exclusive=True,
                              owner_deadline=grant['expires_at']), 'uncontained')
    namespaces = data['namespaces']
    fields(namespaces, ' '.join(profile()['isolation']['namespaces']))
    for inode in namespaces.values():
        number(inode, 1)


def group(data, inode, occupied):
    fields(data, 'inode path type children limits events procs freeze kill_access writer')
    exact(data['inode'], inode, 'wrong_group')
    exact(data['path'], LEAF, 'wrong_group')
    exact(data['type'], 'domain', 'wrong_group')
    exact(data['children'], [], 'nested_group')
    exact(data['limits'], LIMITS, 'wrong_limits')
    exact(data['freeze'], '0', 'frozen')
    exact(data['kill_access'], 'supervisor-only', 'no_stop')
    exact(data['writer'], 'supervisor-only', 'delegated_group')
    exact(event_values(data['events']), dict(populated=int(occupied), frozen=0), 'wrong_population')
    if occupied:
        require(type(data['procs']) is list and len(data['procs']) == 1, 'unexpected_process')
        number(data['procs'][0], 2)
    else:
        exact(data['procs'], [], 'still_running')


def before(data, held):
    fields(data, 'reservation cgroup')
    exact(data['reservation'], held, 'reservation_changed')
    group(data['cgroup'], held['cgroup_inode'], False)


def linux(raw, pid, held):
    """Проверка наблюдаемого состояния отдельно от запроса на создание окружения."""
    fields(raw, 'status cgroup mountinfo descriptors filter_sha256 netns_links')
    exact(raw['cgroup'], '0::' + LEAF + '\n', 'wrong_process_group')
    exact(raw['filter_sha256'], held['binaries']['filter_sha256'], 'wrong_filter')
    exact(raw['descriptors'], {'0': 'null', '1': 'bounded-pipe', '2': 'null',
                              '3': 'sealed-bios', '4': 'sealed-sector', '5': 'fixed-job'}, 'unsafe_fds')
    exact(raw['netns_links'], [dict(name='lo', up=False, addresses=[], routes=[])], 'network_enabled')
    status = {}
    text = raw['status']
    require(type(text) is str and len(text) <= 65536, 'bad_process_status')
    for line in text.splitlines():
        key, sep, value = line.partition(':')
        require(sep and key not in status, 'bad_process_status')
        status[key] = value.split()
    expected = dict(Uid=[str(WORKER)] * 4, Gid=[str(WORKER)] * 4, Groups=[], Umask=['0077'],
                    NoNewPrivs=['1'], Seccomp=['2'], Threads=['1'], NSpid=[str(pid), '1'])
    for tag in ('CapEff', 'CapPrm', 'CapAmb', 'CapInh', 'CapBnd'):
        expected[tag] = ['0000000000000000']
    # Только перечисленные строки /proc. Никаких командных строк или дополнительных полей в журнале.
    exact(status, expected, 'unsafe_process')
    mounts = {}
    text = raw['mountinfo']
    require(type(text) is str and len(text) <= 4096, 'bad_mountinfo')
    for line in text.splitlines():
        left, split, right = line.partition(' - ')
        source, fs = left.split(), right.split()
        # У самого mount нет shared/master и поддеревьев. ФС проверяется по отдельной привязке.
        require(split and len(source) == 6 and len(fs) == 3 and source[3] == '/'
                and re.fullmatch('[0-9]+ [0-9]+ [0-9]+:[0-9]+', ' '.join(source[:3]))
                and source[4] not in mounts, 'bad_mountinfo')
        mounts[source[4]] = [sorted(source[5].split(',')), fs[0], fs[1], sorted(fs[2].split(','))]
    # Нормализованная проекция mountinfo. Отклонить неизвестную точку, источник или разрешение.
    exact(mounts, {
        '/': [['nodev', 'nosuid', 'ro'], 'squashfs', 'runtime', ['ro']],
        '/dev': [['noexec', 'nosuid', 'ro'], 'tmpfs', 'tmpfs', ['ro']],
        '/proc': [['nodev', 'noexec', 'nosuid', 'ro'], 'proc', 'proc',
                  ['hidepid=invisible', 'ro', 'subset=pid']],
    }, 'unexpected_mount')


def running(data, held, binding):
    """Запертый до exec процесс и измеренная политика. Фиксировано даже назначение каждого FD."""
    fields(data, 'reservation binding cgroup pid uid gid executable_sha256 process namespaces isolation '
                 'guest permissions stop_owner linux')
    exact(data['reservation'], held, 'reservation_changed')
    exact(data['binding'], binding, 'wrong_delivery')
    group(data['cgroup'], held['cgroup_inode'], True)
    exact(data['pid'], data['cgroup']['procs'][0], 'wrong_pid')
    linux(data['linux'], data['pid'], held)
    exact([data['uid'], data['gid']], [WORKER, WORKER], 'wrong_worker')
    exact(data['executable_sha256'], held['binaries']['qemu_sha256'], 'wrong_executable')
    exact(data['stop_owner'], held['unit'], 'wrong_watchdog')
    spec = profile()
    for key in ('process', 'isolation', 'guest', 'permissions'):
        exact(data[key], spec[key], 'uncontained')
    ns = data['namespaces']
    fields(ns, ' '.join(held['namespaces']))
    for name, inode in ns.items():
        require(number(inode, 1) != held['namespaces'][name], 'host_namespace')


def termination(data, held, binding):
    fields(data, 'unit binding boot cgroup stopped_us cleanup_us resources')
    exact([data['unit'], data['binding'], data['boot']], [held['unit'], binding, held['boot']],
          'stale_stop')
    group(data['cgroup'], held['cgroup_inode'], False)
    elapsed = number(data['stopped_us'], 0) + number(data['cleanup_us'], 0)
    require(elapsed < PROFILE['stop_grace_s'] * 1_000_000, 'stop_timeout')
    exact(data['resources'], dict(open_fds=[], jobs=[], namespaces=[], mounts=[],
                                  group_removed=True, base_unchanged=True,
                                  job_discarded=True, reservation_retired=True), 'residue')


def success(data, held, binding):
    fields(data, 'termination runtime_sha256 binding exit_code eof worker_proof output_sha256 '
                 'memory_peak swap_peak pids_events memory_events elapsed_us')
    termination(data['termination'], held, binding)
    exact(data['binding'], binding, 'wrong_delivery')
    exact(data['runtime_sha256'], held['binaries']['runtime_sha256'], 'runtime_changed')
    exact(data['exit_code'], EXIT_OK, 'wrong_exit')
    exact(data['eof'], True, 'incomplete_reply')
    bridge.validate(data['worker_proof'], complete=True)
    number(data['memory_peak'], 1, int(LIMITS['memory.max']))
    number(data['swap_peak'], 0, 0)
    exact(event_values(data['pids_events']), {'max': 0}, 'pids_limit')
    exact(event_values(data['memory_events']),
          {'low': 0, 'high': 0, 'max': 0, 'oom': 0, 'oom_kill': 0, 'oom_group_kill': 0}, 'memory_limit')
    number(data['elapsed_us'], data['worker_proof']['elapsed_us'], PROFILE['wall_s'] * 1_000_000 - 1)
