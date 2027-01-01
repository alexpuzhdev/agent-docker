"""Журнал одной локальной проверки загрузчика. Нет выбора исполнителя или импорта задач."""

from contextlib import contextmanager
import os
from pathlib import Path
import re
import secrets
import stat
import time

import pilot_bridge as bridge
import pilot_host
from pilot_lab import JOURNAL, persist, private, session
from pilot_machine import IMAGE, READ_SEALS, check_medium, manifest, medium
from pilot_review import DECISION_S, simulate_card, terminal
from pilot_spec import HERE, PROFILE, Denied, canonical, opened, original, record, require, sha, small_file, verify

SCOPE = 'atrice.loader.simulation/1'
TRIAL = 'attempt'
WITHDRAW = 'withdrawn'


@contextmanager
def stage(path):
    path = Path(path).absolute()
    require(path == path.resolve() and not path.is_relative_to(HERE.parents[1]), 'private_state_required')
    with opened(path, directory=True) as root:
        private(root, 0o700)
        yield path, root


def same_directory(path, fd):
    private(fd, 0o700)
    require(os.path.samestat(os.stat(path, follow_symlinks=False), os.fstat(fd)), 'stage_changed')


def preflight(path, root):
    same_directory(path, root)
    require(pilot_host.unprivileged(), 'unprivileged_required')
    meta = os.stat('base.raw', dir_fd=root, follow_symlinks=False)
    require(stat.S_ISREG(meta.st_mode) and meta.st_size == 512, 'wrong_image')
    with opened('base.raw', parent=root) as fd:
        private(fd, 0o400)
        image = small_file(fd, 512, 'wrong_image')
        require(sha(image) == IMAGE and os.path.samestat(meta, os.fstat(fd)), 'wrong_image')
    return image, sha(canonical([os.getuid(), os.getgid(), os.fstat(root).st_dev, os.fstat(root).st_ino,
                                 meta.st_dev, meta.st_ino, meta.st_ctime_ns]))


def card_for(path, root, fd, trial, issued, born):
    same_directory(path / TRIAL, fd)
    _, instance = preflight(path, root)
    spec = manifest()
    return dict(scope=SCOPE, trial=trial, instance=instance, epoch=pilot_host.boot(),
                generation=1, fence=1, target='fake-qemu', publish=False, issued_at=issued,
                boot_ns=born, expires_at=issued + PROFILE['wall_s'], image_sha256=IMAGE,
                plan_sha256=spec['recipe']['plan_sha256'], loader_sha256=spec['loader_sha256'])


def stamp():
    return int(time.time()), time.clock_gettime_ns(time.CLOCK_BOOTTIME)


def valid_time(card, decision=False):
    now, tick = stamp()
    budget = DECISION_S if decision else PROFILE['wall_s']
    require(0 <= now - card['issued_at'] < budget
            and 0 <= tick - card['boot_ns'] < budget * 10**9, 'expired')
    return now


def check_files(fd):
    with os.scandir(fd) as items:
        for item in items:
            require(item.name != WITHDRAW, 'withdrawn')
            require(item.name == JOURNAL, 'unexpected_residue')


def read_receipt(fd):
    with opened(JOURNAL, parent=fd) as file:
        private(file, 0o600)
        data = record(small_file(file, 4096, 'invalid_receipt'))
    checksum = data.pop('receipt_sha256', None)
    require(checksum == sha(canonical(data)) and data.keys() == {
        'card', 'state', 'approved_at', 'binding', 'proof', 'report_sha256'}, 'invalid_receipt')
    card = data['card']
    require(type(card) is dict and card.get('scope') == SCOPE
            and type(card.get('trial')) is str and re.fullmatch('mock_[0-9a-f]{32}', card['trial'])
            and type(card.get('issued_at')) is int and type(card.get('boot_ns')) is int, 'invalid_receipt')
    return data, checksum


def guard(path, root, fd, expected, decision=False):
    card = expected['card']
    require(canonical(card) == canonical(card_for(path, root, fd, card['trial'], card['issued_at'],
                                                   card['boot_ns'])), 'binding_changed')
    data, _ = read_receipt(fd)
    require(canonical(data) == canonical(expected), 'receipt_changed')
    check_files(fd)
    now = valid_time(card, decision)
    require(expected['approved_at'] is None or expected['approved_at'] <= now, 'expired')
    return now


def binding_for(card, approved):
    return sha(canonical(dict(card=card, approved_at=approved, delivery=1)))


def recover(path, root, fd):
    data, checksum = read_receipt(fd)
    card, state, proof = data['card'], data['state'], data['proof']
    require(state in ('waiting', 'rejected', 'unknown', 'verified'), 'invalid_receipt')
    bridge.validate(proof, complete=state == 'verified')
    approved = data['approved_at']
    if state in ('waiting', 'rejected'):
        require(approved is None and data['binding'] is None and proof == bridge.evidence(), 'invalid_receipt')
    else:
        require(type(approved) is int and 0 <= approved - card['issued_at'] < DECISION_S and
                data['binding'] == binding_for(card, approved), 'invalid_receipt')
    result = dict(scope=SCOPE, trial=card['trial'], state=state, retry=False, receipt_sha256=checksum,
                  proof=proof, effect={'verified': 'completed', 'unknown': 'unknown'}.get(state, 'not_started'))
    if state != 'verified':
        require(data['report_sha256'] is None, 'invalid_receipt')
        return result
    try:
        # Не возвращаем текст из журнала. Вычисляем единственное допустимое предложение заново.
        expected = verify({**original(), 'retry.json': b'{"retry":[429,503]}\n'})
        require(sha(canonical(expected)) == data['report_sha256'], 'invalid_receipt')
        with bridge.ordered(fd):
            guard(path, root, fd, data)
    except (Denied, OSError):
        result['state'] = 'withheld'
    else:
        result['report'] = expected
    return result


def simulate(path, root):
    terminal()
    # До появления карточки проверяем исполнителя, носитель и поддержку запрета исполнения memfd.
    image, _ = preflight(path, root)
    with medium('probe', b'x', 1, READ_SEALS) as probe:
        check_medium(probe, b'x', 1, READ_SEALS)
    with session(path / TRIAL, create=True) as fd:
        card = card_for(path, root, fd, 'mock_' + secrets.token_hex(16), *stamp())
        data = dict(card=card, state='waiting', approved_at=None, binding=None,
                    proof=bridge.evidence(), report_sha256=None)
        persist(fd, data)
        choice = simulate_card(card)
        approved = guard(path, root, fd, data, decision=True)
        if not choice:
            persist(fd, dict(data, state='rejected'))
            return recover(path, root, fd)
        # Единственный барьер доставки. Даже после потери ответа здесь нет обратного перехода.
        binding = binding_for(card, approved)
        data.update(state='unknown', approved_at=approved, binding=binding)
        persist(fd, data)
        proof = bridge.evidence()
        try:
            report = bridge.simulate(image, bytes.fromhex(binding), lambda: guard(path, root, fd, data), proof, fd)
            guard(path, root, fd, data)
            bridge.validate(proof, complete=True)
        except (Exception, KeyboardInterrupt):
            # Не перетираем запись другой ревизии. Отсутствие записи запрещает автоматический повтор.
            current, _ = read_receipt(fd)
            if canonical(current) == canonical(data):
                persist(fd, dict(data, proof=proof))
            raise
        persist(fd, dict(data, state='verified', proof=proof, report_sha256=sha(canonical(report))))
        return recover(path, root, fd)


def local(operation, directory):
    with stage(directory) as (path, root):
        if operation == 'loader-test':
            return simulate(path, root)
        with session(path / TRIAL, create=False) as fd:
            if operation == 'loader-status':
                return recover(path, root, fd)
            require(operation == 'loader-withdraw', 'usage')
            with bridge.ordered(fd, withdrawing=True):
                same_directory(path / TRIAL, fd)
                data, _ = read_receipt(fd)
                flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW
                try:
                    marker = os.open(WITHDRAW, flags, 0o600, dir_fd=fd)
                except FileExistsError:
                    pass
                else:
                    try:
                        os.fsync(marker)
                    finally:
                        os.close(marker)
                os.fsync(fd)
            return dict(scope=SCOPE, trial=data['card']['trial'], state='withdraw_requested',
                        retry=False, stopped=None)
