"""Только синтетическая ОС. Все данные Linux, кроме proof реального подставного процесса, вымышлены."""

import copy

from a27_ledger import STOP
from a27_policy import LEAF, SERVICE, WORKER, digest, exact, profile
import pilot_bridge as bridge
import pilot_machine as machine
from pilot_spec import require, sha


def pins():
    return dict(qemu_sha256=sha(b'NOT AN EXECUTABLE'), bios_sha256=sha(machine.MOCK_ROM),
                image_sha256=machine.IMAGE, runtime_sha256=sha(b'NO ROOT FS'),
                filter_sha256=sha(b'NO KERNEL POLICY'))


def cgroup(held, occupied):
    return dict(inode=held['cgroup_inode'], path=LEAF, type='domain', children=[],
                limits=dict(machine.LIMITS), events='populated %d\nfrozen 0\n' % int(occupied),
                procs=[8271] if occupied else [], freeze='0', kill_access='supervisor-only',
                writer='supervisor-only')


def observations(held):
    """Синтетические строки форматов Linux. Не читаем процессы хоста и не создаём пространств имён."""
    uid = '\t'.join([str(WORKER)] * 4)
    return dict(
        cgroup='0::/atrice-pilot.slice\n', filter_sha256=held['binaries']['filter_sha256'],
        status=('Umask:\t0077\nUid:\t' + uid + '\nGid:\t' + uid +
                '\nGroups:\t\nNSpid:\t8271\t1\nThreads:\t1\nNoNewPrivs:\t1\nSeccomp:\t2\n' +
                ''.join(f'Cap{key}:\t0000000000000000\n' for key in ('Inh', 'Prm', 'Eff', 'Bnd', 'Amb'))),
        mountinfo=('10 1 7:0 / / ro,nosuid,nodev - squashfs runtime ro\n'
                   '11 10 0:1 / /dev ro,nosuid,noexec - tmpfs tmpfs ro\n'
                   '12 10 0:2 / /proc ro,nosuid,noexec,nodev - proc proc ro,hidepid=invisible,subset=pid\n'),
        descriptors={'0': 'null', '1': 'bounded-pipe', '2': 'null',
                     '3': 'sealed-bios', '4': 'sealed-sector', '5': 'fixed-job'},
        netns_links=[dict(name='lo', up=False, addresses=[], routes=[])])


class FixtureOS:
    """Единственный исполнитель в сценарии simulate. Нет выбора команды или внешнего плагина."""

    def __init__(self):
        self.held = None
        self.binding = None
        self.worker = bridge.evidence()
        self.started = None
        self.active = False

    def inspect(self, grant):
        if self.held is None:
            self.held = dict(boot=grant['boot'], grant_sha256=digest(grant),
                             unit=digest(['unit', grant['task'], grant['instance']]),
                             cgroup_inode=31027, binaries=pins(),
                             authorities=dict(operator=dict(grant['operator']),
                                              supervisor=SERVICE, worker=WORKER),
                             namespaces={k: i + 1000 for i, k in
                                         enumerate(profile()['isolation']['namespaces'])},
                             guard=dict(policy_sha256=digest(profile()), pidfd=True, watchdog=True,
                                        independent_collector=True, owner_active=True, exclusive=True,
                                        owner_deadline=grant['expires_at']))
        return dict(reservation=copy.deepcopy(self.held), cgroup=cgroup(self.held, False))

    def contain(self, held, binding):
        exact(self.held, held, 'wrong_reservation')
        require(self.binding is None, 'already_armed')
        self.binding = binding
        self.active = True
        self.started = bridge.clock()

    def observe(self):
        require(self.active, 'not_armed')
        spec = profile()
        return dict(reservation=copy.deepcopy(self.held), binding=self.binding,
                    cgroup=cgroup(self.held, True), pid=8271, uid=WORKER, gid=WORKER,
                    executable_sha256=self.held['binaries']['qemu_sha256'], process=spec['process'],
                    namespaces={k: v + 1000 for k, v in self.held['namespaces'].items()},
                    isolation=spec['isolation'], guest=spec['guest'], permissions=spec['permissions'],
                    stop_owner=self.held['unit'], linux=observations(self.held))

    def exchange(self, image, binding, guard, journal):
        require(self.active and binding == self.binding and self.worker == bridge.evidence(),
                'duplicate_or_stale')
        # Единственный фактический подпроцесс — прежний загрузчик с fake_qemu.py.
        # Он создаёт носители, проверяет seccomp и вызывает guard до и внутри барьера передачи.
        return bridge.simulate(image, bytes.fromhex(binding), guard, self.worker, journal)

    def stop(self, book, held, binding):
        # Никаких сигналов по сохранённому PID. Без свидетельства моста нельзя утверждать остановку.
        require(self.active and binding == self.binding and self.worker['stopped'] is True and
                self.worker['cleaned'] is True, 'stop_unconfirmed')
        exact(held, self.held, 'stale_stop')
        self.active = False
        evidence = dict(unit=held['unit'], boot=held['boot'], binding=binding,
                        cgroup=cgroup(held, False), stopped_us=self.worker['stop_us'], cleanup_us=0,
                        resources=dict(open_fds=[], jobs=[], mounts=[], namespaces=[], group_removed=True,
                                       base_unchanged=True, job_discarded=True, reservation_retired=True))
        # В физическом профиле эту запись обязан сделать независимый наблюдатель.
        book.once(STOP, evidence)
        return evidence

    def receipt(self, stopped, report):
        return dict(termination=stopped, runtime_sha256=self.held['binaries']['runtime_sha256'],
                    binding=self.binding, exit_code=machine.EXIT_OK, eof=True,
                    worker_proof=dict(self.worker), output_sha256=digest(report),
                    memory_peak=32 << 20, swap_peak=0, pids_events='max 0\n',
                    memory_events='low 0\nhigh 0\nmax 0\noom 0\noom_kill 0\noom_group_kill 0\n',
                    elapsed_us=int((bridge.clock() - self.started) * 1_000_000))
