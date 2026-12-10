"""Контракт инструментов оркестратора и ограниченный JSON Schema.

Одни и те же схемы идут в трёх места: в tools для /api/chat, в inputSchema
для MCP tools/list и в format для режима без tools. Поэтому подмножество
JSON Schema выбрано то, которое Ollama умеет превращать в грамматику и
которое легко проверить без сторонних библиотек:

  type (object | string | integer), properties, required,
  additionalProperties: false, enum, maxLength, pattern, minimum, maximum.

oneOf/anyOf/$ref намеренно не используются: грамматика Ollama их
поддерживает не во всех версиях, а проверять их вручную — значит писать
полноценный валидатор. Зависимость полей от action в режиме без tools
проверяется кодом (ACTION_REQUIRED), а не схемой.

Проверка схемой не заменяет проверок сервиса: это только отсев
синтаксически негодного ответа модели до обращения к сервису.
"""

import re

UUID_PATTERN = '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'
INSTRUCTIONS_MAX = 4000
# Префикс итога инструмента в режиме без tools: сообщение role:user
# "TOOL_RESULT <имя>\n<json>".
FALLBACK_PREFIX = 'TOOL_RESULT'

TOOL_SCHEMAS = {
    'list_sessions': {
        'description': 'Перечислить рабочие сессии, в которые оркестратору разрешено назначать задачи.',
        'parameters': {'type': 'object', 'properties': {}, 'additionalProperties': False},
    },
    'assign_task': {
        'description': ('Назначить задачу сессии по её стабильному session_id. Повторный вызов с теми же '
                        'аргументами вернёт ту же задачу. Для доработки укажите revision_of — task_id '
                        'завершённой задачи. Назначение может ждать подтверждения оператора.'),
        'parameters': {
            'type': 'object',
            'properties': {
                'session_id': {'type': 'string', 'pattern': UUID_PATTERN},
                'instructions': {'type': 'string', 'maxLength': INSTRUCTIONS_MAX},
                'revision_of': {'type': 'string', 'pattern': UUID_PATTERN},
            },
            'required': ['session_id', 'instructions'],
            'additionalProperties': False,
        },
    },
    'get_task': {
        'description': 'Состояние задачи и её итог, когда она завершена. wait_seconds — сколько ждать завершения (до 30).',
        'parameters': {
            'type': 'object',
            'properties': {
                'task_id': {'type': 'string', 'pattern': UUID_PATTERN},
                'wait_seconds': {'type': 'integer', 'minimum': 0, 'maximum': 30},
            },
            'required': ['task_id'],
            'additionalProperties': False,
        },
    },
}

# Режим без tools: один плоский объект на ход модели.
ACTION_SCHEMA = {
    'type': 'object',
    'properties': {
        'action': {'type': 'string', 'enum': ['list_sessions', 'assign_task', 'get_task', 'final']},
        'session_id': {'type': 'string', 'pattern': UUID_PATTERN},
        'instructions': {'type': 'string', 'maxLength': INSTRUCTIONS_MAX},
        'revision_of': {'type': 'string', 'pattern': UUID_PATTERN},
        'task_id': {'type': 'string', 'pattern': UUID_PATTERN},
        'wait_seconds': {'type': 'integer', 'minimum': 0, 'maximum': 30},
        'answer': {'type': 'string', 'maxLength': INSTRUCTIONS_MAX},
    },
    'required': ['action'],
    'additionalProperties': False,
}
ACTION_REQUIRED = {
    'list_sessions': (),
    'assign_task': ('session_id', 'instructions'),
    'get_task': ('task_id',),
    'final': ('answer',),
}
ACTION_ALLOWED = {
    'list_sessions': (),
    'assign_task': ('session_id', 'instructions', 'revision_of'),
    'get_task': ('task_id', 'wait_seconds'),
    'final': ('answer',),
}


class SchemaViolation(ValueError):
    pass


class RestrictedSchema:
    """Проверка значения по ограниченному подмножеству JSON Schema."""

    SUPPORTED = {'type', 'properties', 'required', 'additionalProperties', 'enum',
                 'maxLength', 'pattern', 'minimum', 'maximum', 'description'}

    def __init__(self, schema):
        self.check_supported(schema)
        self.schema = schema

    @classmethod
    def check_supported(cls, schema):
        unknown = set(schema) - cls.SUPPORTED
        if unknown:
            raise ValueError('Ключевые слова вне подмножества: %s' % sorted(unknown))
        for nested in schema.get('properties', {}).values():
            cls.check_supported(nested)

    def validate(self, value):
        self.validate_node(self.schema, value, '$')
        return value

    def validate_node(self, schema, value, where):
        expected = schema.get('type')
        if expected == 'object':
            if not isinstance(value, dict):
                raise SchemaViolation('%s: ожидался объект' % where)
            properties = schema.get('properties', {})
            for name in schema.get('required', []):
                if name not in value:
                    raise SchemaViolation('%s: нет обязательного поля %s' % (where, name))
            for name, item in value.items():
                if name not in properties:
                    if schema.get('additionalProperties', True) is False:
                        raise SchemaViolation('%s: лишнее поле %s' % (where, name))
                    continue
                self.validate_node(properties[name], item, '%s.%s' % (where, name))
        elif expected == 'string':
            if not isinstance(value, str):
                raise SchemaViolation('%s: ожидалась строка' % where)
            if 'maxLength' in schema and len(value) > schema['maxLength']:
                raise SchemaViolation('%s: строка длиннее %d' % (where, schema['maxLength']))
            if 'pattern' in schema and not re.search(schema['pattern'], value):
                raise SchemaViolation('%s: строка не совпала с шаблоном' % where)
        elif expected == 'integer':
            if not isinstance(value, int) or isinstance(value, bool):
                raise SchemaViolation('%s: ожидалось целое' % where)
            if 'minimum' in schema and value < schema['minimum']:
                raise SchemaViolation('%s: меньше %s' % (where, schema['minimum']))
            if 'maximum' in schema and value > schema['maximum']:
                raise SchemaViolation('%s: больше %s' % (where, schema['maximum']))
        if 'enum' in schema and value not in schema['enum']:
            raise SchemaViolation('%s: значение вне перечисления' % where)


class ToolCatalog:
    """Описания инструментов в форматах Ollama и MCP и проверка аргументов."""

    def __init__(self, schemas=None):
        self.schemas = schemas or TOOL_SCHEMAS
        self.validators = {name: RestrictedSchema(spec['parameters'])
                           for name, spec in self.schemas.items()}

    def function_tools(self):
        """tools для /api/chat Ollama и /v1/chat/completions: формат совпадает."""
        return self.ollama_tools()

    def ollama_tools(self):
        return [{'type': 'function', 'function': {'name': name, 'description': spec['description'],
                                                  'parameters': spec['parameters']}}
                for name, spec in self.schemas.items()]

    def mcp_tools(self):
        return [{'name': name, 'description': spec['description'], 'inputSchema': spec['parameters']}
                for name, spec in self.schemas.items()]

    def check_call(self, name, arguments):
        if name not in self.validators:
            raise SchemaViolation('неизвестный инструмент %r' % name)
        return self.validators[name].validate(arguments)


class ActionParser:
    """Разбор хода модели в режиме без tools: format = ACTION_SCHEMA.

    Схема и поля действий по умолчанию — пилотные; другой контракт (taskd)
    передаёт свои.
    """

    def __init__(self, schema=None, required=None, allowed=None):
        self.validator = RestrictedSchema(schema or ACTION_SCHEMA)
        self.required = required or ACTION_REQUIRED
        self.allowed = allowed or ACTION_ALLOWED

    def parse(self, value):
        self.validator.validate(value)
        action = value['action']
        missing = [name for name in self.required[action] if name not in value]
        extra = [name for name in value if name != 'action' and name not in self.allowed[action]]
        if missing or extra:
            raise SchemaViolation('action=%s: нет полей %s, лишние поля %s' % (action, missing, extra))
        return action, {name: item for name, item in value.items() if name != 'action'}
