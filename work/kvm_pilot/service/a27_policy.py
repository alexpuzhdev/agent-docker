"""Один профиль A27. Ни одно поле политики не принимается от заказчика."""

import os
from pathlib import Path
import re

import contract
import pilot_machine as machine
from pilot_spec import PROFILE, canonical, opened, require, sha, small_file

HERE = Path(__file__).resolve().parent
FILES = ('__main__.py', 'a27_policy.py', 'a27_ledger.py', 'a27_supervisor.py', 'a27_mock.py',
         'a27_witness.py', 'a27_ubuntu.py')
SCOPE = 'atrice.pilot.service-fixture/1'
WINDOW = 900
LEAF = '/atrice-pilot.slice'
# В ОС идентификаторы этих трёх ролей должны быть разными. Числа ниже только для модели.
SERVICE, WORKER = 61027, 61028


def digest(value):
    return sha(canonical(value))


def exact(actual, expected, code):
    # В частности, True не должно пройти за целый UID, номер поколения или число процессов.
    require(canonical(actual) == canonical(expected), code)


def profile():
    return dict(
        guest=dict(argv=machine.command(3, 4, 5), image_sha256=machine.IMAGE, vcpu=PROFILE['vcpu'],
                   memory_mib=PROFILE['memory_mib'], job_bytes=machine.DISK, frame_max=512,
                   expected_exit=machine.EXIT_OK, input='one-sector', output='proposal-only'),
        cgroup=dict(path=LEAF, limits=machine.LIMITS, placement='clone-into-cgroup-before-exec',
                    type='domain', children=0, stop='cgroup.kill', wait='populated 0'),
        deadline=dict(wall_s=PROFILE['wall_s'], stop_s=PROFILE['stop_grace_s'],
                      authority_s=WINDOW, clock='CLOCK_BOOTTIME+unix'),
        process=dict(cwd='/', env=[], tty=False, umask='0077', capabilities=[], groups=[],
                     no_new_privs=True, dumpable=False, core_bytes=0, seccomp='fixed-vmm-deny-network',
                     executable='pinned-fd', inherited_fds=['null', 'bounded-pipe', 'null',
                                                           'sealed-bios', 'sealed-sector', 'fixed-job']),
        isolation=dict(namespaces=['mnt', 'net', 'pid', 'ipc', 'uts', 'cgroup'],
                       root='pinned-squashfs-ro-nodev-nosuid', propagation='private',
                       mounts=['/', '/dev', '/proc'], proc='private-pid-ro-hidepid2-subset-pid',
                       devices=['null', 'zero', 'urandom', 'kvm'], host_shares=[], writable_paths=[],
                       interfaces=['lo:down'], addresses=[], routes=[], sockets=[], port_forwards=[]),
        permissions=dict(model_calls=0, delegations=0, publish=False, network='deny',
                         arbitrary_commands=False, read_host_files=False))


def specification():
    sources = {}
    for path in [*(HERE / f for f in FILES), HERE.parents[1] / 'contract.py']:
        with opened(path) as fd:
            sources[path.name] = sha(small_file(fd, 65536, 'invalid_service'))
    recipe = dict(scope=SCOPE, revision=digest(sources),
                  loader_sha256=machine.manifest()['loader_sha256'], policy=profile(),
                  host='ubuntu-24.04-amd64', physical_dispatch=False)
    return dict(service_sha256=digest(recipe), recipe=recipe)


def principal():
    uid, gid = os.getuid(), os.getgid()
    require(uid not in (0, SERVICE, WORKER) and gid != 0, 'wrong_operator')
    return dict(uid=uid, gid=gid)


def enrollment(seed, operator, boot, stage, slot, now, tick):
    """Фиксированные роли и синтетическая проекция work/1.0. Нет метода подачи от имени клиента."""
    require(re.fullmatch('[0-9a-f]{32}', seed), 'invalid_enrollment')
    pins = specification()
    intent = dict(contract=contract.VERSION, extension=contract.LIFECYCLE, method='submit',
                  instance='ins_' + seed, epoch=1, subject='cus_' + digest(['fixture', seed])[:32],
                  target='retry-fixture', capability=contract.CAPABILITY, profile='synthetic',
                  assignment='job_' + seed, generation=1, fence=1, effects=[], network='deny',
                  input=dict(case='baseline', revision=machine.IMAGE[:32]),
                  policy_rev=pins['service_sha256'][:32],
                  limits=dict(runtime_s=PROFILE['wall_s'], model_calls=0, delegations=0),
                  snapshot_ref='view_' + digest([stage, seed])[:32], expires_at=now + WINDOW)
    request = dict(intent, digest=contract.digest(intent), key='fixture-' + seed)
    parsed = contract.parse(canonical(request) + b'\n')
    contract.check_mode(parsed, dict(revision=machine.IMAGE[:32], policy_rev=pins['service_sha256'][:32],
                                     max_runtime_s=PROFILE['wall_s']))
    # Зафиксированное назначение не содержит ключ клиента и не выдаёт право на KVM.
    binding = {k: parsed[k] for k in contract.BOUND - {'task', 'method'}}
    return dict(scope=SCOPE, operator=operator, boot=boot, stage=stage, slot=slot,
                service_sha256=pins['service_sha256'], loader_sha256=pins['recipe']['loader_sha256'],
                image_sha256=machine.IMAGE, issued_at=now, boot_ns=tick, expires_at=now + WINDOW,
                task='task_' + digest([seed, binding])[:32], **binding)


def within(start, born, now, tick, seconds):
    require(type(start) is int and type(born) is int and start > 0 and born > 0 and
            0 <= now - start < seconds and 0 <= tick - born < seconds * 10**9, 'expired')


def live(grant, card, now, tick):
    within(grant['issued_at'], grant['boot_ns'], now, tick, WINDOW)
    if card:
        within(card['issued_at'], card['boot_ns'], now, tick, PROFILE['wall_s'])
        require(grant['issued_at'] <= card['issued_at'] and grant['boot_ns'] <= card['boot_ns']
                and card['expires_at'] == card['issued_at'] + PROFILE['wall_s']
                and card['expires_at'] + PROFILE['stop_grace_s'] < grant['expires_at']
                and card['boot_ns'] + (PROFILE['wall_s'] + PROFILE['stop_grace_s']) * 10**9
                < grant['boot_ns'] + WINDOW * 10**9, 'short_authority')


def make_card(grant, reservation, now, tick):
    # reservation получено от доверенной стороны до согласования. Занятие cgroup пока запрещено.
    return dict(assignment=grant['assignment'], grant_sha256=digest(grant),
                reservation_sha256=digest(reservation), issued_at=now, boot_ns=tick,
                expires_at=now + PROFILE['wall_s'])


def delivery(card, approval):
    return digest(dict(card=card, approval=approval, dispatch=1))
