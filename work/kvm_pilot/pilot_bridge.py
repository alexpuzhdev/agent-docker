"""Доставка только подставному процессу. Нет пути от argv машины к запуску ОС."""

from contextlib import contextmanager
import errno
import fcntl
import os
import re
import resource
import select
import subprocess
import sys
import time

from pilot_machine import EXIT_OK, MOCK_ROM, command, deliver, media, response
from pilot_spec import HERE, PROFILE, canonical, require, sha

MOCK_S = 5
TICK = 0.05
MAX_FRAME = 512
STOP_S = PROFILE['stop_grace_s']


def clock():
    # В отличие от CLOCK_MONOTONIC учитывает приостановку хоста.
    return time.clock_gettime(time.CLOCK_BOOTTIME)


@contextmanager
def ordered(fd, *, withdrawing=False):
    """Отзыв и выдача одного байта упорядочены на каталоге попытки, без ожидания гостя."""
    until = clock() + (1 if withdrawing else 0)
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except BlockingIOError:
            require(clock() < until, 'delivery_busy')
            time.sleep(0.005)
    try:
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)


def restrictions(pid):
    require(os.getsid(pid) == os.getpgid(pid) == pid, 'unsafe_session')
    with open(f'/proc/{pid}/status', 'rb') as status:
        raw = status.read(65537)
    for name, value in ((b'NoNewPrivs', b'1'), (b'Seccomp', b'2'), (b'Threads', b'1'),
                        (b'CapEff', b'0+'), (b'CapPrm', b'0+'), (b'CapAmb', b'0+'), (b'CapInh', b'0+')):
        require(re.search(b'^' + name + rb':\s+' + value + b'$', raw, re.M), 'unsafe_process')
    for kind, limit in ((resource.RLIMIT_CPU, 2), (resource.RLIMIT_AS, 64 << 20),
                        (resource.RLIMIT_CORE, 0), (resource.RLIMIT_FSIZE, 256),
                        (resource.RLIMIT_NOFILE, 3)):
        require(resource.prlimit(pid, kind) == (limit, limit), 'unsafe_limits')


def spawn(fds):
    # Исполняется исключительно поставляемая модель процесса. Даже argv[0] QEMU — данные.
    return subprocess.Popen([sys.executable, '-I', '-B', '-S', str(HERE / 'fake_qemu.py'), *command(*fds)],
                            cwd='/', env={}, close_fds=True, pass_fds=fds, start_new_session=True,
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            bufsize=0)


def exchange(proc, fds, binding, guard, deadline, proof, journal):
    def tick():
        guard()
        left = deadline - clock()
        require(left > 0, 'delivery_timeout')
        return min(left, TICK)

    def read(limit):
        fd = proc.stdout.fileno()
        while not select.select([fd], [], [], tick())[0]:
            pass
        return os.read(fd, limit)

    expected = b'ARM1' + bytes.fromhex(sha(canonical(command(*fds))))
    received = b''
    while len(received) < len(expected):
        part = read(len(expected) - len(received))
        require(part, 'no_handshake')
        received += part
    require(received == expected, 'wrong_argv')
    restrictions(proc.pid)
    proof['armed'] = True
    with ordered(journal):
        tick()
        proof['delivery_attempted'] = True
        deliver(fds, binding)
        tick()
        require(proc.stdin.write(b'\x01') == 1, 'lost_delivery')
    proc.stdin.close()
    output = b''
    while True:
        part = read(MAX_FRAME + 1 - len(output))
        if not part:
            break
        output += part
        require(len(output) <= MAX_FRAME, 'oversized_frame')
    while proc.poll() is None:
        try:
            proc.wait(timeout=tick())
        except subprocess.TimeoutExpired:
            pass
    tick()
    require(proc.returncode == EXIT_OK, 'abnormal_exit')
    return output


def group_empty(leader):
    try:
        os.killpg(leader, 0)  # Только проверка, никого не останавливаем по сохранённому PID.
    except ProcessLookupError:
        return True
    except OSError:
        pass
    return False


def finish(proc, proof):
    start = clock()
    try:
        if proc.poll() is None:
            # Только собственный живой дочерний процесс. После seal() создать потомков нельзя.
            proc.kill()
        proc.wait(timeout=STOP_S)
        if group_empty(proc.pid):
            duration = clock() - start
            if 0 <= duration < STOP_S:
                proof.update(stopped=True, stop_us=int(duration * 1_000_000))
    finally:
        proc.stdin.close()
        proc.stdout.close()


def closed(fd):
    try:
        os.fstat(fd)
    except OSError as exc:
        return exc.errno == errno.EBADF
    return False


def evidence():
    return dict(armed=False, delivery_attempted=False, stopped=None, media_checked=False,
                cleaned=False, stop_us=None, elapsed_us=None)


def validate(proof, *, complete):
    """Неполные свидетельства пригодны только для восстановления неизвестного исхода."""
    require(type(proof) is dict and proof.keys() == evidence().keys(), 'invalid_proof')
    for key in ('armed', 'delivery_attempted', 'media_checked', 'cleaned'):
        require(type(proof[key]) is bool and (not complete or proof[key]), 'invalid_proof')
    require(proof['stopped'] is True or (not complete and proof['stopped'] is None), 'invalid_proof')
    require((not proof['delivery_attempted'] or proof['armed']) and
            (not proof['cleaned'] or proof['stopped']) and
            (not proof['media_checked'] or proof['delivery_attempted']), 'invalid_proof')
    for key, limit in (('stop_us', STOP_S), ('elapsed_us', MOCK_S)):
        value = proof[key]
        require((not complete and value is None) or
                (type(value) is int and 0 <= value < limit * 1_000_000), 'invalid_proof')
    require((proof['stop_us'] is not None) == (proof['stopped'] is True), 'invalid_proof')
    if proof['elapsed_us'] is not None:
        require(proof['stopped'] and proof['stop_us'] <= proof['elapsed_us'], 'invalid_proof')


def simulate(image, binding, guard, proof, journal):
    """Не доверяем возврату из wait без проверки группы, носителей, срока и содержимого."""
    start = clock()
    deadline = start + MOCK_S
    fds = ()
    try:
        with media(MOCK_ROM, image, binding) as fds:
            guard()
            require(clock() < deadline, 'delivery_timeout')
            proc = spawn(fds)
            try:
                frame = exchange(proc, fds, binding, guard, deadline, proof, journal)
            finally:
                finish(proc, proof)
            require(proof['stopped'] is True, 'stop_unknown')
        proof['media_checked'] = True
    finally:
        proof['cleaned'] = bool(fds) and proof['stopped'] is True and all(closed(fd) for fd in fds)
    require(proof['cleaned'], 'cleanup_unknown')
    report = response(binding, frame)
    guard()
    duration = clock() - start
    require(0 <= duration < MOCK_S, 'delivery_timeout')
    proof['elapsed_us'] = int(duration * 1_000_000)
    return report
