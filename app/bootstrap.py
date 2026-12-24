"""Composition root. Domain ownership is explicit; transports stay in Voice."""
import os
import logging
from pathlib import Path
from app.kernel.database import connection
from app.kernel.events import Events
from app.kernel.journal import Journal
from app.kernel.scheduler import Scheduler
from app.kernel.control_plane import ControlPlane
from app.mind.identity import Identity
from app.mind.memory import MemoryEngine
from app.mind.state import StateManager
from app.mind.mind import Mind
from app.mind.brain import Brain
from app.mind.skill_selector import LocalEncoder, SkillSelector
from app.mind.action_planner import ActionPlanner
from app.hand.hand import Hand
from app.pixy.pixy import PixyMind
from app.pixy.rules import Rules
from app.dreams.dreams import Dreams
from app.heart.beat import Beat
from app.senses.senses import Senses, OBSERVERS
from app.pixy.authorization import AuthorizationStore
from app.heart.recovery import Recovery
from app.voice.runtime.recovery_runtime import ProxyRecoveryExecutor
from app.voice.secrets import Secrets, SecretCaptureService, CredentialStatusPort
from app.voice.oauth import OAuthManager
from app.voice.mailbox import VoiceMailbox
from app.voice.gateway.llm_gateway import LLMManager
from app.mind.brain import Brain, ModelController, DolphinController
from app.voice.gateway.telegram_gateway import TelegramHandler
from app.voice.gateway.external_gateway import ExternalGateway
from app.voice.gateway.service_registry import ServiceRegistry, HandServicePort, PixyServicePort, VoiceServicePort
from app.voice.gateway.asset_gateway import AssetGateway
from app.voice.gateway.observation_gateway import CoreEyes
from app.voice.runtime.docker_runtime import DockerRuntime
from app.voice.runtime.local_runtime import LocalRuntime


class ModuleManager:
    def __init__(self, config_dir='config', data_dir='data'):
        self.data_dir = Path(data_dir).resolve()
        self.control_db = self.data_dir/'control.sqlite3'
        self.journal = Journal(self.control_db)
        self.events = Events(self.control_db)
        self.scheduler = Scheduler(self.control_db, journal=self.journal, events=self.events)
        self.control = ControlPlane(self.control_db, self.events)
        self.voice_mailbox = VoiceMailbox(self.control_db)
        self.coordinator_control = self.control.ports.coordinator
        self.pixy_control = self.control.ports.pixy
        self.heart_control = self.control.ports.heart
        self.hand_control = self.control.ports.hand
        self.identity = Identity(self.data_dir/'mind'/'identity.yaml', self.data_dir/'memory'/'agent.md',
                                 db_path=self.control_db)
        self.memory = MemoryEngine(str(self.data_dir/'mind'),self.control_db,self.identity)
        self.curated_memory = self.memory.curated
        self.state = StateManager(str(self.data_dir),self.control_db)
        self.audit_db = self.control_db
        # Compatibility handle for code outside the composition root. Organs receive scoped ports.
        self.authorizations = self.control.authorizations
        self.recovery_executor = ProxyRecoveryExecutor()
        self.secrets = Secrets(self.data_dir)
        self.oauth = OAuthManager(config_dir, self.secrets, self.data_dir/'voice'/'voice.sqlite3')
        self.voice_credentials = CredentialStatusPort(self.secrets)
        self.secret_port = self.control.voice_secrets
        self.secret_capture = SecretCaptureService(self.secrets, self.secret_port)
        self.telegram = TelegramHandler(self.secrets.get('TELEGRAM_BOT_TOKEN'),self.secrets.get('TELEGRAM_USER_ID'))
        self.model_controller = ModelController(str(self.data_dir), self.secrets)
        self.model_controller.journal = self.journal
        self.dolphin = self.model_controller  # Backward compatibility alias
        provider = LLMManager(config_dir, str(self.data_dir/'voice'), self.memory, self.secrets, self.data_dir/'voice'/'voice.sqlite3', dolphin=self.model_controller)
        provider.journal = self.journal
        from app.mind.brain.transitions import TransitionManager
        self.model_transitions = TransitionManager(self.model_controller, provider.probe_nano, self.journal)
        self.model_transitions.mailbox = self.voice_mailbox
        provider.transitions = self.model_transitions
        self.brain = Brain(provider, controller=self.model_controller)
        self.llm = self.brain
        self.mind = Mind(
            self.brain,
            self.memory,
            capabilities_provider=lambda: self._domain_snapshot('capabilities'),
            senses_provider=lambda res: self.senses.listen(res) if hasattr(self, 'senses') else None,
            tasks_provider=lambda limit=5: (
                [
                    {
                        'id': t.get('id'),
                        'state': t.get('state'),
                        'request': str(t.get('request') or '')[:300],
                        'services': t.get('services'),
                        'error': t.get('error'),
                        'goal_revision': t.get('goal_revision'),
                    }
                    for t in self.coordinator.store.all()[-limit:]
                ]
                if hasattr(self, 'coordinator') and self.coordinator
                else []
            ),
        )
        self.pixy = PixyMind(self)
        self.rules = Rules(self.control_db)
        service_registry = ServiceRegistry(self.control_db)
        self.hand_services = HandServicePort(service_registry)
        self.pixy_services = PixyServicePort(service_registry)
        self.voice_services = VoiceServicePort(service_registry)
        self.hand = Hand(self.data_dir/'hand',self.pixy,self.events,recovery_executor=self.recovery_executor,
                         llm=self.llm,db_path=self.control_db,authorization_port=self.hand_control,
                         service_proposals=self.hand_services)
        self.hand.manager = self
        self.gateway = ExternalGateway(Path(config_dir)/'gateways.yaml',self.secrets,self.events,
                                       self.data_dir/'voice'/'voice.sqlite3',registry=self.voice_services,
                                       execution_authority=self.control.voice_execution,oauth=self.oauth)
        self.gateway.journal = self.journal
        encoder = None
        backend, model = os.getenv('KHAI_EMBED_BACKEND'), os.getenv('KHAI_EMBED_MODEL')
        if backend and model:
            try:
                encoder = LocalEncoder(backend, model)
            except (ImportError, OSError, ValueError) as exc:
                logging.getLogger(__name__).warning('Embedding local no disponible: %s', type(exc).__name__)
        threshold = os.getenv('KHAI_EMBED_THRESHOLD')
        margin = os.getenv('KHAI_EMBED_MARGIN')
        self.skill_selector = SkillSelector(self.hand.catalog, encoder, self.llm,
            threshold=float(threshold) if threshold and encoder else None,
            min_margin=float(margin) if margin and encoder else None)
        self.action_planner = ActionPlanner(self.llm, self.hand.catalog, memory=self.memory)
        choice = os.getenv('KHAI_RUNTIME','docker')
        if choice not in {'docker','local'}:
            raise ValueError('KHAI_RUNTIME must be docker or local')
        self.runtime = LocalRuntime(self.data_dir) if choice=='local' else DockerRuntime(self.data_dir)
        self.hand.capabilities = self.runtime.capabilities
        self.assets = AssetGateway(self.data_dir.parent/'other',self.data_dir/'voice'/'voice.sqlite3',self.pixy,self.events,self.hand)
        self.dreams = Dreams(self.control_db, self.rules, self.events, memory=self.memory, llm=self.llm)
        self.mind.dreams = self.dreams
        self.heart = Beat(self.data_dir,self.events)
        adapters = {name:lambda name=name:self._domain_snapshot(name) for name in OBSERVERS}
        adapters['model_rejection'] = self.brain.contract_rejection
        self.senses = Senses(self.data_dir/'senses'/'senses.sqlite3',adapters,CoreEyes(str(self.data_dir)))
        self.heart.recovery = Recovery(self.control_db,self.senses,self.hand,self.heart_control,self.events)
        self.heart.recovery.dreams = self.dreams

    def _domain_snapshot(self, name):
        if name == 'scheduler':
            sched = getattr(self, 'scheduler', None)
            if sched is not None and hasattr(sched, 'snapshot'):
                return sched.snapshot()
            return {'active_count': 0, 'pending_approval_count': 0, 'active_jobs': [], 'pending_approval_jobs': []}
        if name == 'dreams':
            dreams = getattr(self, 'dreams', None)
            if dreams is not None and hasattr(dreams, 'learning_overview'):
                return dreams.learning_overview(limit=12)
            return {'active_lessons': [], 'pending_lessons': [], 'active_rules': [], 'proposed_rules': []}
        if name == 'oauth':
            oauth = getattr(self, 'oauth', None)
            return {'connections': oauth.status_snapshot() if oauth is not None else []}
        if name == 'capabilities':
            oauth = getattr(self, 'oauth', None)
            catalog = getattr(getattr(self, 'hand', None), 'catalog', None)
            skills = []
            if catalog is not None and hasattr(catalog, 'active'):
                for rec in catalog.active():
                    spec = rec.get('spec') or {}
                    skills.append({
                        'skill_id': rec.get('skill_id'),
                        'capability': spec.get('capability'),
                        'provider': spec.get('provider'),
                        'services': [f"{s.get('service_id')}.{s.get('operation')}@{s.get('version')}"
                                     for s in spec.get('services') or []],
                    })
            approved_services = []
            for sid, sdata in sorted((self.gateway.services or {}).items()):
                for op_name, op_spec in sorted((sdata.get('operations') or {}).items()):
                    approved_services.append({
                        'service_id': sid,
                        'operation': op_name,
                        'version': op_spec.get('version'),
                        'effect': op_spec.get('effect'),
                    })
            return {
                'oauth_connections': oauth.status_snapshot() if oauth is not None else [],
                'active_skills': skills,
                'approved_services': approved_services,
                'commands': ['/connect [servicio]', '/models [1-5]', '/mode ?', '/p <consulta>', '/health', '/stop', '/help'],
            }
        if name == 'brain':
            return {**self.model_controller.transition_snapshot(), **self.brain.diagnostic_snapshot(),
                    'transition_manager': self.model_transitions.snapshot()}
        if name in {'database','storage','heart'}:
            return self.heart.run_diagnostic_fast()
        if name in {'runtime','docker'}:
            return {'implementation':type(self.runtime).__name__,'status':'configured'}
        if name=='network':
            with connection(self.events.path) as conn:
                rows = conn.execute("SELECT created_at,metadata FROM events WHERE module='voice' AND event_type='external_request' ORDER BY created_at DESC LIMIT 20").fetchall()
            return {'policy':'Voice-only; public DNS pinned; TLS verified; redirects denied',
                    'services':sorted(self.gateway.services),'recent':[dict(r) for r in rows]}
        if name=='security':
            return {'skill_network':'denied','worker_secrets':'absent','mutable_rules':'advisory_only'}
        if name=='webhook':
            return {'authentication':'owner ID and webhook secret','configured':len(os.getenv('TELEGRAM_WEBHOOK_SECRET',''))>=32}
        if name=='pixy':
            tasks = []
            if hasattr(self, 'coordinator') and self.coordinator:
                tasks = [dict(t) for t in self.coordinator.store.all()[-10:]]
            elif self.state:
                try:
                    import json
                    with connection(self.state.db_path) as conn:
                        rows = conn.execute("SELECT id, source, document FROM control_tasks ORDER BY rowid DESC LIMIT 10").fetchall()
                        tasks = [json.loads(r['document']) for r in rows]
                except Exception:
                    tasks = []
            return {'recent_tasks': tasks}
        with connection(self.events.path) as conn:
            row = conn.execute('SELECT COUNT(*) events,MAX(created_at) last_event FROM events WHERE module=?',(name,)).fetchone()
        return dict(row)
