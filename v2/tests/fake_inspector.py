"""Подставной процесс разбора для регрессий пула (тот же протокол, что --serve).

Обычные версии разбирает настоящий audit_inspect.inspect_blob. Маркер в
содержимом включает отказ: FAULT:HANG — зависание, FAULT:CRASH — аварийное
завершение, FAULT:SPIN — бесконечный цикл (снимается лимитом процессора),
FAULT:GARBAGE — не JSON, FAULT:HUGE — заявленный ответ больше лимита,
FAULT:EXTRA — лишние байты после ответа, FAULT:SEQUENCE — чужой номер ответа.

    fake_inspector.py <каталог v2/host> <секунд процессора на версию>
"""

import json
import os
import struct
import sys
import time

sys.path.insert(0, sys.argv[1])
import audit_inspect  # noqa: E402

FRAME = struct.Struct('>QQ')
RESPONSE = struct.Struct('>Q')


def respond(payload: bytes) -> None:
    sys.stdout.buffer.write(payload)
    sys.stdout.buffer.flush()


def main() -> None:
    cpu_per_file = int(sys.argv[2])
    source = sys.stdin.buffer
    while True:
        header = source.read(FRAME.size)
        if not header:
            return
        size, sequence = FRAME.unpack(header)
        data = source.read(size)
        audit_inspect.limit_cpu(cpu_per_file)
        if b'FAULT:HANG' in data:
            time.sleep(3600)
        if b'FAULT:CRASH' in data:
            os._exit(9)
        if b'FAULT:SPIN' in data:
            while True:
                pass
        body = json.dumps({**audit_inspect.inspect_blob(data).to_json(), 'sequence': sequence}).encode()
        if b'FAULT:GARBAGE' in data:
            respond(RESPONSE.pack(8) + b'not-json')
        elif b'FAULT:HUGE' in data:
            respond(RESPONSE.pack(1 << 40))
        elif b'FAULT:EXTRA' in data:
            respond(RESPONSE.pack(len(body)) + body + b'junk')
        elif b'FAULT:SEQUENCE' in data:
            other = json.dumps({**json.loads(body), 'sequence': sequence + 1}).encode()
            respond(RESPONSE.pack(len(other)) + other)
        else:
            respond(RESPONSE.pack(len(body)) + body)


if __name__ == '__main__':
    main()
