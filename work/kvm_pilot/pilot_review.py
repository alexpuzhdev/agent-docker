"""Решение в локальном терминале владельца. Ни один ответ не разрешает запуск ВМ."""

from datetime import datetime, timezone
import os
import secrets
import select
import sys
import time

from pilot_spec import canonical, require, sha

DECISION_S = 60


def terminal():
    require(os.isatty(0) and os.isatty(2) and os.ttyname(0) == os.ttyname(2), 'tty_required')


def decide(card, *, rehearsal):
    terminal()
    verb = 'REHEARSE' if rehearsal else 'REVIEW'
    scope = ('Синтетическая репетиция. Одна локальная копия, один тест, только предложение патча.'
             if rehearsal else 'Просмотр готовности отдельного хоста. Запуск и выдача прав закрыты.')
    print('Atrice ·', scope, file=sys.stderr)
    print('Без ВМ, внешних моделей, публикаций и изменений репозитория.', file=sys.stderr)
    profile = card['plan']
    print('Проект', profile['project'], '· проверка политики повторов · меняется только копия retry.json',
          file=sys.stderr)
    if rehearsal:
        print('Попытка', card['trial'], '· процесс Linux, seccomp, до', card['worker_wall_s'],
              'с · выход до', profile['file_bytes'], 'байт', file=sys.stderr)
        print('SHA-256 процесса', card['worker_sha256'], file=sys.stderr)
    else:
        print('План отдельного хоста ·', profile['backend'], '· без сети ·',
              profile['memory_mib'], 'МиБ памяти ·', profile['scratch_mib'], 'МиБ диска ·',
              profile['wall_s'], 'с', file=sys.stderr)
        print('Привязка машины', card['binding'], file=sys.stderr)
        print('SHA-256 QEMU', card['qemu_sha256'], file=sys.stderr)
        print('SHA-256 образа', card['image_sha256'], file=sys.stderr)
        if 'loader_sha256' in card:
            print('SHA-256 загрузчика', card['loader_sha256'], file=sys.stderr)
            print('SHA-256 прошивки', card['bios_sha256'], file=sys.stderr)
    print('SHA-256 проекта и ограничений', card['plan_sha256'], file=sys.stderr)
    print('Срок до', datetime.fromtimestamp(card['expires_at'], timezone.utc).isoformat(), file=sys.stderr)
    print('Отпечаток карточки', sha(canonical(card)), file=sys.stderr)
    return confirm(verb)


def simulate_card(card):
    terminal()
    print('Atrice · Только модель QEMU. Образ не исполняется. Нет ВМ, сети, моделей ИИ и публикации.',
          file=sys.stderr)
    print('Проект retry-fixture · проверка retry.json · только предложение патча', file=sys.stderr)
    print('Попытка', card['trial'], '· поколение 1 · fence 1', file=sys.stderr)
    print('Диск 16 МиБ · подставной процесс 64 МиБ, 5 с · профиль ВМ 1 vCPU, 512 МиБ, 120 с',
          file=sys.stderr)
    print('Срок до', datetime.fromtimestamp(card['expires_at'], timezone.utc).isoformat(), file=sys.stderr)
    for key in ('instance', 'plan_sha256', 'loader_sha256', 'image_sha256'):
        print(key, card[key], file=sys.stderr)
    print('Отпечаток карточки', sha(canonical(card)), file=sys.stderr)
    return confirm('SIMULATE')


def confirm(verb):
    challenge = secrets.token_hex(4)
    print(f'В течение {DECISION_S} с введите {verb} {challenge} или REJECT {challenge}.',
          file=sys.stderr, flush=True)
    start = time.monotonic()
    require(select.select([0], [], [], DECISION_S)[0], 'decision_timeout')
    answer = os.read(0, 64)
    require(time.monotonic() - start < DECISION_S, 'decision_timeout')
    if answer == f'REJECT {challenge}\n'.encode():
        return False
    require(answer == f'{verb} {challenge}\n'.encode(), 'no_decision')
    return True
