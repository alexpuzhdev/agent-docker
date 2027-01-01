"""Управление единственным назначением. Контроллер не получает путей, argv или PID от заказчика."""

import sys

import a27_policy as policy
import a27_witness as witness
from a27_ledger import ARMED, BURN, RESULT, STOP, lease
from pilot_bridge import STOP_S, clock, ordered
import pilot_host
import pilot_machine as machine
from pilot_loader import stamp
from pilot_review import DECISION_S, confirm, terminal
from pilot_spec import Denied, original, require, verify


def decide(grant, card):
    terminal()
    print('Atrice A27 · Имитация службы. Только подставной процесс. Физический запуск закрыт.',
          'Один retry-fixture, предложение для retry.json. Нет сети, модели, публикации и повтора.',
          'Профиль 1 vCPU, 512 МиБ, диск 16 МиБ, 120 с. Получатель Python 64 МиБ, 5 с.',
          sep='\n', file=sys.stderr)
    for key in ('instance', 'epoch', 'subject', 'assignment', 'generation', 'fence', 'digest',
                'service_sha256', 'loader_sha256', 'image_sha256'):
        print(key, grant[key], file=sys.stderr)
    print('Срок Unix', card['expires_at'], '· отпечаток карточки', policy.digest(card), file=sys.stderr)
    return confirm('SERVICE-MOCK')


def decision(grant, card, now, tick):
    policy.within(card['issued_at'], card['boot_ns'], now, tick, DECISION_S)
    return dict(verb='SERVICE-MOCK', operator=grant['operator'], card_sha256=policy.digest(card),
                at=now, boot_ns=tick)


def expected():
    return verify({**original(), 'retry.json': b'{"retry":[429,503]}\n'})


def bound(grant, data, consumed, pins):
    """Повторная сверка записи до использования свидетельств, в том числе после перезапуска."""
    card, approval = data['card'], data['approval']
    held = consumed['reservation']
    witness.reservation(held, grant, pins)
    policy.exact(card, policy.make_card(grant, held, card['issued_at'], card['boot_ns']), 'wrong_card')
    policy.exact(approval, decision(grant, card, approval['at'], approval['boot_ns']), 'wrong_decision')
    policy.live(grant, card, approval['at'], approval['boot_ns'])
    binding = policy.delivery(card, approval)
    policy.exact(consumed, dict(reservation=held, binding=binding), 'wrong_binding')
    return held, binding


def stopped(book, held, binding):
    require(held['boot'] == pilot_host.boot(), 'different_boot')
    proof = book.read(STOP)
    witness.termination(proof, held, binding)
    return proof


def read_result(book, data, held, binding):
    stop = stopped(book, held, binding)
    armed = book.read(ARMED)
    witness.running(armed, held, binding)
    proof = book.read(RESULT)
    witness.success(proof, held, binding)
    policy.exact(stop, proof['termination'], 'wrong_stop')
    require(policy.digest([armed, proof]) == data['proof'], 'wrong_proof')
    # Всегда заново строим ответ. Ни вывода процесса, ни предложения в журнале нет.
    report = expected()
    require(proof['output_sha256'] == policy.digest(report), 'wrong_report')
    return report


def status(book, pins):
    """Не держать блокировку контроллера во время чтения. Линеаризация выдачи с отзывом."""
    with ordered(book.fd):
        book.identify()
        data = book.load()
        state = data['state']
        result = dict(state=state, assignment=book.grant['assignment'], effect='not_started',
                      retry=False, receipt_sha256=policy.digest(data), stopped=None, cleaned=None)
        if state in ('offered', 'waiting', 'rejected', 'abandoned'):
            require(data['proof'] is None and data['approval'] is None, 'invalid_receipt')
            if book.present(BURN):
                # Обрыв после резервирования и до записи unknown. Никакого второго старта.
                result.update(state='unknown', effect='unknown')
            elif state in ('offered', 'waiting'):
                try:
                    book.guard(data)
                except (Denied, OSError):
                    result['state'] = 'blocked'
            return result
        require(state in ('unknown', 'verified'), 'invalid_receipt')
        held, binding = bound(book.grant, data, book.read(BURN), pins)
        if state == 'unknown':
            result['effect'] = 'unknown'
            if data['proof'] is not None:
                require(data['proof'] == policy.digest(stopped(book, held, binding)), 'wrong_stop')
                result.update(stopped=True, cleaned=True)
            return result
        report = read_result(book, data, held, binding)
        result.update(effect='completed', stopped=True, cleaned=True)
        try:
            book.guard(data)
        except (Denied, OSError):
            result['state'] = 'withheld'
        else:
            result['report'] = report
        return result


def reconcile(book, pins):
    """Сверить уже завершённую остановку по одноразовой привязке. Самостоятельно не перезапускать."""
    with lease(book.root), ordered(book.fd):
        book.identify()
        data = book.load()
        if data['state'] == 'waiting' and not book.present(BURN):
            book.save('abandoned', data['card'])
        if data['state'] == 'unknown' and data['proof'] is None and book.present(STOP):
            held, binding = bound(book.grant, data, book.read(BURN), pins)
            proof = stopped(book, held, binding)
            book.save('unknown', data['card'], data['approval'], policy.digest(proof))
    return status(book, pins)


def run(book, host, pins):
    terminal()
    with lease(book.root):
        with ordered(book.fd):
            offered = book.load()
            require(offered['state'] == 'offered'
                    and not any(book.present(k) for k in (BURN, ARMED, STOP, RESULT)),
                    'assignment_consumed')
            book.guard(offered)
            with machine.medium('service-probe', b'x', 1, machine.READ_SEALS) as probe:
                machine.check_medium(probe, b'x', 1, machine.READ_SEALS)
            observed = host.inspect(book.grant)
            held = observed['reservation']
            witness.reservation(held, book.grant, pins)
            witness.before(observed, held)
            card = policy.make_card(book.grant, held, *stamp())
            book.authorized(card)
            waiting = book.save('waiting', card)

        accepted = decide(book.grant, card)
        with ordered(book.fd):
            book.guard(waiting)
            if accepted is not True:
                book.save('rejected', card)
                return
            approval = decision(book.grant, card, *stamp())
            witness.before(host.inspect(book.grant), held)
            book.authorized(card, approval)
            binding = policy.delivery(card, approval)
            consumed = dict(reservation=held, binding=binding)
            # Двойной барьер. Эксклюзивное резервирование и устойчивая квитанция ДО возможного эффекта.
            book.once(BURN, consumed)
            intent = book.save('unknown', card, approval)
            bound(book.grant, intent, book.read(BURN), pins)

        def guard():
            # Даже второй допустимый процесс с тем же профилем уже не тот, который был проверен.
            current = host.observe()
            witness.running(current, held, binding)
            policy.exact(current, armed, 'process_changed')
            policy.exact(book.read(ARMED), armed, 'evidence_changed')
            policy.exact(book.read(BURN), consumed, 'assignment_changed')
            return book.guard(intent)

        try:
            with ordered(book.fd):
                witness.before(host.inspect(book.grant), held)
                book.guard(intent)
                host.contain(held, binding)
                armed = host.observe()
                witness.running(armed, held, binding)
                book.once(ARMED, armed)
            # До этого момента нет данных проекта на рабочем носителе.
            image = guard()
            report = host.exchange(image, binding, guard, book.fd)
            guard()
        finally:
            # Любая ошибка после барьера требует остановки. Отзыв не лишает службу права остановить.
            start_stop = clock()
            proof = host.stop(book, held, binding)
            policy.exact(stopped(book, held, binding), proof, 'stop_unconfirmed')
            require(0 <= clock() - start_stop < STOP_S, 'stop_timeout')

        policy.exact(report, expected(), 'wrong_report')
        receipt = host.receipt(proof, report)
        witness.success(receipt, held, binding)
        policy.exact(receipt['termination'], proof, 'wrong_stop')
        require(receipt['output_sha256'] == policy.digest(report), 'wrong_report')
        with ordered(book.fd):
            book.guard(intent)
            policy.exact(book.read(BURN), consumed, 'assignment_changed')
            policy.exact(stopped(book, held, binding), proof, 'wrong_stop')
            policy.exact(book.read(ARMED), armed, 'evidence_changed')
            book.once(RESULT, receipt)
            policy.exact(book.read(RESULT), receipt, 'result_changed')
            book.guard(intent)
            book.save('verified', card, approval, policy.digest([armed, receipt]))
