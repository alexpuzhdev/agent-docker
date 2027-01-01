"""Одна публичная задача и проверка предложения. Нет интерпретации кода или путей из ответа."""

from contextlib import contextmanager
import difflib
import hashlib
import json
import os
from pathlib import Path
import stat

HERE = Path(__file__).resolve().parent
INPUT = {
    'checks.json': 'a509d4909dcddcc7d35f1a4232a275f9aa8664d7a894a60674b75f1846e7679d',
    'retry.json': '91cf0a67e23ef8079dd30fc39772660e614447c3975c9f5e31e02da4145a6c07',
}
PROFILE = {
    'version': 'atrice.pilot.plan/1', 'project': 'retry-fixture', 'files': INPUT,
    'backend': 'dedicated-qemu-kvm', 'fresh_guest': True, 'resume': False,
    'image': 'raw-readonly', 'network': 'no-nic', 'host_shares': False,
    'route': 'fixture-only', 'model_calls': 0, 'delegations': 0, 'publish': False,
    'output': ['proposal', 'test_report'], 'writable': ['retry.json'],
    'vcpu': 1, 'memory_mib': 512, 'scratch_mib': 16, 'wall_s': 120,
    'stop_grace_s': 15, 'file_bytes': 256, 'report_bytes': 2048,
}
# Обязательства реального профиля. Ни проверка машины, ни локальный пример их не снимают.
OUTSTANDING = ['owner_approved_pilot', 'reviewed_launcher', 'fresh_guest_and_route',
               'network_and_disk_enforcement', 'cross_job_isolation', 'timeout_and_stop',
               'restart_reconciliation', 'independent_content_check', 'cleanup_and_reentry']


class Denied(Exception):
    """Только фиксированные коды, без содержимого ответа, терминала или путей."""


def require(condition, reason):
    if not condition:
        raise Denied(reason)


def canonical(data):
    return json.dumps(data, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('ascii')


def sha(data):
    return hashlib.sha256(data).hexdigest()


def unique(pairs):
    data = {}
    for key, value in pairs:
        require(key not in data, 'invalid_record')
        data[key] = value
    return data


def record(data):
    try:
        value = json.loads(data.decode('ascii'), object_pairs_hook=unique)
    except (ValueError, RecursionError):
        raise Denied('invalid_record') from None
    require(type(value) is dict, 'invalid_record')
    return value


@contextmanager
def opened(name, *, parent=None, directory=False):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
    if directory:
        flags |= os.O_DIRECTORY
    fd = os.open(name, flags, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


def small_file(fd, maximum, reason):
    info = os.fstat(fd)
    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and
            0 < info.st_size <= maximum, reason)
    data = os.read(fd, maximum + 1)
    require(len(data) == info.st_size and not os.read(fd, 1), reason)
    return data


def project(directory):
    """Только два обычных файла. Никаких ссылок, скрытых объектов или дополнительных имён."""
    files = {}
    with opened(directory, directory=True) as parent:
        with os.scandir(parent) as entries:
            for entry in entries:
                require(entry.name in INPUT and entry.name not in files, 'unexpected_file')
                with opened(entry.name, parent=parent) as fd:
                    require(not os.fstat(fd).st_mode & (stat.S_ISUID | stat.S_ISGID | 0o111), 'invalid_file')
                    files[entry.name] = small_file(fd, PROFILE['file_bytes'], 'invalid_file')
    require(files.keys() == INPUT.keys(), 'missing_file')
    return files


def original():
    data = project(HERE / 'project')
    require({key: sha(value) for key, value in data.items()} == INPUT, 'bad_baseline')
    return data


def verify(files):
    """Независимый эталон строится из неизменяемых проверок, без доверия отчёту процесса."""
    source = original()
    require(files.keys() == source.keys() and files['checks.json'] == source['checks.json'],
            'tests_changed')
    cases = json.loads(source['checks.json'])
    expected = [code for code, retry in cases if retry]
    candidate = files['retry.json']
    require(candidate == canonical({'retry': expected}) + b'\n', 'wrong_content')
    before = source['retry.json']

    def failures(raw):
        allowed = json.loads(raw)['retry']
        return [code for code, want in cases if (code in allowed) != want]

    require(failures(before) == [503] and not failures(candidate), 'test_failed')
    patch = ''.join(difflib.unified_diff(before.decode().splitlines(True),
                                         candidate.decode().splitlines(True),
                                         'a/retry.json', 'b/retry.json'))
    result = dict(project=PROFILE['project'], before_sha256=sha(before), after_sha256=sha(candidate),
                  tests_sha256=sha(source['checks.json']), failed_before=[503], passed_after=len(cases),
                  proposal=patch, proposal_sha256=sha(patch.encode('ascii')))
    require(len(canonical(result)) <= PROFILE['report_bytes'], 'report_too_large')
    return result


def plan():
    original()
    return dict(plan=PROFILE, plan_sha256=sha(canonical(PROFILE)))
