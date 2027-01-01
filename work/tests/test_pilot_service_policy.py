"""Протокол наблюдения Linux на изолированных данных. Реальных операций с ядром нет."""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import patch

from service_helpers import ServiceCase, ledger, mock
import a27_policy as policy
import a27_witness as witness
import a27_ubuntu as ubuntu
import pilot_machine
from pilot_spec import Denied


class Observations(ServiceCase):
    def setUp(self):
        super().setUp()
        with ledger.storage(self.run_dir, create=True) as book:
            self.grant = book.grant
        self.host = mock.FixtureOS()
        self.before = self.host.inspect(self.grant)
        self.held = self.before['reservation']
        self.binding = 'e' * 64
        self.host.contain(self.held, self.binding)
        self.data = self.host.observe()

    def mutations(self, original, validate, changes):
        validate(original)
        for field, replacement in changes:
            with self.subTest(field=field):
                value = deepcopy(original)
                target = value
                *prefix, name = field.split('/')
                for part in prefix:
                    target = target[part]
                if replacement is None:
                    del target[name]
                else:
                    target[name] = replacement
                with self.assertRaises(Denied):
                    validate(value)

    def running(self, value):
        witness.running(value, self.held, self.binding)

    def test_operator_and_filter_firmware_cannot_be_substituted(self):
        self.mutations(self.held, lambda d: witness.reservation(d, self.grant, mock.pins()), (
            ('authorities/operator/uid', 0), ('authorities/worker', policy.SERVICE),
            ('authorities/supervisor', policy.WORKER), ('unit', 'other'), ('boot', 'old'),
            ('cgroup_inode', False), ('guard/pidfd', 1), ('guard/watchdog', False),
            ('guard/exclusive', False), ('guard/independent_collector', None),
            ('guard/owner_deadline', 123), ('guard/owner_active', False),
            ('guard/policy_sha256', 'wrong'), ('binaries/qemu_sha256', 'x'),
            ('binaries/bios_sha256', 'y'), ('binaries/image_sha256', 'z'),
            ('binaries/runtime_sha256', '1' * 64), ('binaries/filter_sha256', None),
            ('namespaces/net', None), ('namespaces/pid', 0), ('grant_sha256', 'other')))

    def test_empty_group_and_budget_before_arming(self):
        self.mutations(self.before, lambda d: witness.before(d, self.held), (
            ('cgroup/inode', 31028), ('cgroup/events', 'populated 1\nfrozen 0\n'),
            ('cgroup/path', '/system.slice'), ('cgroup/type', 'threaded'),
            ('cgroup/children', ['job']), ('cgroup/freeze', '1'), ('cgroup/procs', [8271]),
            ('cgroup/kill_access', 'client'), ('cgroup/writer', 'agent'),
            ('cgroup/limits/cpu.max', 'max 100000'), ('cgroup/limits/memory.max', 'max'),
            ('cgroup/limits/pids.max', '33'), ('cgroup/limits/memory.swap.max', '4096')))

    def test_exact_profile_and_no_fallback_or_extra_argument(self):
        self.assertEqual(self.data['guest']['argv'], pilot_machine.command(3, 4, 5))
        self.mutations(self.data, self.running, (
            ('binding', '0' * 64), ('reservation/unit', 'other'), ('pid', 2),
            ('cgroup/procs', [8271, 8272]), ('uid', policy.SERVICE), ('gid', 0),
            ('stop_owner', 'other'), ('executable_sha256', 'wrong'),
            ('guest/argv', pilot_machine.command(3, 4, 5) + ['-nic', 'user']),
            ('guest/argv', pilot_machine.command(4, 3, 5)), ('guest/memory_mib', 1024),
            ('guest/job_bytes', 1 << 30), ('guest/vcpu', True),
            ('process/cwd', '/home'), ('process/env', ['never-reveal']),
            ('process/tty', True), ('process/capabilities', ['SYS_ADMIN']),
            ('process/no_new_privs', False), ('process/seccomp', None),
            ('process/executable', 'PATH'), ('process/inherited_fds', []),
            ('isolation/devices', ['kvm', 'disk']), ('isolation/host_shares', ['/']),
            ('isolation/propagation', 'shared'), ('isolation/writable_paths', ['/tmp']),
            ('isolation/sockets', ['unix']), ('isolation/routes', ['default']),
            ('permissions/arbitrary_commands', True), ('permissions/network', 'proxy'),
            ('permissions/model_calls', 1), ('permissions/publish', True),
            ('permissions/delegations', 1), ('permissions/read_host_files', True),
            *((f'namespaces/{name}', inode) for name, inode in self.held['namespaces'].items())))

    def test_kernel_view_must_match_requested_security_policy(self):
        raw = self.data['linux']
        status, mounts = raw['status'], raw['mountinfo']
        self.mutations(self.data, self.running, (
            ('linux/cgroup', '0::/system.slice\n'), ('linux/descriptors/6', 'admin'),
            ('linux/descriptors/3', 'writeable'), ('linux/netns_links', []),
            ('linux/netns_links', [dict(name='lo', up=True, addresses=[], routes=[])]),
            ('linux/filter_sha256', 'other'), ('linux/status', status + 'NoNewPrivs:\t1\n'),
            ('linux/status', status + 'Secret:\tnever-reveal\n'),
            ('linux/mountinfo', mounts.replace('squashfs runtime', 'squashfs never-reveal')),
            ('linux/status', status.replace('CapBnd:\t0', 'CapBnd:\t1')),
            ('linux/status', status.replace('Seccomp:\t2', 'Seccomp:\t0')),
            ('linux/status', status.replace('NSpid:\t8271', 'NSpid:\t211')),
            ('linux/status', status.replace('Groups:\t', 'Groups:\t0')),
            ('linux/status', status.replace('Threads:\t1', 'Threads:\t2')),
            ('linux/status', status.replace('NoNewPrivs:\t1', 'NoNewPrivs:\t0')),
            ('linux/mountinfo', mounts.replace('ro,nosuid', 'rw,nosuid')),
            ('linux/mountinfo', mounts.replace(' - squashfs', ' shared:1 - squashfs')),
            ('linux/mountinfo', mounts.replace('hidepid=invisible', 'hidepid=off')),
            ('linux/mountinfo', mounts.replace('noexec,nodev', 'nodev')),
            ('linux/mountinfo', mounts + '40 10 9:1 / /home ro,nosuid - ext4 host ro\n')))

    def test_cgroup_counter_format_is_closed(self):
        for raw in ('populated 0', 'populated 0\npopulated 1\n', 'populated yes\n', '\n', 'k -1\n',
                    'a 1\r\n', 'max 0\n\n', 'a 1\n' * 1024, 'max 99999999999999999999\n', {}):
            with self.assertRaises(Denied):
                witness.event_values(raw)
        self.mutations(self.before, lambda d: witness.before(d, self.held), (
            ('cgroup/events', 'populated 0\n'), ('cgroup/events', 'populated 0\nfrozen 0\nignored 0\n')))

    def test_terminal_measurements_include_stop_residue_and_limits(self):
        self.simulate()
        with ledger.storage(self.run_dir) as book:
            receipt = book.read(ledger.RESULT)
            held = book.read(ledger.BURN)['reservation']
        self.mutations(receipt, lambda d: witness.success(d, held, receipt['binding']), (
            ('termination/unit', 'other'), ('termination/boot', 'old'), ('termination/binding', 'x'),
            ('termination/cgroup/procs', [8271]), ('termination/cgroup/events', 'populated 1\nfrozen 0\n'),
            ('termination/stopped_us', 15000000), ('termination/cleanup_us', 15000000),
            ('termination/resources/open_fds', [4]), ('termination/resources/mounts', ['/proc']),
            ('termination/resources/base_unchanged', False), ('termination/resources/group_removed', 1),
            ('termination/resources/reservation_retired', False), ('runtime_sha256', 'wrong'),
            ('exit_code', 0), ('eof', False), ('worker_proof/stopped', None),
            ('worker_proof/media_checked', False), ('worker_proof/cleaned', False),
            ('memory_peak', 805306369), ('swap_peak', 1), ('pids_events', 'max 1\n'),
            ('memory_events', receipt['memory_events'].replace('oom 0', 'oom 1')),
            ('elapsed_us', 120000000), ('extra', 'never-reveal')))

    def test_rejection_before_spawn_for_a_failed_platform_check(self):
        self.host = mock.FixtureOS()
        with patch.object(self.host, 'inspect', return_value=dict(self.before, cgroup={})), \
                patch.object(self.host, 'contain') as contain, patch.object(self.host, 'exchange') as exchange:
            with self.assertRaises(Denied):
                self.simulate(self.host)
            contain.assert_not_called()
            exchange.assert_not_called()
        self.assertFalse((self.slot / ledger.BURN).exists())

    def test_linux_release_is_a_narrow_candidate_only(self):
        os_release = b'NAME="Ubuntu"\nVERSION_ID="24.04"\nID=ubuntu\n'
        system = SimpleNamespace(sysname='Linux', machine='x86_64', release='6.8.0-101-generic')
        ubuntu.distribution(os_release, system)
        for raw in (b'ID=ubuntu\n', os_release + b'ID=ubuntu\n', os_release.replace(b'ubuntu', b'other'),
                    os_release.replace(b'24.04', b'22.04')):
            with self.assertRaises(Denied):
                ubuntu.distribution(raw, system)
        for name, value in (('release', '6.7.0'), ('release', 'unknown'), ('machine', 'aarch64'),
                            ('sysname', 'Other')):
            with patch.object(system, name, value), self.assertRaises(Denied):
                ubuntu.distribution(os_release, system)
