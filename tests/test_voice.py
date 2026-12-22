"""Voice organ tests: mailbox durability, transport facts/HTTP receipts, Telegram gateway, and conversation routing."""
import tempfile
import json
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

from tests.fixtures import Fixture
from app.mind.conversation import current_turn
from app.mind.coordinator import _typing_loop
from app.mind.verifier import verify_result
from app.voice.gateway.external_gateway import ExternalGateway
from app.voice.gateway.service_registry import validate_descriptor
from app.voice.gateway.telegram_gateway import TelegramHandler
from app.voice.help import HELP_BUTTONS, HELP_TEXT
from app.voice.mailbox import VoiceMailbox
from app.voice.voice import command, process_ordinary, urgent_command


class DependencyCacheTests(unittest.TestCase):
    def test_metadata_timeout_is_a_pre_dispatch_failure_and_never_calls_proxy(self):
        import requests
        from app.voice.runtime.docker_runtime import DockerRuntime
        from app.voice.runtime.dependencies import DependencyPreparationError
        runtime = DockerRuntime()
        runtime.wheels.prepare = Mock(side_effect=requests.ReadTimeout('fixture'))
        with patch('app.voice.runtime.docker_runtime.requests.post') as post:
            with self.assertRaises(DependencyPreparationError):
                runtime.submit({'dependencies': ['demo==1'], 'network': False})
        post.assert_not_called()

    def test_pinned_wheels_are_verified_reused_and_built_without_network(self):
        from types import SimpleNamespace
        import tarfile
        from app.voice.runtime.dependencies import WheelCache, build_context, sha, verify_cache
        with tempfile.TemporaryDirectory() as directory:
            name, raw = 'demo-1.0-py3-none-any.whl', b'fixture wheel bytes'
            def download(args, **kw):
                self.assertNotIn('BRAVE_SEARCH_API_KEY', kw['env'])
                self.assertIn('--only-binary=:all:', args)
                (Path(args[args.index('--dest')+1])/name).write_bytes(raw)
                return SimpleNamespace(returncode=0)
            runner = Mock(side_effect=download)
            releases = Mock(return_value=[{'filename': name, 'digests': {'sha256': sha(raw)}}])
            cache = WheelCache(directory, runner, releases)
            lock_id = cache.prepare(['demo==1.0'])
            self.assertEqual(cache.prepare(['demo==1.0']), lock_id)
            self.assertEqual(runner.call_count, 1)
            target = Path(directory)/'build.tar'
            build_context(cache.root, lock_id, ['demo==1.0'], target)
            with tarfile.open(target) as archive:
                dockerfile = archive.extractfile('Dockerfile').read().decode()
                self.assertIn('--no-index', dockerfile)
                self.assertIn('--require-hashes', dockerfile)
                self.assertNotIn('https:', dockerfile)
            with self.assertRaises(ValueError):
                verify_cache(cache.root, lock_id, ['other==1.0'])
            (cache.root/lock_id/name).write_bytes(b'corrupted')
            with self.assertRaises(ValueError):
                cache.prepare(['demo==1.0'])
            self.assertEqual(runner.call_count, 1, 'Corrupt caches must not silently redownload')

    def test_unpinned_url_and_yanked_artifacts_are_rejected(self):
        from types import SimpleNamespace
        from app.voice.runtime.dependencies import WheelCache, dependency_plan, sha
        for roots in [['requests'], ['https://example.org/p.whl'], ['demo==1', 'Demo==2']]:
            with self.subTest(roots=roots), self.assertRaises(ValueError):
                dependency_plan(roots)
        with tempfile.TemporaryDirectory() as directory:
            def download(args, **kw):
                (Path(args[args.index('--dest')+1])/'demo-1-py3-none-any.whl').write_bytes(b'x')
                return SimpleNamespace(returncode=0)
            releases = lambda *_: [{'filename': 'demo-1-py3-none-any.whl',
                                    'digests': {'sha256': sha(b'x')}, 'yanked': True}]
            with self.assertRaises(ValueError):
                WheelCache(directory, download, releases).prepare(['demo==1'])


class DocumentExtractionTests(unittest.TestCase):
    def test_real_csv_pdf_and_xlsx_with_path_and_expansion_limits(self):
        import zipfile
        from pypdf import PdfWriter
        from openpyxl import Workbook
        from app.voice.runtime.document_tools import read_document
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root/'sample.csv').write_text('nombre;valor\nuno;2\n', encoding='utf-8')
            self.assertIn('uno\t2', read_document('sample.csv', root)['text'])
            writer = PdfWriter(); writer.add_blank_page(width=100, height=100)
            writer.write(root/'scan.pdf')
            self.assertTrue(read_document('scan.pdf', root)['needs_ocr'])
            workbook = Workbook(); workbook.active.append(['value', 3]); workbook.active['A2'] = '=1+1'
            workbook.save(root/'book.xlsx'); workbook.close()
            result = read_document('book.xlsx', root)
            self.assertIn('value\t3', result['text']); self.assertNotIn('=1+1', result['text'])
            with self.assertRaises(ValueError):
                read_document('../secret.csv', root)
            with zipfile.ZipFile(root/'bomb.xlsx', 'w', compression=zipfile.ZIP_DEFLATED) as archive:
                archive.writestr('large.xml', b'x'*(8*1024*1024+1))
            with self.assertRaisesRegex(ValueError, 'Expanded workbook'):
                read_document('bomb.xlsx', root)


class ResearchSearchTests(unittest.TestCase):
    def test_model_rejection_journal_redacts_bounds_and_survives_restart(self):
        import sqlite3
        from app.voice.model_diagnostics import ModelDiagnostics
        from app.kernel.database import connection
        from app.kernel.tracing import trace_scope
        from app.pixy.budget import current_goal_revision
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'voice.sqlite3'
            journal=ModelDiagnostics(path,{'BRAVE_SEARCH_API_KEY':'dummy-secret-value'})
            token=current_goal_revision.set(('task_fixture',2))
            try:
                with trace_scope('trace-fixture'):
                    ref=journal.record('AssistantTurn','dummy-secret-value '+('x'*20000),
                        [{'type':'missing','loc':['tool_calls',0,'arguments','capability'],'input':'must not persist'}],
                        {'type':'object'},{'provider':'ollama','model':'fixture'})
            finally:
                current_goal_revision.reset(token)
            row=ModelDiagnostics(path).recent()[0]
            self.assertEqual(row['id'],ref['id']);self.assertEqual(row['task_id'],'task_fixture')
            self.assertEqual(row['trace_id'],'trace-fixture');self.assertTrue(row['truncated'])
            self.assertNotIn('dummy-secret-value',json.dumps(row))
            self.assertNotIn('must not persist',json.dumps(row))
            self.assertLessEqual(len(row['response_excerpt']),16000)
            for number in range(12):
                journal.record('AssistantTurn', '{}', [], {'type': 'object'}, {'model': str(number)})
            self.assertNotIn(ref['id'], [r['id'] for r in journal.recent()])
            self.assertEqual(journal.get(ref['id'])['task_id'], 'task_fixture')
            with connection(path) as conn, self.assertRaises(sqlite3.IntegrityError):
                conn.execute('DELETE FROM model_rejections')

    def test_configured_search_uses_voice_and_has_no_provider_fallback(self):
        from app.voice.gateway.research_search import ResearchSearch
        root = Path(__file__).resolve().parents[1]
        search = ResearchSearch(root / 'config', {'BRAVE_SEARCH_API_KEY': 'test-only'})
        with patch.object(search.gateway, 'request', return_value={
                'body': json.dumps({'web': {'results': [
                    {'title': 'Fuente', 'url': 'https://example.org/', 'description': 'Texto'},
                    {'title': 'Inválido', 'url': 'javascript:alert(1)'}]}}).encode()}) as request:
            result = search.search('consulta', 3)
            request.assert_called_once_with('brave_search', 'search', {'q': 'consulta', 'count': 3})
            self.assertEqual(result['provider'], 'brave')
            self.assertTrue(result['untrusted'])
            self.assertEqual(len(result['results']), 1)
        with patch.object(search.gateway, 'request', side_effect=RuntimeError('HTTP 429')) as request:
            with self.assertRaisesRegex(RuntimeError, '429'):
                search.search('consulta')
            self.assertEqual(request.call_count, 1)

    def test_missing_key_and_invalid_inputs_do_not_reach_transport(self):
        from app.voice.gateway.research_search import ResearchSearch
        search = ResearchSearch(Path(__file__).resolve().parents[1] / 'config', {})
        with patch.object(search.gateway, 'request') as request:
            with self.assertRaises(PermissionError):
                search.search('consulta')
            for query, limit in [('', 8), ('x ' * 76, 8), ('consulta', True), ('consulta', 21)]:
                with self.subTest(query=query, limit=limit), self.assertRaises(ValueError):
                    search.search(query, limit)
            request.assert_not_called()

    def test_search_configuration_matches_skill_descriptor(self):
        from app.voice.gateway.research_search import ResearchSearch
        root = Path(__file__).resolve().parents[1]
        descriptor = json.loads((root / 'skills/web-search/service.json').read_text(encoding='utf-8'))
        validate_descriptor(descriptor)
        search = ResearchSearch(root / 'config', {})
        op = search.gateway.services[descriptor['service_id']]['operations'][descriptor['operation']]
        for key in ('url', 'method', 'version', 'parameters', 'credential_header', 'credential_prefix'):
            self.assertEqual(op[key], descriptor[key])
        self.assertEqual(op['credential'], descriptor['credential_ref'])


class VoiceMailboxTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Path(self.temp.name) / 'control.sqlite3'
        self.mailbox = VoiceMailbox(self.db)

    def tearDown(self):
        self.temp.cleanup()

    def test_repeated_update_is_deduplicated_and_different_body_rejected(self):
        self.assertEqual(self.mailbox.accept('telegram:7', 'trace-7', '/make one'), 'pending')
        self.assertEqual(self.mailbox.accept('telegram:7', 'trace-other', '/make one'), 'pending')
        with self.assertRaises(ValueError):
            self.mailbox.accept('telegram:7', 'trace-7', '/make two')
        called = []
        self.mailbox.process_one(lambda source, trace, text: called.append((source, text)))
        self.assertEqual(called, [('telegram:7', '/make one')])
        self.assertEqual(self.mailbox.accept('telegram:7', 'trace-7', '/make one'), 'completed')

    def test_urgent_control_runs_while_normal_handler_is_blocked(self):
        entered, release = threading.Event(), threading.Event()
        self.mailbox.accept('telegram:1', 'trace-1', '/p diagnóstico lento')
        self.mailbox.accept('telegram:2', 'trace-2', '/cancel task-1', urgent=True)

        def slow(*_):
            entered.set()
            release.wait(2)

        thread = threading.Thread(target=lambda: self.mailbox.process_one(slow))
        thread.start()
        try:
            self.assertTrue(entered.wait(1))
            actions = []
            self.assertTrue(self.mailbox.process_one(lambda source, *_: actions.append(source), urgent=True))
            self.assertEqual(actions, ['telegram:2'])
        finally:
            release.set()
            thread.join(2)

    def test_uncertain_handler_and_telegram_delivery_are_not_replayed(self):
        self.mailbox.accept('telegram:3', 'trace-3', '/publish asset')
        with self.assertRaises(RuntimeError):
            self.mailbox.process_one(lambda *_: (_ for _ in ()).throw(RuntimeError('lost reply')))
        self.assertFalse(self.mailbox.process_one(lambda *_: self.fail('replayed command')))
        delivery = self.mailbox.enqueue('resultado')
        with self.assertRaises(RuntimeError):
            self.mailbox.deliver_one(lambda _: (_ for _ in ()).throw(RuntimeError('lost receipt')))
        self.assertFalse(self.mailbox.deliver_one(lambda _: self.fail('replayed delivery')))
        self.assertEqual(self.mailbox.pending_counts()['outbox']['unknown'], 1)
        self.assertEqual(self.mailbox.pending_counts()['inbox']['unknown'], 1)
        self.assertTrue(delivery.startswith('delivery-'))

    def test_delivery_chunks_keep_acknowledged_receipts_after_later_failure_and_restart(self):
        from app.kernel.database import connection
        journal = self.mailbox.journal
        root = journal.start('interaction', 'telegram:chunks', source='telegram:chunks', trace_id='trace-chunks')
        task = journal.start('task', 'task-chunks', parent_id=root, refs={'task_id': 'task-chunks'})
        delivery = self.mailbox.enqueue('private content ' * 400,
            {'cycle_id': task, 'task_id': 'task-chunks', 'source': 'telegram:chunks'})
        sender = Mock(side_effect=[{'ok': True, 'result': {'message_id': 401}}, TimeoutError('not persisted')])
        with self.assertRaises(TimeoutError):
            self.mailbox.deliver_one(sender)
        restarted = VoiceMailbox(self.db)
        self.assertFalse(restarted.deliver_one(sender))
        with connection(self.db) as conn:
            row = conn.execute('SELECT status,message_ids FROM voice_outbox WHERE delivery_id=?', (delivery,)).fetchone()
            cycle = conn.execute('SELECT * FROM journal_cycles WHERE object_id=?', (delivery,)).fetchone()
            events = conn.execute('SELECT phase,data FROM journal_events WHERE cycle_id=? ORDER BY sequence',
                                  (cycle['cycle_id'],)).fetchall()
        self.assertEqual(row['status'], 'unknown')
        self.assertEqual(json.loads(row['message_ids']), [401])
        self.assertEqual(cycle['parent_id'], task)
        self.assertEqual(cycle['root_id'], root)
        self.assertEqual(cycle['status'], 'unknown')
        receipts = [json.loads(event['data']) for event in events if event['phase'] == 'chunk_delivered']
        self.assertEqual([receipt['message_id'] for receipt in receipts], [401])
        self.assertNotIn('private content', json.dumps([dict(event) for event in events]))

    def test_invalid_telegram_receipt_never_claims_delivered(self):
        for receipt in [None, {'ok': True}, {'ok': False, 'result': {'message_id': 8}},
                        {'result': {'message_id': True}}, {'result': {'message_id': 0}}]:
            with self.subTest(receipt=receipt):
                self.mailbox.enqueue('answer')
                with self.assertRaises(ValueError):
                    self.mailbox.deliver_one(Mock(return_value=receipt))
        self.assertEqual(self.mailbox.pending_counts()['outbox'], {'unknown': 5})

    def test_sender_type_error_is_not_retried_after_possible_side_effect(self):
        sender = Mock(side_effect=TypeError('raised inside sender'))
        self.mailbox.enqueue('answer')
        with self.assertRaises(TypeError):
            self.mailbox.deliver_one(sender)
        self.assertEqual(sender.call_count, 1)
        self.assertFalse(self.mailbox.deliver_one(sender))

    def test_inbox_handler_closure_does_not_close_its_pending_delivery(self):
        from app.kernel.database import connection
        self.mailbox.accept('telegram:branches', 'trace-branches', 'private request')
        delivery_ids = []
        self.mailbox.process_one(lambda *_: delivery_ids.append(self.mailbox.enqueue('pending answer')))
        with connection(self.db) as conn:
            root = conn.execute("SELECT * FROM journal_cycles WHERE kind='interaction'").fetchone()
            delivery = conn.execute("SELECT * FROM journal_cycles WHERE kind='delivery'").fetchone()
        self.assertEqual(root['status'], 'completed')
        self.assertEqual(delivery['parent_id'], root['cycle_id'])
        self.assertEqual(delivery['status'], 'active')
        self.mailbox.deliver_one(lambda _: {'result': {'message_id': 91}})
        with connection(self.db) as conn:
            self.assertEqual(conn.execute('SELECT status FROM journal_cycles WHERE cycle_id=?',
                (delivery['cycle_id'],)).fetchone()[0], 'completed')

    def test_restart_records_interruption_without_replaying_inbox_or_delivery(self):
        from app.kernel.database import connection
        self.mailbox.accept('telegram:interrupted', 'trace-interrupted', 'input')
        delivery = self.mailbox.enqueue('answer')
        with connection(self.db) as conn:
            conn.execute("UPDATE voice_inbox SET status='processing'")
            conn.execute("UPDATE voice_outbox SET status='sending'")
        restarted = VoiceMailbox(self.db)
        self.assertFalse(restarted.process_one(Mock()))
        self.assertFalse(restarted.deliver_one(Mock()))
        with connection(self.db) as conn:
            cycles = conn.execute('SELECT kind,status FROM journal_cycles').fetchall()
            interrupted = conn.execute("SELECT COUNT(*) FROM journal_events WHERE phase='interrupted'").fetchone()[0]
        self.assertEqual({row['kind']: row['status'] for row in cycles},
                         {'interaction': 'unknown', 'delivery': 'unknown'})
        self.assertEqual(interrupted, 2)


class HttpReceiptTests(unittest.TestCase):
    def test_common_journal_preserves_http_error_and_separates_transport_branches(self):
        from app.kernel.journal import Journal
        from app.kernel.database import connection
        with tempfile.TemporaryDirectory() as folder:
            control = Path(folder) / 'control.sqlite3'
            journal = Journal(control)
            root = journal.start('interaction', 'telegram:http', trace_id='trace-http', source='telegram:http')
            task_cycle = journal.start('task', 'task-http', parent_id=root, refs={'task_id': 'task-http'})
            gateway = ExternalGateway(Path(folder) / 'absent.yaml', Mock(),
                db=Path(folder) / 'voice.sqlite3', execution_authority=Mock())
            gateway.journal = journal
            gateway._static_services = {'search': {'operations': {'query': {
                'url': 'https://example.org/search', 'parameters': ['q'], 'effect': 'read', 'version': 'v1'}}}}
            transport = Mock()
            transport.getresponse.return_value.status = 429
            task = {'id': 'task-http', 'execution_id': 'run-http', 'deadline': time.time() + 60}
            with patch('app.voice.gateway.external_gateway.socket.getaddrinfo',
                       return_value=[(None, None, None, None, ('8.8.8.8', 443))]), \
                 patch('app.voice.gateway.external_gateway.socket.create_connection'), \
                 patch('app.voice.gateway.external_gateway.ssl.create_default_context'), \
                 patch('app.voice.gateway.external_gateway.http.client.HTTPSConnection', return_value=transport):
                reply = gateway._mailbox_request(task, 'search-1',
                    {'service': 'search', 'operation': 'query', 'params': {'q': 'private search text'}})
            self.assertEqual(reply, {'error': 'RuntimeError'})
            with connection(control) as conn:
                mailbox = conn.execute("SELECT * FROM journal_cycles WHERE kind='gateway_request'").fetchone()
                provider = conn.execute("SELECT * FROM journal_cycles WHERE kind='provider_request'").fetchone()
                facts = [json.loads(row[0]) for row in conn.execute(
                    'SELECT data FROM journal_events WHERE cycle_id=?', (provider['cycle_id'],))]
                all_data = json.dumps([dict(row) for row in conn.execute('SELECT * FROM journal_events')])
            self.assertEqual(mailbox['parent_id'], task_cycle)
            provider_parent = journal.get(provider['parent_id'])
            self.assertEqual(provider_parent['kind'], 'gateway_attempt')
            self.assertEqual(provider_parent['parent_id'], mailbox['cycle_id'])
            self.assertEqual(provider['status'], 'failed')
            self.assertTrue(any(fact.get('http_status') == 429 and
                                fact.get('error_type') == 'ProviderHTTPError' for fact in facts))
            self.assertNotIn('private search text', all_data)
            self.assertNotIn('https://', all_data)

    def test_worker_thread_links_real_skill_use_and_rejected_replay_keeps_original_success(self):
        from app.kernel.journal import Journal
        from app.kernel.database import connection
        with tempfile.TemporaryDirectory() as folder:
            journal = Journal(Path(folder) / 'control.sqlite3')
            root = journal.start('interaction', 'telegram:worker', trace_id='trace-worker', source='telegram:worker')
            task_cycle = journal.start('task', 'task-worker', parent_id=root)
            execution = journal.start('skill_use', 'run-worker', parent_id=task_cycle,
                refs={'task_id': 'task-worker', 'execution_id': 'run-worker'})
            gateway = ExternalGateway(Path(folder) / 'absent.yaml', Mock(),
                db=Path(folder) / 'voice.sqlite3', execution_authority=Mock())
            gateway.journal = journal
            gateway._static_services = {'search': {'operations': {'query': {'effect': 'read', 'version': 'v1'}}}}
            gateway.request = Mock(return_value={'content_type': 'application/json', 'body': b'{"items":[]} '})
            task = {'id': 'task-worker', 'execution_id': 'run-worker', 'deadline': time.time() + 60}
            request = {'service': 'search', 'operation': 'query', 'params': {'q': 'first'}}
            outcomes = []
            errors = []
            def poll_worker():
                try:
                    outcomes.append(gateway._mailbox_request(task, 'request-1', request))
                except Exception as exc:
                    errors.append(exc)
            worker = threading.Thread(target=poll_worker)
            worker.start(); worker.join(timeout=5)
            self.assertFalse(worker.is_alive())
            self.assertEqual(errors, [])
            self.assertEqual(outcomes, [{'result': {'items': []}}])
            self.assertEqual(gateway._mailbox_request(task, 'request-1', request), outcomes[0])
            with self.assertRaises(PermissionError):
                gateway._mailbox_request(task, 'request-1', {**request, 'params': {'q': 'changed'}})
            self.assertEqual(gateway.request.call_count, 1)
            with connection(journal.path) as conn:
                operation = conn.execute("SELECT * FROM journal_cycles WHERE kind='gateway_request'").fetchone()
                attempts = conn.execute("SELECT * FROM journal_cycles WHERE kind='gateway_attempt' ORDER BY started_at").fetchall()
            self.assertEqual(operation['parent_id'], execution)
            self.assertEqual(operation['trace_id'], 'trace-worker')
            self.assertEqual(operation['root_id'], root)
            self.assertEqual(operation['status'], 'completed')
            self.assertEqual([attempt['status'] for attempt in attempts], ['completed', 'completed', 'rejected'])
            self.assertTrue(all(attempt['parent_id'] == operation['cycle_id'] for attempt in attempts))

    def test_mailbox_permission_rejection_is_durable_before_response_wrapper(self):
        from app.kernel.journal import Journal
        from app.kernel.database import connection
        with tempfile.TemporaryDirectory() as folder:
            control = Path(folder) / 'control.sqlite3'
            gateway = ExternalGateway(Path(folder) / 'absent.yaml', Mock())
            gateway.journal = Journal(control)
            workspace = Path(folder) / 'workspace'
            workspace.mkdir()
            request = workspace / '.voice-rejected.request.json'
            request.write_text('{}', encoding='utf-8')
            task = {'id': 'task-rejected', 'execution_id': 'run-rejected',
                    'artifact_hash': 'hash', 'authorized_hash': 'hash', 'manifest': {'capabilities': []}}
            gateway.process_mailbox(task, workspace)
            self.assertEqual(json.loads((workspace / '.voice-rejected.response.json').read_text()),
                             {'error': 'PermissionError'})
            with connection(control) as conn:
                row = conn.execute("SELECT * FROM journal_cycles WHERE kind='gateway_request'").fetchone()
                events = conn.execute('SELECT data FROM journal_events WHERE cycle_id=?', (row['cycle_id'],)).fetchall()
            self.assertEqual(row['status'], 'rejected')
            self.assertIn('PermissionError', json.dumps([dict(event) for event in events]))

    def test_failed_write_is_not_recorded_as_completed(self):
        from app.kernel.journal import Journal
        contract = {'kind': 'create', 'identity': None, 'correction': None,
                    'summary': {'name': 'Envío de correo', 'context': 'Correo solicitado'}}
        with tempfile.TemporaryDirectory() as folder:
            registry = Mock()
            registry.active_services.return_value = {'mail': {'operations': {
                'send': {'version': 'v1', 'effect': 'write', 'effect_contract': contract}}}}
            gateway = ExternalGateway(Path(folder) / 'absent.yaml', Mock(),
                                      db=Path(folder) / 'voice.sqlite3', registry=registry, execution_authority=Mock())
            gateway.journal = Journal(Path(folder) / 'control.sqlite3')
            gateway.request = Mock(side_effect=RuntimeError('provider unavailable'))
            task = {'id': 'task_' + 'a' * 32, 'execution_id': 'run_' + 'b' * 32,
                    'deadline': time.time() + 60}
            reply = gateway._mailbox_request(task, 'send-1', {
                'service': 'mail', 'operation': 'send', 'params': {'to': 'test@example.org'}})
            receipt = gateway.technical_receipts(task['id'], task['execution_id'], [
                {'service_id': 'mail', 'operation': 'send', 'version': 'v1'}])[0]
            self.assertEqual(reply, {'error': 'RuntimeError'})
            self.assertEqual(receipt['status'], 'uncertain')
            branch = gateway.journal.get(gateway.journal.cycle_id('gateway_request',
                task['execution_id'] + ':send-1'))
            self.assertEqual(branch['status'], 'unknown')

    def test_declared_write_identity_and_correction_guard(self):
        contract = {'kind': 'create', 'identity': {'source': 'response', 'field': 'id'},
                    'summary': {'name': 'Nota', 'context': 'Nota creada en Notes'},
                    'correction': {'service_id': 'notes', 'operation': 'update',
                                   'version': 'v1', 'identity_parameter': 'id',
                                   'questions': {'body': {
                                       'description': 'Contenido corregido de la nota',
                                       'question': '¿Qué debería decir la nota?'}}}}
        descriptor = {'service_id': 'notes', 'operation': 'create', 'version': 'v1',
                      'url': 'https://example.org/notes', 'method': 'POST',
                      'parameters': ['body'], 'content_types': ['application/json'],
                      'max_bytes': 10000, 'timeout': 5, 'per_minute': 10,
                      'effect': 'write', 'credential_ref': None,
                      'credential_header': 'Authorization', 'credential_prefix': '',
                      'effect_contract': contract}
        self.assertEqual(validate_descriptor(descriptor), descriptor)
        with self.assertRaises(ValueError):
            validate_descriptor({**descriptor, 'effect_contract': None})
        with self.assertRaises(ValueError):
            validate_descriptor({**descriptor, 'effect_contract': {
                **contract, 'summary': {'name': 'Nota', 'context': 'token=secreto'}}})
        with self.assertRaises(ValueError):
            validate_descriptor({**descriptor, 'effect_contract': {
                **contract, 'correction': {
                    'service_id': 'notes', 'operation': 'update',
                    'version': 'v1', 'identity_parameter': 'id'}}})
        with tempfile.TemporaryDirectory() as folder:
            registry = Mock()
            registry.active_services.return_value = {'notes': {'operations': {
                'create': {'version': 'v1', 'effect': 'write', 'effect_contract': contract},
                'update': {'version': 'v1', 'effect': 'write',
                           'effect_contract': {'kind': 'update',
                                               'identity': {'source': 'request', 'field': 'id'},
                                               'summary': {'name': 'Nota', 'context': 'Nota actualizada en Notes'},
                                               'correction': contract['correction']}}}}}
            gateway = ExternalGateway(Path(folder) / 'absent.yaml', Mock(),
                                      db=Path(folder) / 'voice.sqlite3', registry=registry, execution_authority=Mock())
            gateway.request = Mock(return_value={
                'content_type': 'application/json', 'body': b'{"id":"note-1"}'})
            task = {'id': 'task_' + 'a' * 32, 'execution_id': 'run_' + 'b' * 32,
                    'deadline': time.time() + 60}
            gateway._mailbox_request(task, 'create', {
                'service': 'notes', 'operation': 'create', 'params': {'body': 'draft'}})
            refs = [{'service_id': 'notes', 'operation': 'create', 'version': 'v1'}]
            receipt = gateway.technical_receipts(task['id'], task['execution_id'], refs)[0]
            self.assertEqual(receipt['resource_id'], 'note-1')
            self.assertEqual(receipt['effect_contract'], contract)
            self.assertEqual(receipt['summary'], contract['summary'])
            corrected = {**task, 'execution_id': 'run_' + 'c' * 32,
                         'effect_constraints': [{**contract['correction'], 'resource_id': 'note-1'}]}
            with self.assertRaises(PermissionError):
                gateway._mailbox_request(corrected, 'duplicate', {
                    'service': 'notes', 'operation': 'create', 'params': {'body': 'again'}})
            with self.assertRaises(PermissionError):
                gateway._mailbox_request(corrected, 'wrong-id', {
                    'service': 'notes', 'operation': 'update',
                    'params': {'id': 'note-2', 'body': 'fixed'}})
            gateway._mailbox_request(corrected, 'update', {
                'service': 'notes', 'operation': 'update',
                'params': {'id': 'note-1', 'body': 'fixed'}})
            gateway.request.assert_called_with('notes', 'update',
                                               {'id': 'note-1', 'body': 'fixed'}, expected_version='v1')

    def test_receipt_is_bound_to_execution_operation_and_schema(self):
        with tempfile.TemporaryDirectory() as folder:
            registry = Mock()
            registry.active_services.return_value = {'weather': {'operations': {
                'forecast': {'version': 'v1', 'effect': 'read'}}}}
            gateway = ExternalGateway(Path(folder) / 'absent.yaml', Mock(),
                                      db=Path(folder) / 'voice.sqlite3', registry=registry, execution_authority=Mock())
            gateway.request = Mock(return_value={
                'content_type': 'application/json',
                'body': b'{"temperature": 20, "rain": true}'})
            task = {'id': 'task_' + 'a' * 32, 'execution_id': 'run_' + 'b' * 32,
                    'deadline': time.time() + 60}
            gateway._mailbox_request(task, '.voice-1.request.json', {
                'service': 'weather', 'operation': 'forecast', 'params': {'city': 'Santiago'}})
            refs = [{'service_id': 'weather', 'operation': 'forecast', 'version': 'v1'}]
            facts = gateway.technical_receipts(task['id'], task['execution_id'], refs)
            self.assertEqual(len(facts), 1)
            self.assertEqual(facts[0]['effect'], 'read')
            criterion = {'kind': 'http_schema', 'service_id': 'weather',
                         'operation': 'forecast', 'version': 'v1', 'schema': {
                             'type': 'object', 'properties': {
                                 'temperature': {'type': 'number'},
                                 'rain': {'type': 'boolean'}},
                             'required': ['temperature', 'rain'],
                             'additionalProperties': False}}
            result = {'status': 'finished', 'returncode': 0}
            success, evidence = verify_result(result, criterion, folder, facts,
                                              task['execution_id'])
            self.assertTrue(success)
            self.assertEqual(evidence['receipts'][0]['schema_valid'], True)
            self.assertIsNone(verify_result(result, criterion, folder, facts,
                                             'run_' + 'c' * 32)[0])
            wrong = dict(criterion, schema={**criterion['schema'],
                         'required': ['temperature', 'rain', 'missing']})
            self.assertFalse(verify_result(result, wrong, folder, facts,
                                           task['execution_id'])[0])

    def test_owner_authorized_duplicate_risk_allows_one_pinned_write(self):
        contract = {'kind': 'create', 'identity': None, 'correction': None,
                    'summary': {'name': 'Nota', 'context': 'Creación en Notes'}}
        with tempfile.TemporaryDirectory() as folder:
            registry = Mock()
            registry.active_services.return_value = {'notes': {'operations': {
                'create': {'version': 'v1', 'effect': 'write', 'effect_contract': contract},
                'other': {'version': 'v1', 'effect': 'write', 'effect_contract': contract}}}}
            gateway = ExternalGateway(Path(folder) / 'absent.yaml', Mock(),
                                      db=Path(folder) / 'voice.sqlite3', registry=registry, execution_authority=Mock())
            gateway.request = Mock(return_value={
                'content_type': 'application/json', 'body': b'{"id":"note-2"}'})
            task = {'id': 'task_' + 'a' * 32, 'execution_id': 'run_' + 'b' * 32,
                    'deadline': time.time() + 60, 'state': 'RUNNING',
                    'new_effect_authorization': {
                        'id': 'choice-1', 'task_id': 'task_' + 'a' * 32,
                        'service_id': 'notes', 'operation': 'create', 'version': 'v1'}}
            with self.assertRaises(PermissionError):
                gateway._mailbox_request(task, 'wrong-operation', {
                    'service': 'notes', 'operation': 'other', 'params': {}})
            gateway._mailbox_request(task, 'first', {
                'service': 'notes', 'operation': 'create', 'params': {}})
            self.assertEqual(gateway.technical_receipts(task['id'], task['execution_id'],
                [{'service_id': 'notes', 'operation': 'create', 'version': 'v1'}]
                )[0]['new_effect_authorization_id'], 'choice-1')
            with self.assertRaises(PermissionError):
                gateway._mailbox_request(task, 'second', {
                    'service': 'notes', 'operation': 'create', 'params': {}})
            self.assertEqual(gateway.request.call_count, 1)

    def test_batch_write_has_one_receipt_per_explicit_item_identity(self):
        batch = {'request_field': 'items', 'response_field': 'results',
                 'index_field': 'index', 'identity_field': 'id',
                 'status_field': 'status', 'success_value': 'created',
                 'failure_value': 'failed'}
        contract = {'kind': 'create', 'identity': None, 'batch': batch,
                    'summary': {'name': 'Nota', 'context': 'Lote de Notes'},
                    'correction': {'service_id': 'notes', 'operation': 'update',
                                   'version': 'v1', 'identity_parameter': 'id',
                                   'questions': {'body': {
                                       'description': 'Contenido corregido de la nota',
                                       'question': '¿Qué debería decir la nota?'}}}}
        descriptor = {'service_id': 'notes', 'operation': 'create_batch', 'version': 'v1',
                      'url': 'https://example.org/batch', 'method': 'POST',
                      'parameters': ['items'], 'content_types': ['application/json'],
                      'max_bytes': 10000, 'timeout': 5, 'per_minute': 10,
                      'effect': 'write', 'credential_ref': None,
                      'credential_header': 'Authorization', 'credential_prefix': '',
                      'effect_contract': contract}
        self.assertEqual(validate_descriptor(descriptor), descriptor)
        with self.assertRaises(ValueError):
            validate_descriptor({**descriptor, 'effect_contract': {
                **contract, 'batch': {**batch, 'request_field': 'undeclared'}}})
        with tempfile.TemporaryDirectory() as folder:
            registry = Mock()
            registry.active_services.return_value = {'notes': {'operations': {
                'create_batch': {'version': 'v1', 'effect': 'write',
                                 'effect_contract': contract}}}}
            gateway = ExternalGateway(Path(folder) / 'absent.yaml', Mock(),
                                      db=Path(folder) / 'voice.sqlite3', registry=registry, execution_authority=Mock())
            task = {'id': 'task_' + 'a' * 32, 'execution_id': 'run_' + 'b' * 32,
                    'deadline': time.time() + 60, 'state': 'RUNNING'}
            request = {'service': 'notes', 'operation': 'create_batch',
                       'params': {'items': [{'body': 'first'}, {'body': 'second'}]}}
            refs = [{'service_id': 'notes', 'operation': 'create_batch', 'version': 'v1'}]
            gateway.request = Mock(return_value={'content_type': 'application/json',
                'body': b'{"results":[{"index":1,"status":"created","id":"note-2"},'
                        b'{"index":0,"status":"created","id":"note-1"}]}'})
            gateway._mailbox_request(task, 'batch-1', request)
            receipts = gateway.technical_receipts(task['id'], task['execution_id'], refs)
            self.assertEqual([item['resource_id'] for item in receipts], ['note-1', 'note-2'])
            self.assertEqual([item['item_index'] for item in receipts], [0, 1])
            self.assertEqual(len({item['request_id'] for item in receipts}), 2)
            self.assertTrue(all(item['parent_request_id'] == task['execution_id'] + ':batch-1'
                                for item in receipts))
            criterion = {'kind': 'http_schema', 'service_id': 'notes',
                         'operation': 'create_batch', 'version': 'v1',
                         'schema': {'type': 'object', 'properties': {
                             'results': {'type': 'array'}}, 'required': ['results'],
                             'additionalProperties': False}}
            verified, _ = verify_result({'status': 'finished', 'returncode': 0},
                                        criterion, folder, receipts, task['execution_id'])
            self.assertTrue(verified)
            gateway.request = Mock(return_value={'content_type': 'application/json',
                'body': b'{"results":[{"index":0,"status":"created","id":"note-3"},'
                        b'{"index":1,"status":"failed"}]}'})
            gateway._mailbox_request(task, 'batch-2', request)
            partial = gateway.technical_receipts(task['id'], task['execution_id'], refs)[2:]
            self.assertEqual([(item['status'], item['resource_id']) for item in partial],
                             [('completed', 'note-3'), ('failed', None)])
            verified, _ = verify_result({'status': 'finished', 'returncode': 0},
                                        criterion, folder, partial, task['execution_id'])
            self.assertIsNone(verified)
            gateway.request = Mock(return_value={'content_type': 'application/json',
                'body': b'{"results":[{"index":0,"status":"created","id":"same"},'
                        b'{"index":0,"status":"created","id":"other"}]}'})
            gateway._mailbox_request(task, 'batch-3', request)
            uncertain = gateway.technical_receipts(task['id'], task['execution_id'], refs)[4:]
            self.assertEqual([item['status'] for item in uncertain], ['unknown', 'unknown'])
            self.assertTrue(all(item['resource_id'] is None for item in uncertain))


class SkillUseAuditTests(unittest.TestCase):
    """Durable facts available to audit an existing skill's execution branches."""

    def gateway(self, folder):
        registry = Mock()
        registry.active_services.return_value = {'weather': {'operations': {
            'forecast': {'version': 'v1', 'effect': 'read'}}}}
        return ExternalGateway(Path(folder) / 'absent.yaml', Mock(),
            db=Path(folder) / 'voice.sqlite3', registry=registry,
            execution_authority=Mock())

    def test_sibling_execution_receipts_survive_restart_without_cross_attribution(self):
        with tempfile.TemporaryDirectory() as folder:
            gateway = self.gateway(folder)
            gateway.request = Mock(return_value={
                'content_type': 'application/json', 'body': b'{"temperature":20}'})
            request = {'service': 'weather', 'operation': 'forecast',
                       'params': {'city': 'Santiago'}}
            refs = [{'service_id': 'weather', 'operation': 'forecast', 'version': 'v1'}]
            task = {'id': 'task_' + 'a' * 32, 'execution_id': 'run_' + 'b' * 32,
                    'deadline': time.time() + 60}
            sibling = {**task, 'execution_id': 'run_' + 'c' * 32}
            for branch in (task, sibling):
                gateway._mailbox_request(branch, 'same-worker-local-id', request)
            self.assertEqual(gateway.request.call_count, 2)

            restarted = self.gateway(folder)
            restarted.request = Mock(side_effect=AssertionError('must reuse durable receipt'))
            branch_ids = []
            for branch in (task, sibling):
                self.assertEqual(restarted._mailbox_request(branch, 'same-worker-local-id', request),
                                 {'result': {'temperature': 20}})
                facts = restarted.technical_receipts(branch['id'], branch['execution_id'], refs)
                self.assertEqual(len(facts), 1)
                self.assertEqual(facts[0]['task_id'], branch['id'])
                self.assertEqual(facts[0]['execution_id'], branch['execution_id'])
                branch_ids.append(facts[0]['request_id'])
            self.assertEqual(len(set(branch_ids)), 2)
            self.assertEqual(restarted.technical_receipts('another-task', task['execution_id'], refs), [])
            self.assertEqual(restarted.technical_receipts(task['id'], task['execution_id'],
                [{**refs[0], 'version': 'v2'}]), [])
            with self.assertRaises(PermissionError):
                restarted._mailbox_request(task, 'same-worker-local-id',
                    {**request, 'params': {'city': 'another city'}})
            restarted.request.assert_not_called()

    def test_interrupted_transport_preserves_dispatch_identity_and_never_replays(self):
        from app.kernel.database import connection
        with tempfile.TemporaryDirectory() as folder:
            gateway = self.gateway(folder)
            # Emulate process death after the durable admission and before an outcome.
            gateway.request = Mock(side_effect=SystemExit('fixture process death'))
            task = {'id': 'task_' + 'a' * 32, 'execution_id': 'run_' + 'b' * 32,
                    'deadline': time.time() + 60}
            request = {'service': 'weather', 'operation': 'forecast', 'params': {}}
            with self.assertRaises(SystemExit):
                gateway._mailbox_request(task, 'interrupted', request)

            restarted = self.gateway(folder)
            restarted.request = Mock(side_effect=AssertionError('uncertain dispatch must not repeat'))
            self.assertEqual(restarted._mailbox_request(task, 'interrupted', request),
                             {'error': 'UnconfirmedPreviousRequest'})
            restarted.request.assert_not_called()
            with connection(restarted.db) as conn:
                fact = conn.execute('SELECT * FROM gateway_receipts WHERE request_id=?',
                                    (task['execution_id'] + ':interrupted',)).fetchone()
            self.assertEqual(fact['task_id'], task['id'])
            self.assertEqual(fact['execution_id'], task['execution_id'])
            self.assertEqual(fact['status'], 'sending')
            self.assertIsNone(fact['reply'])

    def test_receipt_verification_and_learning_share_the_same_execution_after_restart(self):
        from app.dreams.dreams import Dreams
        from app.kernel.database import connection
        with tempfile.TemporaryDirectory() as folder:
            gateway = self.gateway(folder)
            gateway.request = Mock(return_value={
                'content_type': 'application/json', 'body': b'{"temperature":20}'})
            task = {'id': 'task_' + 'a' * 32, 'execution_id': 'run_' + 'b' * 32,
                    'deadline': time.time() + 60, 'request': 'forecast'}
            gateway._mailbox_request(task, 'forecast-1',
                {'service': 'weather', 'operation': 'forecast', 'params': {'city': 'Santiago'}})
            refs = [{'service_id': 'weather', 'operation': 'forecast', 'version': 'v1'}]
            criterion = {'kind': 'http_schema', **refs[0], 'schema': {
                'type': 'object', 'properties': {'temperature': {'type': 'number'}},
                'required': ['temperature'], 'additionalProperties': False}}
            facts = self.gateway(folder).technical_receipts(task['id'], task['execution_id'], refs)
            success, evidence = verify_result({'status': 'finished', 'returncode': 0},
                criterion, folder, facts, task['execution_id'])
            self.assertTrue(success)
            db = Path(folder) / 'control.sqlite3'
            Dreams(db).record(task, success, evidence)
            self.assertFalse(Dreams(db).record(task, success, evidence))
            with connection(db) as conn:
                rows = conn.execute('SELECT * FROM task_observations').fetchall()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]['task_id'], task['id'])
            self.assertEqual(rows[0]['execution_id'], task['execution_id'])
            persisted = json.loads(rows[0]['evidence'])
            self.assertEqual(persisted['receipts'][0]['request_id'], facts[0]['request_id'])
            self.assertEqual(rows[0]['outcome'], 1)

    def test_delivered_skill_result_retains_branch_metadata_and_telegram_receipt(self):
        from app.kernel.database import connection
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'control.sqlite3'
            mailbox = VoiceMailbox(path)
            metadata = {'task_id': 'task_' + 'a' * 32, 'execution_id': 'run_' + 'b' * 32,
                        'conversation_id': 'conversation-fixture'}
            delivery = mailbox.enqueue('Skill result', metadata)
            sender = Mock(return_value={'result': {'message_id': 701}})
            self.assertTrue(mailbox.deliver_one(sender))
            sender.assert_called_once_with('Skill result', metadata)
            restarted = VoiceMailbox(path)
            self.assertFalse(restarted.deliver_one(sender))
            with connection(path) as conn:
                row = conn.execute('SELECT * FROM voice_outbox WHERE delivery_id=?',
                                   (delivery,)).fetchone()
            self.assertEqual(row['status'], 'delivered')
            self.assertEqual(json.loads(row['metadata']), metadata)
            self.assertEqual(json.loads(row['message_ids']), [701])
            self.assertIsNotNone(row['sent_at'])


class MultiConversationVoiceTests(Fixture):
    def setUp(self):
        super().setUp()
        self.owner = 'owner_123'
        self.chat = self.owner
        self.manager.telegram.user_id = self.owner
        self.sid = self.c.conversations.session(self.owner, self.chat)

    def tearDown(self):
        self.c._llm_executor.shutdown(wait=True)
        self.c._mailbox_executor.shutdown(wait=True)
        super().tearDown()

    def test_urgent_command_classification(self):
        """Conversation commands must be classified as urgent to avoid queue delays."""
        for cmd in ['/c', '/chats', '/new', '/clear', '/delete']:
            self.assertTrue(urgent_command(cmd), f"{cmd} should be urgent")
            self.assertTrue(urgent_command(f"{cmd} 2"), f"{cmd} with args should be urgent")
        self.assertFalse(urgent_command('/archive'))

    def test_help_buttons_and_text(self):
        self.assertEqual([button['label'] for button in HELP_BUTTONS[0]],
                         ['Mode nano', 'Mode low', 'Mode medium', 'Mode high'])
        self.assertEqual(HELP_BUTTONS[1][0]['label'], 'Ver modo actual')
        self.assertEqual(HELP_BUTTONS[2][0]['label'], 'Conexiones (/connect)')
        self.assertEqual(HELP_BUTTONS[2][1]['label'], 'Mis Chats')
        self.assertNotIn('/archive', HELP_TEXT)
        self.assertIn('/delete [número]', HELP_TEXT)

    def test_new_and_list_conversations_with_buttons(self):
        """Test creating multiple conversations and listing with interactive inline buttons."""
        active = self.c.conversations.list_conversations(self.owner, self.chat)
        self.assertEqual(len(active), 1)
        self.assertEqual(active[0]['title'], 'Chat Principal')
        self.assertEqual(active[0]['is_current'], 1)

        c2 = self.c.conversations.new_conversation(self.owner, self.chat, title='Análisis de rendimiento')
        self.assertIsNotNone(c2)
        self.assertEqual(c2['title'], 'Análisis de rendimiento')
        self.assertEqual(c2['is_current'], 1)

        active = self.c.conversations.list_conversations(self.owner, self.chat)
        self.assertEqual(len(active), 2)
        self.assertEqual(active[0]['id'], c2['id'])
        self.assertEqual(active[0]['is_current'], 1)
        self.assertEqual(active[1]['is_current'], 0)

        res = command(self.manager, 'telegram:msg1', '/chats')
        self.assertIsInstance(res, dict)
        self.assertIn('text', res)
        self.assertIn('buttons', res)

        text = res['text']
        self.assertIn('Conversaciones activas:', text)
        self.assertIn('1. [Actual] Análisis de rendimiento', text)
        self.assertIn('2. Chat Principal', text)

        buttons = res['buttons']
        self.assertEqual(len(buttons), 3)
        self.assertEqual(buttons[0][0]['value'], '/c 1')
        self.assertIn('[Actual]', buttons[0][0]['label'])
        self.assertEqual(buttons[1][0]['value'], '/c 2')
        self.assertEqual(buttons[2][0]['value'], '/new')
        self.assertEqual(buttons[2][1]['value'], '/clear')
        self.assertEqual(buttons[2][2]['value'], '/delete')

    def test_switch_conversation(self):
        """Test switching conversations via /c <index> and /c <name>."""
        c1_id = self.sid
        c2 = self.c.conversations.new_conversation(self.owner, self.chat, title='Docker logs')
        
        self.assertEqual(self.c.conversations.session(self.owner, self.chat), c2['id'])

        res = command(self.manager, 'telegram:msg2', '/c 2')
        self.assertIn('Chat activo: Chat Principal', res)
        self.assertEqual(self.c.conversations.session(self.owner, self.chat), c1_id)

        res = command(self.manager, 'telegram:msg3', '/c docker')
        self.assertIn('Chat activo: Docker logs', res)
        self.assertEqual(self.c.conversations.session(self.owner, self.chat), c2['id'])

        res = command(self.manager, 'telegram:msg4', '/c fantasma')
        self.assertIn('No se encontró la conversación', res)

    def test_switching_does_not_renumber_conversations(self):
        """Stable numeric commands must keep pointing at the listed conversation."""
        second = self.c.conversations.new_conversation(self.owner, self.chat, title='Segundo')
        before = self.c.conversations.list_conversations(self.owner, self.chat)
        self.assertEqual([c['title'] for c in before], ['Segundo', 'Chat Principal'])

        self.c.conversations.switch_conversation(self.owner, self.chat, '2')
        after = self.c.conversations.list_conversations(self.owner, self.chat)
        self.assertEqual([c['id'] for c in after], [c['id'] for c in before])
        self.assertEqual(after[0]['id'], second['id'])

    def test_clear_and_delete_current_conversation(self):
        """Test /clear and immediate deletion of the current chat."""
        res = command(self.manager, 'telegram:msg5', '/clear')
        self.assertIn('Conversación reiniciada.', res)

        active = self.c.conversations.list_conversations(self.owner, self.chat)
        self.assertEqual(len(active), 1)
        self.assertEqual(active[0]['title'], 'Nuevo chat')

        deleted_id = active[0]['id']
        res = command(self.manager, 'telegram:msg6', '/delete')
        self.assertTrue(res['text'].startswith('Chat eliminado: Nuevo chat'))
        self.assertEqual(self.c.conversations.get_conversation(deleted_id)['status'], 'deleted')
        active = self.c.conversations.list_conversations(self.owner, self.chat)
        self.assertEqual(len(active), 1)
        self.assertEqual(active[0]['title'], 'Chat Principal')

    def test_delete_conversation_by_number_only(self):
        self.c.conversations.new_conversation(self.owner, self.chat, title='Proyecto largo')
        active = self.c.conversations.list_conversations(self.owner, self.chat)
        target = active[1]
        res = command(self.manager, 'telegram:delete-number', '/delete 2')
        self.assertTrue(res['text'].startswith(f"Chat eliminado: {target['title']}"))
        self.assertEqual(self.c.conversations.get_conversation(target['id'])['status'], 'deleted')
        self.assertEqual(command(self.manager, 'telegram:delete-name', '/delete Proyecto largo'),
                         'Uso: /delete [número]')

    def test_delete_cancels_conversation_active_task(self):
        current = self.c.conversations.list_conversations(self.owner, self.chat)[0]
        self.store.create('telegram:active-delete', 'trabajo',
                          conversation_id=current['id'], state='RUNNING')
        result = command(self.manager, 'telegram:delete-active', '/delete')
        self.assertIn('cancel', result['text'].lower())
        self.assertEqual(next(t for t in self.store.all() if t['source'] == 'telegram:active-delete')['state'], 'CANCELLED')
        self.assertIsNotNone(self.c.conversations.get_conversation(current['id']))

    def test_delete_response_uses_replacement_conversation(self):
        doomed = self.c.conversations.new_conversation(
            self.owner, self.chat, title='Temporal')
        source = 'telegram:delete-routing'
        self.c.conversations.begin(source, 'trace-delete', '/delete', self.owner, self.chat)
        captured = {}

        def capture(text, buttons=None):
            captured.update(text=text, turn=dict(current_turn.get() or {}))

        with patch.object(self.c, 'notify', side_effect=capture):
            process_ordinary(self.manager, source, 'trace-delete', '/delete')

        active = self.c.conversations.list_conversations(self.owner, self.chat)[0]
        self.assertEqual(self.c.conversations.get_conversation(doomed['id'])['status'], 'deleted')
        self.assertIsNone(self.c.conversations.turn(source))
        self.assertTrue(captured['text'].startswith('Chat eliminado: Temporal'))
        self.assertEqual(captured['turn']['conversation_id'], active['id'])
        self.assertEqual(captured['turn']['title'], active['title'])

    def test_message_history_isolation(self):
        """Verify message history does not leak between distinct conversation sessions."""
        turn1 = self.c.conversations.begin('telegram:t1', 'trace1', 'Mensaje secreto en sesion 1', self.owner, self.chat)
        s1_id = turn1['conversation_id']
        self.c.conversations.delivered(s1_id, 'deliv-1', 'Respuesta secreta en sesion 1')

        history1 = self.c.conversations.history(s1_id)
        self.assertEqual(len(history1), 2)
        self.assertEqual(history1[0]['content'], 'Mensaje secreto en sesion 1')
        self.assertEqual(history1[1]['content'], 'Respuesta secreta en sesion 1')

        c2 = self.c.conversations.new_conversation(self.owner, self.chat, title='Sesion 2')
        s2_id = c2['id']

        history2 = self.c.conversations.history(s2_id)
        self.assertEqual(len(history2), 0)

        turn2 = self.c.conversations.begin('telegram:t2', 'trace2', 'Hola sesion 2', self.owner, self.chat)
        self.assertEqual(turn2['conversation_id'], s2_id)
        self.c.conversations.delivered(s2_id, 'deliv-2', 'Respuesta sesion 2')

        history2 = self.c.conversations.history(s2_id)
        self.assertEqual(len(history2), 2)
        self.assertEqual(history2[0]['content'], 'Hola sesion 2')
        self.assertEqual(history2[1]['content'], 'Respuesta sesion 2')

        history1 = self.c.conversations.history(s1_id)
        self.assertEqual(len(history1), 2)
        self.assertEqual(history1[0]['content'], 'Mensaje secreto en sesion 1')

    def test_supergroup_forum_topic_binding(self):
        """Verify Telegram Supergroup topics (thread_id) get isolated sessions and routing."""
        turn_t1 = self.c.conversations.begin('telegram:topic1', 'tr-top1', 'Pregunta en topico 100', self.owner, self.chat, thread_id=100)
        s_top100 = turn_t1['conversation_id']
        self.assertEqual(turn_t1['thread_id'], 100)

        turn_t2 = self.c.conversations.begin('telegram:topic2', 'tr-top2', 'Pregunta en topico 200', self.owner, self.chat, thread_id=200)
        s_top200 = turn_t2['conversation_id']
        self.assertEqual(turn_t2['thread_id'], 200)

        self.assertNotEqual(s_top100, s_top200)

        conv100 = self.c.conversations.get_conversation(s_top100)
        conv200 = self.c.conversations.get_conversation(s_top200)
        self.assertEqual(conv100['thread_id'], 100)
        self.assertEqual(conv200['thread_id'], 200)

        token = current_turn.set(turn_t1)
        try:
            self.manager.telegram.send_message.reset_mock()
            self.c.notify('Mensaje para topico 100')
            if self.c._mailbox_job:
                self.c._mailbox_job.result(timeout=5)
            self.manager.telegram.send_message.assert_called()
            kwargs = self.manager.telegram.send_message.call_args.kwargs
            self.assertEqual(kwargs.get('message_thread_id'), 100)
        finally:
            current_turn.reset(token)

    def test_auto_naming_from_first_message(self):
        """Initial generic conversation should auto-name from first non-command user message."""
        c = self.c.conversations.new_conversation(self.owner, self.chat, title='Nuevo chat')
        sid = c['id']

        self.c.conversations.begin('telegram:naming_test', 'tr_name', '¿Cómo configuro Brain en GCP?', self.owner, self.chat)
        
        updated = self.c.conversations.get_conversation(sid)
        self.assertEqual(updated['title'], '¿Cómo configuro Brain en GCP?')

    def test_auto_naming_from_conversacion_n(self):
        """Conversations titled 'Conversación N' from /new should auto-name on first user message."""
        c = self.c.conversations.new_conversation(self.owner, self.chat)
        sid = c['id']
        self.assertTrue(c['title'].startswith('Conversación '))

        self.c.conversations.begin('telegram:auto_name2', 'tr_name2', 'Explica los permisos de WireGuard', self.owner, self.chat)
        updated = self.c.conversations.get_conversation(sid)
        self.assertEqual(updated['title'], 'Explica los permisos de WireGuard')

    def test_rename_conversation(self):
        """Test /rename command for current conversation and by index."""
        res = command(self.manager, 'telegram:ren1', '/rename Proyecto Alpha')
        self.assertIn('Conversación renombrada a: Proyecto Alpha', res)

        c2 = self.c.conversations.new_conversation(self.owner, self.chat, title='Beta')
        
        res = command(self.manager, 'telegram:ren2', '/rename 2 Proyecto Omega')
        self.assertIn('Conversación renombrada a: Proyecto Omega', res)

        active = self.c.conversations.list_conversations(self.owner, self.chat)
        self.assertEqual(active[1]['title'], 'Proyecto Omega')


class TelegramGatewayTests(unittest.TestCase):
    def test_typing_indicator_targets_same_chat_and_topic(self):
        stop = threading.Event()
        telegram = Mock()
        telegram.send_chat_action.side_effect = lambda *args, **kwargs: stop.set()
        _typing_loop(telegram, '-100123', 77, stop, delay=0, interval=0.01)
        telegram.send_chat_action.assert_called_once_with(
            'typing', chat_id='-100123', message_thread_id=77)

    @patch('app.voice.gateway.telegram_gateway.requests.post')
    def test_telegram_chat_action_payload(self, post):
        post.return_value.json.return_value = {'ok': True}
        handler = TelegramHandler('token', 'owner')
        handler.send_chat_action('typing', chat_id='-100123', message_thread_id=77)
        self.assertEqual(post.call_args.kwargs['json'], {
            'chat_id': '-100123', 'action': 'typing', 'message_thread_id': 77})


if __name__ == '__main__':
    unittest.main()
