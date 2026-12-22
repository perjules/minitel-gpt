"""Offline dial/controller, real terminal/editor, routing and authenticated forms."""
import copy
import json
import threading
from dataclasses import asdict
from unittest.mock import Mock

import pytest
import requests
import test_terminal_startup as startup
from test_rose_echo import submitted
from test_terminal_display import VisibleUART

from services import admin_ui as admin
from services import (
    config_store,
    intelligence,
    mistral_answers,
    mistral_settings,
    terminal_display,
)
from services import minitel_chatgpt as chat


@pytest.fixture(autouse=True)
def dial(tmp_path, monkeypatch):
    controller = intelligence.Controller(tmp_path)
    monkeypatch.setattr(intelligence, "controller", controller)
    return controller


def profiles():
    return {str(n): asdict(p) for n, p in intelligence.defaults().items()}


def test_default_migration_and_restart(dial):
    assert dial.level == 5
    assert dial.profiles() == intelligence.defaults()
    assert not dial.profiles_path.exists() and not dial.state_path.exists()
    data = profiles()
    data['11']['temperature'] = 1.4
    dial.save_profiles(data)
    dial.set_level(11)
    other = intelligence.Controller(dial.state_path.parent)
    assert other.level == 11
    assert other.resolve().temperature == 1.4
    dial.save_profiles(profiles())
    assert dial.level == 11  # Restoring profiles cannot move the physical dial.
    assert dial.state_path.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize('field,value', [
    ('model', ''), ('model', 'bad\nMODEL=x'), ('model', '../ bad'), ('model', 3),
    ('reasoning_effort', 'medium'), ('reasoning_effort', None),
    ('temperature', '1'), ('temperature', True), ('temperature', -0.1),
    ('temperature', 1.51), ('temperature', 10 ** 500), ('temperature', float('nan')), ('temperature', float('inf')),
])
def test_invalid_profiles_leave_previous_save_intact(dial, field, value):
    dial.save_profiles(profiles())
    before = dial.profiles_path.read_bytes()
    data = profiles()
    data['1'][field] = value
    with pytest.raises(config_store.InvalidConfig):
        dial.save_profiles(data)
    assert dial.profiles_path.read_bytes() == before


@pytest.mark.parametrize('model,effort', [('custom/model:v1', ''), ('mistral-small-2603', 'high'),
                                        ('mistral-medium-3-5', 'none'), ('mistral-large-4-0', 'low')])
def test_model_specific_validation(dial, model, effort):
    data = profiles()
    data['1'].update(model=model, reasoning_effort=effort, temperature=1.5)
    dial.save_profiles(data)
    assert dial.profiles()[1].model == model


@pytest.mark.parametrize('model,effort', [('custom', 'high'), ('mistral-large-4-0', 'none'),
                                        ('mistral-large-2512', 'high')])
def test_unknown_reasoning_rejected(dial, model, effort):
    data = profiles()
    data['1'].update(model=model, reasoning_effort=effort)
    with pytest.raises(config_store.InvalidConfig):
        dial.save_profiles(data)


@pytest.mark.parametrize('bad', [None, {}, {'5': {}}, [], {'version': 1}])
def test_six_fixed_levels_required(dial, bad):
    with pytest.raises(config_store.InvalidConfig):
        dial.save_profiles(bad)


@pytest.mark.parametrize('level', intelligence.LEVELS)
def test_commands_and_immutable_snapshots(dial, level):
    old = dial.resolve()
    assert f'{level:02d}' in intelligence.command(f'  iNtElLiGeNcE \t {level}  ')
    assert dial.level == level
    assert dial.resolve() == intelligence.defaults()[level]
    assert old == intelligence.defaults()[5]
    assert f'I:{level:02d}' == intelligence.indicator()
    assert f'{level:02d}' in intelligence.command('INTELLIGENCE')


@pytest.mark.parametrize('bad', ['0', '2', '10', '12', '05', 'x', '3 extra', '-1'])
def test_invalid_commands(dial, bad):
    assert intelligence.command('INTELLIGENCE ' + bad) == 'INTELLIGENCE : 1, 3, 5, 7, 9, 11'
    assert dial.level == 5


@pytest.mark.parametrize('bad', [True, 5.0, '5', 10, None])
def test_hardware_contract_accepts_only_valid_integers(dial, bad):
    with pytest.raises(config_store.InvalidConfig):
        dial.set_level(bad)


def test_non_commands_and_corrupt_configuration(dial):
    for text in ['intelligent', 'what intelligence?', 'INTELLIGENCE11']:
        assert intelligence.command(text) is None
    dial.profiles_path.write_text('{')
    with pytest.raises(config_store.InvalidConfig):
        dial.profiles()
    assert intelligence.snapshot() == intelligence.defaults()[5]
    dial.state_path.write_text('[]')
    assert intelligence.indicator() == 'I:??'
    assert 'invalide' in intelligence.command('INTELLIGENCE')
    assert '09' in intelligence.command('INTELLIGENCE 9')  # A new position repairs state.


def response(status=200, body=None):
    result = Mock(status_code=status)
    result.json.return_value = body or {'outputs': [{'type': 'message.output', 'role': 'assistant',
                                                    'content': [{'type': 'text', 'text': 'Bonjour.'}]}]}
    if status >= 400:
        result.raise_for_status.side_effect = requests.HTTPError(response=result)
    return result


@pytest.mark.parametrize('level', intelligence.LEVELS)
def test_actual_api_payload_per_level(dial, monkeypatch, level):
    dial.set_level(level)
    post = Mock(return_value=response())
    monkeypatch.setattr(mistral_answers.requests, 'post', post)
    history = [{'role': 'user', 'content': 'Bonjour'}]
    original = copy.deepcopy(history)
    mistral_answers.answer(history, 'fr', 'synthetic', 'base', False, profile=dial.resolve())
    payload = post.call_args.kwargs['json']
    selected = intelligence.defaults()[level]
    assert payload['model'] == selected.model
    if mistral_settings.temperature_controlled(selected.model) and selected.reasoning_effort:
        assert 'temperature' not in payload['completion_args']
    else:
        assert payload['completion_args']['temperature'] == selected.temperature
    assert payload['completion_args']['reasoning_effort'] == selected.reasoning_effort
    assert 'top_p' not in payload['completion_args']
    assert payload['tools'] == [] and history == original


@pytest.mark.parametrize('level', (5, 7))
def test_mistral5_profiles_omit_temperature_and_builtin_tools(dial, monkeypatch, level):
    dial.set_level(level)
    post = Mock(return_value=response())
    monkeypatch.setattr(mistral_answers.requests, 'post', post)
    mistral_answers.answer([{'role': 'user', 'content': 'Bonjour'}], 'fr', 'synthetic', 'base', True,
                         profile=dial.resolve())
    payload = post.call_args.kwargs['json']
    selected = dial.resolve()
    assert mistral_settings.temperature_controlled(selected.model)
    assert 'temperature' not in payload['completion_args']
    # Mistral 5 series rejects builtin connectors (API 3004): the client-side
    # function tool is attached instead and the model decides when to search.
    assert payload['tools'] == [mistral_answers.SEARCH_FUNCTION_TOOL]
    assert post.call_count == 1  # ordinary question: no extra call
    assert 'Web search is available' not in payload['instructions']
    assert 'Web search is disabled' not in payload['instructions']
    assert 'search_web function tool' in payload['instructions']


def searched_body(text="Extraits du jour.", url="https://example.org/actu"):
    return {'outputs': [
        {'type': 'tool.execution', 'name': 'web_search', 'completed_at': '2026-12-21T10:00:00Z',
         'info': {'status': 'completed'}},
        {'type': 'message.output', 'role': 'assistant', 'content': [
            {'type': 'text', 'text': text},
            {'type': 'tool_reference', 'tool': 'web_search', 'title': 'Source', 'url': url}]}],
     'usage': {'prompt_tokens': 1, 'completion_tokens': 1, 'total_tokens': 2}}


def tool_call_body(query='dernieres nouvelles', call_id='fc_test123'):
    return {'outputs': [
        {'type': 'function.call', 'tool_call_id': call_id, 'name': 'search_web',
         'arguments': json.dumps({'query': query})}]}


@pytest.mark.parametrize('level', (5, 7))
def test_series5_model_tool_call_routes_search_through_the_backend(dial, monkeypatch, level):
    dial.set_level(level)
    sent = []
    responses = iter([response(body=tool_call_body()),          # dial model asks to search
                      response(body=searched_body()),            # backend executes web_search
                      response()])                               # dial model answers with the result

    def post(*args, **kwargs):
        sent.append(copy.deepcopy(kwargs['json']))
        return next(responses)

    monkeypatch.setattr(mistral_answers.requests, 'post', post)
    result = mistral_answers.answer(
        [{'role': 'user', 'content': 'Trouve les dernieres nouvelles'}], 'fr', 'synthetic', 'base', True,
        profile=dial.resolve(), intelligence_level=level)
    assert len(sent) == 3  # tool call + one bounded backend search + the dial profile answer
    ask, backend, final = sent
    # The immutable dial profile carries the client-side function tool, never the connector.
    assert ask['model'] == dial.resolve().model
    assert ask['tools'] == [mistral_answers.SEARCH_FUNCTION_TOOL]
    assert 'search_web function tool' in ask['instructions']
    # The search itself runs on the connector-capable backend model.
    assert backend['model'] == mistral_settings.RETRIEVAL_MODEL
    assert backend['tools'] == [{'type': 'web_search'}]
    assert 'Web search is available' in backend['instructions']
    assert 'dernieres nouvelles' in backend['inputs'][-1]['content']
    # The tool result goes back to the dial model; at most one tool round.
    assert final['tools'] == []
    call, tool_result = final['inputs'][-2:]
    assert call['type'] == 'function.call' and call['tool_call_id'] == 'fc_test123'
    assert tool_result['type'] == 'function.result' and tool_result['tool_call_id'] == 'fc_test123'
    assert 'https://example.org/actu' in tool_result['result']
    # status=searched comes from the backend execution actually observed.
    assert result['status'] == 'searched'
    assert result['search'] and result['references'][0]['url'] == 'https://example.org/actu'
    assert result['text'] == 'Bonjour.'  # the dial profile's answer text stands


@pytest.mark.parametrize('level', (5, 7))
def test_series5_search_failure_degrades_to_incomplete_notice(dial, monkeypatch, level):
    dial.set_level(level)
    sent = []
    responses = iter([response(body=tool_call_body()), response(503), response()])

    def post(*args, **kwargs):
        sent.append(copy.deepcopy(kwargs['json']))
        return next(responses)

    monkeypatch.setattr(mistral_answers.requests, 'post', post)
    result = mistral_answers.answer(
        [{'role': 'user', 'content': 'Trouve les dernieres nouvelles'}], 'fr', 'synthetic', 'base', True,
        profile=dial.resolve(), intelligence_level=level)
    assert len(sent) == 3
    assert sent[2]['tools'] == []
    assert 'Web search failed' in sent[2]['inputs'][-1]['result']
    assert result['status'] == 'search_incomplete'


def test_level1_never_searches_even_with_the_installation_switch(dial, monkeypatch):
    dial.set_level(1)
    post = Mock(return_value=response())
    monkeypatch.setattr(mistral_answers.requests, 'post', post)
    result = mistral_answers.answer(
        [{'role': 'user', 'content': 'Recherche les dernieres nouvelles'}], 'fr', 'synthetic', 'base', True,
        profile=dial.resolve(), intelligence_level=1)
    assert post.call_count == 1  # no retrieval call either
    payload = post.call_args.kwargs['json']
    assert payload['tools'] == []
    assert 'Web search is disabled' in payload['instructions']
    assert 'Web search is available' not in payload['instructions']
    assert result['status'] == 'search_disabled'


@pytest.mark.parametrize('level', (3, 9, 11))
def test_connector_levels_keep_builtin_web_search(dial, monkeypatch, level):
    dial.set_level(level)
    post = Mock(return_value=response())
    monkeypatch.setattr(mistral_answers.requests, 'post', post)
    mistral_answers.answer([{'role': 'user', 'content': 'Bonjour'}], 'fr', 'synthetic', 'base', True,
                         profile=dial.resolve(), intelligence_level=level)
    assert post.call_count == 1
    payload = post.call_args.kwargs['json']
    assert payload['tools'] == [{'type': 'web_search'}]
    assert 'Web search is available' in payload['instructions']


@pytest.mark.parametrize('status,field,retry', [(422, 'temperature', True), (400, 'reasoning_effort', True),
                                             (404, 'model', True), (400, 'inputs', False),
                                             (429, 'model', False), (503, 'temperature', False)])
def test_fallback_is_bounded_and_only_for_configuration_rejection(monkeypatch, status, field, retry):
    sent = []
    responses = iter([response(status, {'param': 'completion_args.' + field}), response()])
    def post(*args, **kwargs):
        sent.append(copy.deepcopy(kwargs['json']))
        return next(responses)
    monkeypatch.setattr(mistral_answers.requests, 'post', post)
    def invoke():
        return mistral_answers.answer([{'role': 'user', 'content': 'Bonjour'}], 'fr', 'synthetic',
                                     'configured-base', False, profile=intelligence.defaults()[11])
    if retry:
        assert invoke()['intelligence_fallback']
        assert len(sent) == 2
        assert sent[1]['model'] == 'configured-base'
        assert sent[1]['completion_args'] == {'max_tokens': 700, 'temperature': .2}
    else:
        with pytest.raises(requests.HTTPError):
            invoke()
        assert len(sent) == 1


def test_network_failures_never_replay(monkeypatch):
    post = Mock(side_effect=requests.Timeout())
    monkeypatch.setattr(mistral_answers.requests, 'post', post)
    with pytest.raises(requests.Timeout):
        mistral_answers.answer([{'role': 'user', 'content': 'hello'}], 'fr', 'k', 'base',
                               profile=intelligence.defaults()[11])
    post.assert_called_once()


def test_worker_freezes_config_before_start_and_changes_apply_next_time(dial, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    seen = []
    levels = []
    def answer(*args, **kwargs):
        entered.set()
        assert release.wait(2)
        seen.append(kwargs['intelligence_profile'])
        levels.append(kwargs['intelligence_level'])
        return {'display': 'ok', 'turn': None}
    monkeypatch.setattr(chat, 'call_answer', answer)
    dial.set_level(9)
    pending = chat.start_answer('', [{'role': 'user', 'content': 'hi'}], 'fr', ('conversations', False, 60), '')
    assert entered.wait(1)
    dial.set_level(11)
    release.set()
    pending[0].join(2)
    assert not pending[0].is_alive()
    assert seen == [intelligence.defaults()[9]]
    pending = chat.start_answer('', [], 'fr', ('conversations', False, 60), '')
    pending[0].join(2)
    assert seen[-1] == intelligence.defaults()[11]
    assert levels == [9, 11]


@pytest.mark.parametrize('level', intelligence.LEVELS)
def test_real_frame_status_preserves_input_pages_and_columns(dial, monkeypatch, level):
    monkeypatch.setattr(chat.time, 'sleep', lambda _: None)
    uart = VisibleUART()
    term = chat.Term(uart)
    view = terminal_display.View(term, '\n'.join(f'Line {n}' for n in range(54))).install()
    view.buffer = list('partially typed input')
    view.input()
    before = uart.lines()
    wire = len(uart.output)
    notice = intelligence.command(f'INTELLIGENCE {level}')
    view.status(notice)
    view.input()
    after = uart.lines()
    assert before[:20] == after[:20] and before[21:] == after[21:]
    assert after[20][35:39] == f'I:{level:02d}'
    assert after[20][39] == ' '
    assert 'INTELLIGENCE' in after[20]
    assert b'\x0c' not in uart.output[wire:]
    view.move(1)
    assert view.page == 1 and view.buffer == list('partially typed input')
    assert uart.lines()[20][35:39] == f'I:{level:02d}'
    terminal_display.View(term, 'Returned from menu').install()
    assert uart.lines()[20][35:39] == f'I:{level:02d}'


def test_real_dispatcher_never_calls_model_or_records_dial(dial):
    seen = []
    def answer(history, *args, **kwargs):
        seen.append((copy.deepcopy(history), kwargs['profile']))
        return {'status': 'ordinary', 'text': 'Bonjour', 'chunks': [], 'references': []}
    helper = startup.StartupTests()
    helper.run_session(startup.login_keys('fr') + submitted('hello') + submitted(':INTELLIGENCE 11')
                       + submitted(':INTELLIGENCE') + submitted(':INTELLIGENCE 10') + submitted('follow up'),
                       factual_reply=answer)
    assert len(seen) == 2
    assert seen[0][1].temperature == .2 and seen[1][1].temperature == 1.0
    assert [turn['content'] for turn in seen[1][0]] == ['hello', 'Bonjour', 'follow up']
    assert 'INTELLIGENCE' not in str(helper.memories[0].record.mock_calls)
    assert dial.level == 11


def test_admin_saves_validates_csrf_and_restores_without_restart(console, dial):
    client, headers, _ = console
    form = {}
    for n, p in intelligence.defaults().items():
        form.update({f'model_{n}': p.model, f'effort_{n}': p.reasoning_effort,
                     f'temperature_{n}': str(p.temperature)})
    assert client.post('/save-intelligence', data=form).status_code == 403
    assert client.post('/save-intelligence', data=form, headers=headers).status_code == 302
    old = dial.profiles_path.read_bytes()
    form['effort_9'] = 'none'
    client.post('/save-intelligence', data=form, headers=headers)
    assert dial.profiles_path.read_bytes() == old
    page = client.get('/?section=ai').text
    assert 'raisonnement non pris en charge' in page
    assert 'dial-model-11' in page and 'dial-temperature-1' in page
    dial.set_level(11)
    client.post('/save-intelligence', data={'restore': '1'}, headers=headers)
    assert dial.level == 11 and dial.profiles() == intelligence.defaults()
    assert not admin.ENV_FILE.exists()
    admin.restart_terminal.assert_not_called()


def test_service_config_ignores_dial(dial):
    before = mistral_settings.resolve({'MISTRAL_GMAIL_MODEL': 'mail'}, service='gmail')
    dial.set_level(11)
    assert mistral_settings.resolve({'MISTRAL_GMAIL_MODEL': 'mail'}, service='gmail') == before


def test_level_11_can_be_configured_independently(dial):
    data = profiles()
    data['11'] = {'model': 'custom-chat', 'reasoning_effort': '', 'temperature': 1.2}
    dial.save_profiles(data)
    assert dial.profiles()[9] == intelligence.defaults()[9]
    assert dial.profiles()[11] == intelligence.Profile('custom-chat', '', 1.2)


def test_pronote_routing_never_receives_dial_profile(dial, monkeypatch):
    dial.set_level(11)
    school = Mock()
    school.config.return_value = {'children': {'Alice': {}}}
    school.tools.return_value = [{'type': 'function'}]
    monkeypatch.setattr(chat, 'PROVIDER', 'mistral')
    monkeypatch.setattr(chat.pronote, 'backend', lambda: school)
    monkeypatch.setattr(chat.pronote_answers, 'school_tool_request', lambda *args: True)
    answer = Mock(return_value={'status': 'ordinary', 'text': 'Notes vérifiées', 'chunks': [], 'references': []})
    monkeypatch.setattr(mistral_answers, 'answer', answer)
    chat.call_answer('', [{'role': 'user', 'content': 'Notes Alice ?'}], 'fr', ('conversations', False, 60), '')
    assert answer.call_args.kwargs['pronote'] is school
    assert 'profile' not in answer.call_args.kwargs
    assert 'unhinged' not in answer.call_args.kwargs
    assert 'intelligence_level' not in answer.call_args.kwargs
    assert answer.call_args.args[3] == chat.MISTRAL_MODEL


def test_airzone_routing_never_receives_dial_profile(dial, monkeypatch):
    dial.set_level(11)
    monkeypatch.setattr(chat, 'PROVIDER', 'mistral')
    monkeypatch.setattr(chat.pronote, 'backend', lambda: None)
    monkeypatch.setattr(chat.home_config, 'enabled', lambda: True)
    monkeypatch.setattr(chat.airzone_answers, 'interested', lambda _: True)
    answer = Mock(return_value={'display': 'Zone confirmée', 'turn': None, 'airzone': True})
    monkeypatch.setattr(chat.airzone_answers, 'answer', answer)
    ordinary = Mock()
    monkeypatch.setattr(mistral_answers, 'answer', ordinary)
    chat.call_answer('', [{'role': 'user', 'content': 'Mets le salon à 20 degrés'}], 'fr',
                     ('conversations', False, 60), '')
    assert answer.call_args.args[3] == chat.MISTRAL_MODEL
    assert not answer.call_args.kwargs
    ordinary.assert_not_called()


def test_gmail_routing_never_receives_dial_profile(dial, monkeypatch):
    dial.set_level(11)
    monkeypatch.setattr(chat.gmail_mail, 'enabled', lambda: True)
    mail = Mock(draft=None, composition=None, recipient_choices=None)
    mail.handle.return_value = {'display': 'Courrier vérifié', 'turn': None}
    ordinary = Mock()
    monkeypatch.setattr(mistral_answers, 'answer', ordinary)
    chat.call_answer('', [{'role': 'user', 'content': 'MAIL'}], 'fr', ('conversations', False, 60), '', mail=mail)
    assert 'profile' not in mail.handle.call_args.kwargs
    ordinary.assert_not_called()


def test_school_backend_defensively_discards_profile_even_if_supplied(monkeypatch):
    from services import pronote_answers
    school = Mock()
    school.config.return_value = {'children': {'Alice': {}}}
    monkeypatch.setattr(pronote_answers, 'school_tool_request', lambda *args: True)
    answer = Mock(return_value={'private': True})
    monkeypatch.setattr(pronote_answers, 'answer', answer)
    result = mistral_answers.answer([{'role': 'user', 'content': 'Notes Alice'}], 'fr', 'key', 'base',
                                    pronote=school, profile=intelligence.defaults()[11], unhinged=True)
    assert result == {'private': True}
    assert 'profile' not in answer.call_args.kwargs
    assert 'unhinged' not in answer.call_args.kwargs
    assert 'intelligence_level' not in answer.call_args.kwargs
    assert answer.call_args.args[3] == 'base'


@pytest.mark.parametrize('level', intelligence.LEVELS)
def test_each_level_appends_its_approved_prompt_to_public_request(dial, monkeypatch, level):
    dial.set_level(level)
    monkeypatch.setattr(chat, 'PROVIDER', 'mistral')
    monkeypatch.setattr(chat, 'MISTRAL_KEY', 'synthetic-key')
    monkeypatch.setattr(chat.pronote, 'backend', lambda: None)
    monkeypatch.setattr(chat.home_config, 'enabled', lambda: False)
    post = Mock(return_value=response())
    monkeypatch.setattr(mistral_answers.requests, 'post', post)
    result = chat.call_answer('', [{'role': 'user', 'content': 'Que penses-tu de Tesla ?'}],
                              'fr', ('conversations', False, 60), '')
    assert result['turn']['content'] == 'Bonjour.'
    payload = post.call_args.kwargs['json']
    suffix = mistral_answers.PROMPT_FILE.with_name(f'intelligence_{level}_prompt.txt').read_text(encoding='utf-8')
    base = mistral_answers.request_payload([{'role': 'user', 'content': 'Que penses-tu de Tesla ?'}],
                                          'fr', dial.resolve().model, False)['instructions']
    assert payload['instructions'] == base + '\n\n' + suffix
    assert payload['model'] == dial.resolve().model
    if mistral_settings.temperature_controlled(dial.resolve().model) and dial.resolve().reasoning_effort:
        assert 'temperature' not in payload['completion_args']
    else:
        assert payload['completion_args']['temperature'] == dial.resolve().temperature
    assert 'FACTUAL AND OPERATIONAL RULES' in payload['instructions']
    if level == 11:
        assert '80 à 140 mots' in suffix


def test_browser_preview_uses_same_level_11_prompt(dial, console, monkeypatch):
    dial.set_level(11)
    monkeypatch.setattr(admin, 'llm_provider', lambda: 'mistral')
    monkeypatch.setattr(admin, 'mistral_key', lambda: 'synthetic-key')
    school = Mock()
    school.config.return_value = {'children': {}}
    monkeypatch.setattr(admin.pronote, 'backend', lambda: school)
    post = Mock(return_value=response())
    monkeypatch.setattr(mistral_answers.requests, 'post', post)
    admin.llm_answer('', 'Que penses-tu de Tesla ?')
    assert post.call_args.kwargs['json']['instructions'].endswith(
        mistral_answers.UNHINGED_PROMPT_FILE.read_text(encoding='utf-8'))
    dial.set_level(9)
    admin.llm_answer('', 'Que penses-tu de Tesla ?')
    assert 'RÉGIME DÉBRIDÉ' not in post.call_args.kwargs['json']['instructions']


def test_one_shot_dial_command_and_unprefixed_chat(dial):
    seen = []
    def answer(history, *args, **kwargs):
        seen.append((copy.deepcopy(history), kwargs['profile']))
        return {'status': 'ordinary', 'text': 'Bonjour', 'chunks': [], 'references': []}
    helper = startup.StartupTests()
    helper.run_session(startup.login_keys('fr') + submitted('hello') + submitted(':')
                       + submitted('INTELLIGENCE 11') + submitted('INTELLIGENCE 9'), factual_reply=answer)
    assert dial.level == 11
    assert len(seen) == 2
    assert seen[1][0][-1]['content'] == 'INTELLIGENCE 9'
    assert seen[1][1] == intelligence.defaults()[11]


@pytest.mark.parametrize('level', intelligence.LEVELS)
def test_intelligence_shorthand_levels_and_status(dial, level):
    assert f'{level:02d}' in intelligence.command(f'  i  {level}  ')
    assert dial.level == level
    assert f'{level:02d}' in intelligence.command('I')


@pytest.mark.parametrize('bad', ['0', '2', '10', '12', '05', 'x', '3 extra', '-1'])
def test_intelligence_shorthand_rejects_invalid_levels(dial, bad):
    assert intelligence.command('I ' + bad) == 'INTELLIGENCE : 1, 3, 5, 7, 9, 11'
    assert dial.level == 5


def test_real_dispatcher_shorthand_and_one_shot_are_local(dial):
    seen = []
    def answer(history, *args, **kwargs):
        seen.append((copy.deepcopy(history), kwargs['profile']))
        return {'status': 'ordinary', 'text': 'Bonjour', 'chunks': [], 'references': []}
    helper = startup.StartupTests()
    helper.run_session(startup.login_keys('fr') + submitted('hello') + submitted(':i 7')
                       + submitted(':I') + submitted(':I 10') + submitted(':')
                       + submitted('I 11') + submitted('I 9'), factual_reply=answer)
    assert dial.level == 11
    assert len(seen) == 2
    assert seen[1][0][-1]['content'] == 'I 9'
    assert seen[1][1] == intelligence.defaults()[11]
    assert ':i 7' not in str(helper.memories[0].record.mock_calls)


@pytest.mark.parametrize('level', intelligence.LEVELS)
def test_admin_edits_effective_prompt_without_touching_defaults(console, dial, level):
    client, headers, _ = console
    original = intelligence.load_prompt(level)
    original_file = (intelligence.ROOT / f'intelligence_{level}_prompt.txt').read_bytes()
    page = client.get('/?section=ai').text
    assert f'dial-prompt-panel-{level}' in page and f'dial-prompt-form-{level}' in page
    text = 'Instructions personnalisées : </textarea><script>bad()</script>'
    data = {'prompt': text, 'revision': intelligence.prompt_revision(original)}
    assert client.post(f'/intelligence-prompt/{level}', data=data).status_code == 403
    assert client.post(f'/intelligence-prompt/{level}', data=data, headers=headers).status_code == 302
    assert intelligence.load_prompt(level) == text
    assert (intelligence.ROOT / f'intelligence_{level}_prompt.txt').read_bytes() == original_file
    assert '&lt;/textarea&gt;&lt;script&gt;' in client.get('/?section=ai').text
    assert intelligence.controller.level == 5
    assert intelligence.Controller(dial.profiles_path.parent).profiles() == intelligence.defaults()
    # Stale pages cannot overwrite a more recent edit.
    client.post(f'/intelligence-prompt/{level}', data=data, headers=headers)
    assert 'autre page' in client.get('/?section=ai').text
    client.post(f'/intelligence-prompt/{level}', data={'restore': '1',
                'revision': intelligence.prompt_revision(text)}, headers=headers)
    assert intelligence.load_prompt(level) == original
    admin.restart_terminal.assert_not_called()


@pytest.mark.parametrize('text', ['', '   ', 'x' * 16001, 'bad\x00text'])
def test_invalid_prompt_keeps_previous_configuration(dial, text):
    before = intelligence.load_prompt(5)
    with pytest.raises(config_store.InvalidConfig):
        intelligence.save_prompt(5, text, intelligence.prompt_revision(before))
    assert intelligence.load_prompt(5) == before


def test_saved_prompt_reaches_provider_and_other_levels_stay_independent(dial, monkeypatch):
    old = intelligence.load_prompt(11)
    intelligence.save_prompt(11, 'Nouveau prompt niveau onze.', intelligence.prompt_revision(old))
    assert intelligence.load_prompt(9) != 'Nouveau prompt niveau onze.'
    post = Mock(return_value=response())
    monkeypatch.setattr(mistral_answers.requests, 'post', post)
    mistral_answers.answer([{'role': 'user', 'content': 'Bonjour'}], 'fr', 'synthetic', 'base',
                           profile=dial.profiles()[11], intelligence_level=11)
    assert post.call_args.kwargs['json']['instructions'].endswith('Nouveau prompt niveau onze.')
    assert post.call_args.kwargs['json']['completion_args']['temperature'] == dial.profiles()[11].temperature


def test_vibe_mapping_is_private_to_new_sessions(console, dial):
    client, headers, _ = console
    values = {f"vibe_{n}": f"alias-{n}" for n in intelligence.LEVELS}
    assert client.post("/save-vibe-models", data=values).status_code == 403
    assert client.post("/save-vibe-models", data=values, headers=headers).status_code == 302
    assert intelligence.vibe_aliases()["11"] == "alias-11"
    assert "alias-11" in client.get("/?section=ai").text
    values["vibe_11"] = "--other"
    client.post("/save-vibe-models", data=values, headers=headers)
    assert intelligence.vibe_aliases()["11"] == "alias-11"
    assert dial.profiles() == intelligence.defaults()
