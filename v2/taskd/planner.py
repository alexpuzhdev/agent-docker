"""Сценарий модели для стенда и сценарного цикла: «Qwen» без LiteLLM.

Используется подставным LiteLLM пилота (taskd.stand demo, taskd.loop
--scripted): список сессий, назначение в свободную или новую сессию,
ожидание итога, одна доработка, итог.
"""

from pilot.fake_server import ScriptedPlanner

from . import contract


class TaskPlanner:
    """Сценарий «Qwen»: список, новая сессия, ожидание, одна доработка, итог."""

    def __init__(self, request_prefix='stand'):
        self.request_prefix = request_prefix

    def next_step(self, messages):
        task_text, revision_text = ScriptedPlanner.goal(messages)
        events = ScriptedPlanner.events(messages)
        if not events:
            return 'call', 'list_sessions', {}
        name, result = events[-1]
        starts = [event for event in events if event[0] == 'start_task']
        if name == 'list_sessions':
            idle = [session for session in result['sessions'] if session['state'] == 'idle']
            arguments = {'request_id': '%s-first' % self.request_prefix, 'instructions': task_text}
            if idle:
                arguments['session_id'] = idle[0]['session_id']
            else:
                place = result['vms'][0]
                taken = {session['label'] for session in result['sessions']}
                label = next(name for name in ('audit-a', 'audit-b', 'audit-c') if name not in taken)
                arguments.update(vm=place['vm'], project=place['projects'][0], label=label)
            return 'call', 'start_task', arguments
        if name == 'start_task':
            if not result.get('ok'):
                return 'final', 'Назначение отклонено сервисом: %s' % result.get('error')
            return 'call', 'get_task', {'task_id': result['task_id'], 'wait_seconds': 30}
        if name == 'get_task':
            if result['state'] not in contract.FINAL_STATES:
                return 'call', 'get_task', {'task_id': result['task_id'], 'wait_seconds': 30}
            if result['state'] != 'completed':
                return 'final', 'Задача завершилась состоянием %s.' % result['state']
            if len(starts) == 1 and revision_text:
                return 'call', 'start_task', {'request_id': '%s-revision' % self.request_prefix,
                                              'instructions': revision_text, 'revision_of': result['task_id']}
            return 'final', 'Готово: %s; находок %d.' % (result['report']['summary'][:80],
                                                        len(result['report']['findings']))
        return 'final', 'Неожиданный результат %s.' % name
