"""Пилот оркестратора: LiteLLM как основной провайдер модели, Ollama — запасной.

Endpoint LiteLLM подставной (pilot.fake_litellm, OpenAI-совместимый, строгий к
tool_call_id), рабочие сессии — процессы-заглушки. Корпоративной сети, ВМ и
управляемых сессий atrice тест не касается. Проверяется протокол и обвязка, а
не качество решений модели.
"""

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pilot import run_pilot  # noqa: E402
from pilot.chat_providers import LiteLLMChatProvider, OllamaChatProvider, ToolCall  # noqa: E402
from pilot.contract import ToolCatalog  # noqa: E402
from pilot.fake_litellm import FakeLiteLLM  # noqa: E402
from pilot.litellm_client import ApiKey, LiteLLMEndpoint  # noqa: E402
from pilot.provider_settings import ProviderSettings, SettingsError  # noqa: E402
from pilot.transport import (ForbiddenRequestContent, ProviderError,  # noqa: E402
                             StructuredOutputUnsupported, ToolsUnsupported)

KEY = 'sk-corp-Pilot-7f3a9c'
MODEL = 'corp-coder-large'


def quiet(function, *arguments):
    with contextlib.redirect_stdout(io.StringIO()) as output, contextlib.redirect_stderr(io.StringIO()) as errors:
        code = function(*arguments)
    return code, output.getvalue() + errors.getvalue()


def verdict(output):
    """Итоговый JSON вывода; текст после него (stderr) не мешает разбору."""
    return json.JSONDecoder().raw_decode(output[output.index('\n{') + 1:])[0]


class HttpsLiteLLM:
    """Подставной LiteLLM по HTTPS с временным УЦ и файлом ключа 0600."""

    def __init__(self, mode='tools', key=KEY):
        self.directory = Path(tempfile.mkdtemp())
        self.authority = run_pilot.TestCertificateAuthority(self.directory).create()
        self.fake = FakeLiteLLM(api_key=KEY, mode=mode, certificate=str(self.authority.server_certificate),
                                private_key=str(self.authority.server_key)).start()
        self.key_file = self.directory / 'litellm.key'
        self.key_file.write_text(key + '\n')
        os.chmod(self.key_file, 0o600)
        self.url = self.fake.url(host='localhost', prefix='/litellm/v1')

    def endpoint(self, key=KEY, ca=True, url=None):
        return LiteLLMEndpoint(url or self.url, ApiKey(key), ca_file=str(self.authority.ca_certificate) if ca else None)

    def settings_file(self, **overrides):
        values = {'provider': 'litellm', 'base_url': self.url, 'model': MODEL,
                  'api_key_file': str(self.key_file), 'ca_file': str(self.authority.ca_certificate)}
        values.update(overrides)
        path = self.directory / 'provider.json'
        path.write_text(json.dumps(values))
        return str(path)

    def stop(self):
        self.fake.stop()


class LiteLLMClientTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.stand = HttpsLiteLLM()

    @classmethod
    def tearDownClass(cls):
        cls.stand.stop()

    def test_models_and_v1_suffix(self):
        self.assertIn(MODEL, self.stand.endpoint().models())
        without_suffix = self.stand.endpoint(url=self.stand.url[:-len('/v1')])
        self.assertEqual(without_suffix.base_url, self.stand.url)
        self.assertEqual(self.stand.fake.requests[-1]['path'], '/litellm/v1/models')

    def test_untrusted_chain_is_refused(self):
        with self.assertRaises(ProviderError) as caught:
            self.stand.endpoint(ca=False).models()
        self.assertIn('CERTIFICATE_VERIFY_FAILED', caught.exception.message)

    def test_wrong_key_is_401_and_key_is_not_echoed(self):
        wrong = 'sk-wrong-Key-0042'
        with self.assertRaises(ProviderError) as caught:
            self.stand.endpoint(key=wrong).chat_completions(MODEL, [{'role': 'user', 'content': 'x'}])
        self.assertEqual(caught.exception.status, 401)
        self.assertNotIn(wrong, str(caught.exception))

    def test_server_error_text_is_redacted(self):
        endpoint = self.stand.endpoint()
        redacted = endpoint.redactor.clean('Received API Key = %s; header Bearer %s' % (KEY, KEY))
        self.assertNotIn(KEY, redacted)

    def test_key_sources(self):
        self.assertNotIn(KEY, repr(ApiKey(KEY)))
        os.chmod(self.stand.key_file, 0o644)
        try:
            with self.assertRaises(PermissionError):
                ApiKey.from_file(self.stand.key_file)
        finally:
            os.chmod(self.stand.key_file, 0o600)
        self.assertEqual(ApiKey.from_file(self.stand.key_file).header(), 'Bearer ' + KEY)
        self.assertEqual(ApiKey.from_environment('PILOT_TEST_KEY', {'PILOT_TEST_KEY': KEY}).header(), 'Bearer ' + KEY)
        self.assertIsNone(ApiKey.from_environment('PILOT_TEST_KEY', {}))

    def test_request_sends_function_tools_and_no_stream(self):
        self.stand.endpoint().chat_completions(MODEL, [{'role': 'user', 'content': 'ЗАДАЧА: x'}],
                                               tools=ToolCatalog().function_tools())
        body = self.stand.fake.requests[-1]['body']
        self.assertIs(body['stream'], False)
        self.assertEqual({tool['type'] for tool in body['tools']}, {'function'})
        self.assertEqual(body['tool_choice'], 'auto')

    def test_request_guard_blocks_mcp_token(self):
        endpoint = self.stand.endpoint()
        endpoint.forbid_in_requests(['http://127.0.0.1:9/mcp', 'mcp-token-secret'])
        before = len(self.stand.fake.requests)
        with self.assertRaises(ForbiddenRequestContent):
            endpoint.chat_completions(MODEL, [{'role': 'user', 'content': 'токен mcp-token-secret'}])
        self.assertEqual(len(self.stand.fake.requests), before)

    def test_tool_call_id_must_match(self):
        messages = [{'role': 'user', 'content': 'x'},
                    {'role': 'assistant', 'content': None, 'tool_calls': [
                        {'id': 'call_a', 'type': 'function', 'function': {'name': 'list_sessions', 'arguments': '{}'}}]},
                    {'role': 'tool', 'tool_call_id': 'call_other', 'content': '{}'}]
        with self.assertRaises(ProviderError) as caught:
            self.stand.endpoint().chat_completions(MODEL, messages)
        self.assertEqual(caught.exception.status, 400)

    def test_error_classification(self):
        tools_refusal = "litellm.UnsupportedParamsError: openai does not support parameters: ['tools', 'tool_choice']"
        self.assertIsInstance(LiteLLMEndpoint.failure(400, tools_refusal, sent_tools=True), ToolsUnsupported)
        self.assertIsInstance(LiteLLMEndpoint.failure(400, '"auto" tool choice requires --enable-auto-tool-choice '
                                                           'and --tool-call-parser to be set', sent_tools=True),
                              ToolsUnsupported)
        self.assertIsInstance(LiteLLMEndpoint.failure(400, "model does not support parameters: ['response_format']",
                                                      sent_format=True), StructuredOutputUnsupported)
        self.assertNotIsInstance(LiteLLMEndpoint.failure(400, 'Invalid model name', sent_tools=True), ToolsUnsupported)
        # Без tools в запросе отказ «tools» — не повод отключать tools.
        self.assertNotIsInstance(LiteLLMEndpoint.failure(400, tools_refusal), ToolsUnsupported)


class ProviderRenderTest(unittest.TestCase):
    """Один и тот же нейтральный диалог в формате каждого провайдера."""

    CALL = ToolCall('call_xyz', 'get_task', {'task_id': 'b83e5f42-7a21-4e0f-8c3d-91f2a6b0c5d7'})
    CONVERSATION = [{'role': 'system', 'content': 's'}, {'role': 'user', 'content': 'u'},
                    {'role': 'assistant', 'content': '', 'tool_calls': [CALL]},
                    {'role': 'tool', 'call': CALL, 'content': '{"ok": true}'}]

    def test_litellm_keeps_tool_call_id_and_string_arguments(self):
        wire = LiteLLMChatProvider.render(self.CONVERSATION)
        call = wire[2]['tool_calls'][0]
        self.assertEqual(call['id'], 'call_xyz')
        self.assertEqual(json.loads(call['function']['arguments']), self.CALL.arguments)
        self.assertEqual(wire[3], {'role': 'tool', 'tool_call_id': 'call_xyz', 'content': '{"ok": true}'})

    def test_ollama_uses_tool_name_and_object_arguments(self):
        wire = OllamaChatProvider.render(self.CONVERSATION)
        self.assertEqual(wire[2]['tool_calls'][0]['function']['arguments'], self.CALL.arguments)
        self.assertEqual(wire[3], {'role': 'tool', 'tool_name': 'get_task', 'content': '{"ok": true}'})

    def test_tool_call_without_id_gets_one(self):
        self.assertTrue(ToolCall.parsed(None, 'list_sessions', '{}').id.startswith('call_'))
        self.assertIsNone(ToolCall.parsed('c', 'list_sessions', '{oops').arguments)


class SettingsTest(unittest.TestCase):
    def write(self, values):
        path = Path(tempfile.mkdtemp()) / 'provider.json'
        path.write_text(json.dumps(values))
        return str(path)

    def test_secrets_unknown_fields_and_tls_off_are_refused(self):
        for values in ({'api_key': KEY}, {'password': 'x'}, {'token': 'x'}, {'base_urll': 'x'},
                       {'verify_tls': False}, {'provider': 'openai'}, {'structured_output': 'yaml'}):
            with self.assertRaises(SettingsError, msg=values):
                ProviderSettings.from_file(self.write(values))

    def test_arguments_override_file(self):
        settings = ProviderSettings.from_file(self.write({'provider': 'litellm', 'model': 'a', 'timeout': 10}))
        merged = settings.merged({'model': 'b', 'timeout': None, 'base_url': ''})
        self.assertEqual((merged.model, merged.timeout), ('b', 10))

    def test_missing_key_and_plain_http_are_settings_errors(self):
        settings = ProviderSettings(provider='litellm', base_url='https://litellm.corp.example', model=MODEL,
                                    api_key_env='PILOT_ABSENT_KEY_VARIABLE')
        with self.assertRaises(SettingsError):
            settings.build_provider()
        os.environ['PILOT_PRESENT_KEY'] = KEY
        try:
            plain = settings.merged({'base_url': 'http://litellm.corp.example', 'api_key_env': 'PILOT_PRESENT_KEY'})
            with self.assertRaises(SettingsError):
                plain.build_provider()
        finally:
            del os.environ['PILOT_PRESENT_KEY']

    def test_ollama_remains_available_with_default_model(self):
        settings = ProviderSettings(provider='ollama', base_url='https://ollama.corp.example')
        self.assertEqual(settings.model_name, 'qwen2.5-coder:32b')


class LiteLLMScenarioTest(unittest.TestCase):
    """Полный цикл через run_pilot: LiteLLM -> цикл -> MCP -> сервис -> заглушки."""

    def demo(self, *extra):
        return quiet(run_pilot.main, ['demo', '--approve', 'preapproved', *extra])

    def test_litellm_is_default_provider(self):
        code, output = self.demo()
        self.assertEqual(code, 0, output)
        result = verdict(output)
        self.assertEqual((result['provider'], result['mode']), ('litellm', 'tools'))
        self.assertTrue(result['checks']['model_without_mcp_access'])

    def test_fallback_modes(self):
        expected = {'no-tools': ('schema', 'tools-unsupported'),
                    'no-tools-json-object': ('schema', 'structured-json_schema-unsupported'),
                    'no-tools-no-structured': ('schema', 'structured-json_object-unsupported'),
                    'text-tool-calls': ('schema', 'text-tool-call'),
                    'repeat-assign': ('tools', None),
                    'models-forbidden': ('tools', None)}
        for mode, (scenario_mode, deviation) in expected.items():
            code, output = self.demo('--fake-mode', mode)
            self.assertEqual(code, 0, (mode, output[-2000:]))
            result = verdict(output)
            self.assertEqual(result['mode'], scenario_mode, mode)
            if deviation:
                self.assertTrue(any(item.startswith(deviation) for item in result['deviations']), (mode, result))
        self.assertIn('(повтор)', self.demo('--fake-mode', 'repeat-assign')[1])

    def test_settings_file_drives_real_path_over_https(self):
        stand = HttpsLiteLLM()
        try:
            code, output = self.demo('--settings', stand.settings_file())
        finally:
            stand.stop()
        self.assertEqual(code, 0, output)
        result = verdict(output)
        self.assertEqual((result['provider'], result['model']), ('litellm', MODEL))
        self.assertNotIn(KEY, output)
        self.assertEqual({tool['type'] for request in stand.fake.requests if request['body']
                          for tool in request['body'].get('tools') or []}, {'function'})
        tool_messages = [message for request in stand.fake.requests if request['body']
                         for message in request['body']['messages'] if message['role'] == 'tool']
        self.assertTrue(tool_messages and all(message['tool_call_id'].startswith('call_pilot_')
                                              for message in tool_messages))

    def test_rejected_key_stops_demo_without_leaking(self):
        stand = HttpsLiteLLM(key='sk-not-the-right-key-99')
        try:
            code, output = self.demo('--settings', stand.settings_file())
        finally:
            stand.stop()
        self.assertEqual(code, 1)
        self.assertIn('provider-error 401', verdict(output)['stopped'])
        self.assertNotIn('sk-not-the-right-key-99', output)
        self.assertEqual(stand.fake.requests[0]['authorized'], False)

    def test_ollama_fallback_provider_still_works(self):
        code, output = self.demo('--provider', 'ollama', '--fake-tls')
        self.assertEqual(code, 0, output)
        self.assertEqual(verdict(output)['provider'], 'ollama')


class LiteLLMProbeTest(unittest.TestCase):
    """probe — то, что оператор запустит на корпоративном хосте."""

    def probe(self, mode='tools', key=KEY):
        stand = HttpsLiteLLM(mode=mode, key=key)
        try:
            code, output = quiet(run_pilot.main, ['probe', '--settings', stand.settings_file()])
        finally:
            stand.stop()
        self.assertNotIn(KEY, output)
        self.assertNotIn(key, output)
        return code, verdict(output)

    def test_full_probe(self):
        code, result = self.probe()
        self.assertEqual(code, 0, result)
        results = result['results']
        self.assertTrue(all(results[name]['ok'] for name in ('v1_models', 'chat', 'tools_roundtrip',
                                                              'structured_fallback')), results)
        self.assertIn('с теми же id принят', results['tools_roundtrip']['detail'])

    def test_models_listing_is_optional(self):
        code, result = self.probe('models-forbidden')
        self.assertEqual(code, 0)
        self.assertIsNone(result['results']['v1_models']['ok'])

    def test_structured_fallbacks(self):
        code, result = self.probe('no-tools')
        self.assertEqual(code, 0)
        self.assertFalse(result['results']['tools_roundtrip']['ok'])
        self.assertIn('json_schema', result['results']['structured_fallback']['detail'])
        code, result = self.probe('no-tools-json-object')
        self.assertEqual(code, 0)
        self.assertIn('response_format=json_object', result['results']['structured_fallback']['detail'])
        code, result = self.probe('no-tools-no-structured')
        self.assertEqual(code, 1)

    def test_textual_tool_calls_detected(self):
        _, result = self.probe('text-tool-calls')
        self.assertIn('текстом', result['results']['tools_roundtrip']['detail'])

    def test_rejected_key(self):
        code, result = self.probe(key='sk-not-the-right-key-99')
        self.assertEqual(code, 1)
        self.assertFalse(result['results']['chat']['ok'])
        self.assertIn('401', result['results']['chat']['detail'])



class SecondReviewFindingsTest(unittest.TestCase):
    """Воспроизведения замечаний второго независимого ревью."""

    def demo(self, *extra):
        return quiet(run_pilot.main, ['demo', '--approve', 'preapproved', *extra])

    def test_structured_refused_as_tools_downgrades_instead_of_aborting(self):
        code, output = self.demo('--fake-mode', 'schema-via-tools')
        self.assertEqual(code, 0, output[-2000:])
        deviations = verdict(output)['deviations']
        self.assertTrue(any(item.startswith('structured-json_schema-unsupported') for item in deviations), deviations)

    def test_read_timeout_is_a_provider_error(self):
        stand = HttpsLiteLLM(mode='slow')
        try:
            code, output = quiet(run_pilot.main, ['probe', '--settings', stand.settings_file(timeout=1)])
            self.assertEqual(code, 1)
            self.assertIn('transport', verdict(output)['results']['chat']['detail'])
            code, output = self.demo('--settings', stand.settings_file(timeout=1))
            self.assertEqual(code, 1)
            self.assertIn('provider-error transport', verdict(output)['stopped'])
        finally:
            stand.stop()

    def test_key_written_into_api_key_env_is_not_echoed(self):
        path = Path(tempfile.mkdtemp()) / 'provider.json'
        path.write_text(json.dumps({'provider': 'litellm', 'base_url': 'https://litellm.corp.example/v1',
                                    'model': MODEL, 'api_key_env': KEY}))
        code, output = quiet(run_pilot.main, ['probe', '--settings', str(path)])
        self.assertEqual(code, 2)
        self.assertNotIn(KEY, output)

    def test_probe_answers_every_parallel_call(self):
        stand = HttpsLiteLLM(mode='parallel-calls')
        try:
            code, output = quiet(run_pilot.main, ['probe', '--settings', stand.settings_file()])
        finally:
            stand.stop()
        self.assertTrue(verdict(output)['results']['tools_roundtrip']['ok'], output)

    def test_loop_handles_parallel_calls(self):
        code, output = self.demo('--fake-mode', 'parallel-calls')
        self.assertEqual(code, 0, output[-2000:])
        self.assertEqual(output.count('[call] list_sessions'), 2)

    def test_refusal_classification(self):
        self.assertIsInstance(LiteLLMEndpoint.failure(400, "This model doesn't support tool use", sent_tools=True),
                              ToolsUnsupported)
        self.assertNotIsInstance(LiteLLMEndpoint.failure(400, "role 'tool' is not supported here", sent_tools=True),
                                 ToolsUnsupported)
        self.assertIsInstance(LiteLLMEndpoint.failure(400, 'does not support tools', sent_format=True),
                              StructuredOutputUnsupported)
        self.assertNotIsInstance(LiteLLMEndpoint.failure(400, 'does not support tools'), StructuredOutputUnsupported)

    def test_nameless_call_renders_valid_history(self):
        call = ToolCall.parsed('call_1', None, '{oops')
        wire = LiteLLMChatProvider.render([{'role': 'assistant', 'content': '', 'tool_calls': [call]},
                                           {'role': 'tool', 'call': call, 'content': '{}'}])
        self.assertIsInstance(wire[0]['tool_calls'][0]['function']['name'], str)
        self.assertIsInstance(OllamaChatProvider.render([{'role': 'tool', 'call': call, 'content': '{}'}])[0]
                              ['tool_name'], str)

    def test_server_error_echoing_key_is_redacted_end_to_end(self):
        stand = HttpsLiteLLM(mode='echo-key-403')
        try:
            with self.assertRaises(ProviderError) as caught:
                stand.endpoint().chat_completions(MODEL, [{'role': 'user', 'content': 'x'}])
            self.assertNotIn(KEY, str(caught.exception))
            code, output = self.demo('--settings', stand.settings_file())
        finally:
            stand.stop()
        self.assertEqual(code, 1)
        self.assertIn('403', output)
        self.assertNotIn(KEY, output)

    def test_demo_forbids_mcp_address_and_token_in_model_requests(self):
        seen = []
        original = run_pilot.OrchestratorLoop

        class Capturing(original):
            def run(self, task_text, revision_text):
                seen.extend(self.provider.endpoint.transport.guard.fragments)
                return super().run(task_text, revision_text)

        run_pilot.OrchestratorLoop = Capturing
        try:
            code, output = self.demo()
        finally:
            run_pilot.OrchestratorLoop = original
        self.assertEqual(code, 0, output)
        self.assertTrue(any(fragment.endswith('/mcp') for fragment in seen), seen)
        self.assertGreaterEqual(len(seen), 2)

    def test_secret_fields_are_refused_as_secrets(self):
        path = Path(tempfile.mkdtemp()) / 'provider.json'
        for name in ('api_key', 'password', 'token'):
            path.write_text(json.dumps({name: 'x'}))
            with self.assertRaises(SettingsError) as caught:
                ProviderSettings.from_file(str(path))
            self.assertIn('похоже на секрет', str(caught.exception))


if __name__ == '__main__':
    unittest.main()
