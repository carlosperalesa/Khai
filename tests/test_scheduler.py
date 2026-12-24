"""Unit tests for durable SQLite Scheduler, misfire handling, write confirmation per fire, and Telegram callbacks."""
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

from app.kernel.scheduler import (
    Scheduler,
    next_cron_run,
    parse_user_time_expression,
    reminder_buttons,
    write_confirmation_buttons,
)
from app.voice.buttons import validate_buttons
from app.voice.mailbox import VoiceMailbox
from app.mind.memory import MemoryEngine
from app.mind.coordinator import Coordinator
from app.mind.turn import AssistantTurn
from app.pixy.pixy import PixyMind
from app.kernel.database import connection


class SchedulerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db = self.root / 'control.sqlite3'
        self.mailbox = VoiceMailbox(self.db)
        self.scheduler = Scheduler(self.db)

    def tearDown(self):
        self.tmp.cleanup()

    def test_one_shot_reminder_fires_with_buttons_and_idempotency(self):
        now = 1_766_500_000.0
        job = self.scheduler.create_job(
            message='Apagar el horno',
            kind='reminder',
            delay_minutes=15,
            timezone_name='America/Santiago',
            now_ts=now,
        )
        self.assertEqual(job['status'], 'active')
        self.assertFalse(job['requires_approval'])
        validate_buttons(reminder_buttons(job['job_id']))

        # Not due yet
        self.assertEqual(self.scheduler.tick(now_ts=now + 60, mailbox=self.mailbox), [])

        # Due on time
        fired = self.scheduler.tick(now_ts=now + 15 * 60 + 5, mailbox=self.mailbox)
        self.assertEqual(len(fired), 1)
        self.assertEqual(self.scheduler.get_job(job['job_id'])['status'], 'completed')

        # Idempotency: second tick never duplicates
        self.assertEqual(self.scheduler.tick(now_ts=now + 15 * 60 + 10, mailbox=self.mailbox), [])

        with connection(self.db) as conn:
            rows = conn.execute('SELECT text, metadata FROM voice_outbox').fetchall()
        self.assertEqual(len(rows), 1)
        self.assertIn('Apagar el horno', rows[0]['text'])
        meta = json.loads(rows[0]['metadata'])
        labels = [b['label'] for row in meta['buttons'] for b in row]
        self.assertEqual(labels, ['10 min', '30 min', '1 hr', 'Otro', 'Listo'])

    def test_misfire_always_sends_with_delay_notice_regardless_of_elapsed_time(self):
        now = 1_766_500_000.0
        job = self.scheduler.create_job(
            message='Tomar medicamento',
            kind='reminder',
            delay_minutes=10,
            now_ts=now,
        )
        # Simulate 5 hours and 25 minutes outage past scheduled time
        late_now = now + 10 * 60 + (5 * 3600 + 25 * 60)
        fired = self.scheduler.tick(now_ts=late_now, mailbox=self.mailbox)
        self.assertEqual(len(fired), 1)

        with connection(self.db) as conn:
            row = conn.execute('SELECT text FROM voice_outbox').fetchone()
        self.assertIn('atrasado 5 h 25 min', row['text'])
        self.assertIn('Tomar medicamento', row['text'])

    def test_cron_read_only_task_direct_and_high_frequency_requires_pixy_approval(self):
        now = 1_766_500_000.0
        # Daily read-only task (>= 1h) -> active directly without y/n
        daily = self.scheduler.create_job(
            message='Dime el clima de hoy en Santiago',
            kind='task',
            effect='read',
            cron_expr='0 8 * * *',
            timezone_name='America/Santiago',
            now_ts=now,
        )
        self.assertEqual(daily['status'], 'active')
        self.assertFalse(daily['requires_approval'])

        # Fire the daily read-only task -> injected into voice_inbox
        due_ts = daily['next_run_at'] + 2
        fired = self.scheduler.tick(now_ts=due_ts, mailbox=self.mailbox)
        self.assertEqual(len(fired), 1)
        updated = self.scheduler.get_job(daily['job_id'])
        self.assertEqual(updated['status'], 'active')
        self.assertGreater(updated['next_run_at'], due_ts)
        with connection(self.db) as conn:
            inbox = conn.execute('SELECT text FROM voice_inbox').fetchall()
        self.assertEqual(len(inbox), 1)
        self.assertIn('clima', inbox[0]['text'])

        # High-frequency recurring task (< 1h) -> pending_approval
        fast = self.scheduler.create_job(
            message='Revisar estado cada 5 minutos',
            kind='task',
            effect='read',
            cron_expr='*/5 * * * *',
            timezone_name='America/Santiago',
            now_ts=now,
        )
        self.assertEqual(fast['status'], 'pending_approval')
        self.assertTrue(fast['requires_approval'])
        with self.assertRaises(PermissionError):
            self.scheduler.approve_job(fast['job_id'], authorized_by='user:direct')
        approved = self.scheduler.approve_job(fast['job_id'], authorized_by='pixy_root:telegram:1')
        self.assertEqual(approved['status'], 'active')

    def test_write_task_asks_confirmation_on_every_fire_without_permanent_authority(self):
        now = 1_766_500_000.0
        job = self.scheduler.create_job(
            message='Borrar correo promocional de hoy',
            kind='task',
            effect='write',
            cron_expr='0 9 * * *',
            timezone_name='America/Santiago',
            now_ts=now,
        )
        # Can be scheduled without permanent write permission
        self.assertEqual(job['status'], 'active')
        self.assertFalse(job['requires_approval'])

        # Fire 1 -> MUST NOT enqueue in voice_inbox; MUST ask confirmation in voice_outbox
        due1 = job['next_run_at'] + 1
        fired1 = self.scheduler.tick(now_ts=due1, mailbox=self.mailbox)
        self.assertEqual(len(fired1), 1)
        fire_id_1 = fired1[0]['fire_id']
        validate_buttons(write_confirmation_buttons(job['job_id'], fire_id_1))

        with connection(self.db) as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM voice_inbox').fetchone()[0], 0)
            outbox = conn.execute('SELECT text, metadata FROM voice_outbox').fetchone()
        self.assertIn('Tienes programado', outbox['text'])
        self.assertIn('¿Quieres que lo ejecute ahora?', outbox['text'])

        # User confirms Fire 1 -> now enqueues into voice_inbox
        res_yes = self.scheduler.confirm_fire(fire_id_1, True, decided_by='telegram:1', mailbox=self.mailbox)
        self.assertEqual(res_yes['status'], 'confirmed')
        with connection(self.db) as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM voice_inbox').fetchone()[0], 1)

        # Re-confirming is idempotent
        res_dup = self.scheduler.confirm_fire(fire_id_1, True, decided_by='telegram:1', mailbox=self.mailbox)
        self.assertTrue(res_dup['already_decided'])

        # Fire 2 (next day) -> asks confirmation AGAIN (no permanent write authority!)
        due2 = self.scheduler.get_job(job['job_id'])['next_run_at'] + 1
        fired2 = self.scheduler.tick(now_ts=due2, mailbox=self.mailbox)
        self.assertEqual(len(fired2), 1)
        fire_id_2 = fired2[0]['fire_id']
        res_no = self.scheduler.confirm_fire(fire_id_2, False, decided_by='telegram:2', mailbox=self.mailbox)
        self.assertEqual(res_no['status'], 'skipped')
        with connection(self.db) as conn:
            # Still only 1 execution in voice_inbox
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM voice_inbox').fetchone()[0], 1)

    def test_coordinator_callbacks_snooze_other_done_and_pixy_approval(self):
        mem = MemoryEngine(str(self.root / 'mind'), db_path=self.db)
        mgr = SimpleNamespace(
            memory=mem,
            scheduler=self.scheduler,
            voice_mailbox=self.mailbox,
            state=SimpleNamespace(db_path=self.db),
            data_dir=self.root,
            control_db=self.db,
            audit_db=self.db,
            llm=MagicMock(),
            telegram=MagicMock(),
            events=MagicMock(),
            journal=None,
            authorizations=None,
            coordinator=None,
            rules=None,
            dreams=None,
            pixy_services=None,
            voice_services=None,
            oauth=None,
            hand=MagicMock(),
            heart=MagicMock(),
            runtime=MagicMock(),
        )
        mgr.pixy = PixyMind(mgr)
        coord = Coordinator(mgr)
        mgr.coordinator = coord
        cid = 'conv_test_1'

        # Validate AssistantTurn schema accepts new reminder tools
        turn = AssistantTurn.model_validate({
            'reply': 'Listo.',
            'tool_calls': [{'name': 'create_reminder', 'arguments': {
                'message': 'Llamar al doctor', 'kind': 'reminder', 'delay_minutes': 20
            }}],
            'preference_updates': [],
        })
        self.assertEqual(turn.intent()['tool_call']['name'], 'create_reminder')

        # 1. Create reminder via dispatch_tool
        task = coord.store.create('telegram:100', 'Recuerdame en 20 min llamar al doctor', conversation_id=cid)
        reply = coord.dispatch_tool(task, turn.intent()['tool_call'])
        self.assertIn('Recordatorio rem_', reply)
        jobs = self.scheduler.list_jobs(statuses=['active'])
        self.assertEqual(len(jobs), 1)
        jid = jobs[0]['job_id']

        # 2. Tap '30 min' button callback
        r_snooze = coord.handle_reply('telegram:101', f'rem_snooze:{jid}:30', cid)
        self.assertTrue(r_snooze.handled)
        self.assertIn('Pospuesto 30 min', r_snooze.text)

        # 3. Tap 'Otro' button -> reply 'en 45 min'
        r_other = coord.handle_reply('telegram:102', f'rem_other:{jid}', cid)
        self.assertTrue(r_other.handled)
        self.assertIn('En cuánto tiempo', r_other.text)
        r_custom = coord.handle_reply('telegram:103', 'en 45 min', cid)
        self.assertTrue(r_custom.handled)
        self.assertIn('reprogramado', r_custom.text)

        # 4. Tap 'Listo' button
        r_done = coord.handle_reply('telegram:104', f'rem_done:{jid}', cid)
        self.assertTrue(r_done.handled)
        self.assertEqual(self.scheduler.get_job(jid)['status'], 'completed')

        # 5. High-frequency task via dispatch_tool -> Pixy root proposal -> 'y' activates
        task_hf = coord.store.create('telegram:105', 'Revisa cada 10 min', conversation_id=cid)
        hf_reply = coord.dispatch_tool(task_hf, {
            'name': 'create_reminder',
            'arguments': {'message': 'Revisar servidor', 'kind': 'task', 'effect': 'read', 'interval_minutes': 10},
        })
        self.assertIn("Responde 'y'", hf_reply)
        pixy_ok = mgr.pixy.direct_response('y', source='telegram:106')
        self.assertIn('aprobada y activada', pixy_ok)


if __name__ == '__main__':
    unittest.main()
