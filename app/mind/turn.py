"""Provider-neutral tool-call contract. Model output proposes; Core authorizes."""
from typing import Literal, Union, Annotated
from pydantic import BaseModel, ConfigDict, Field, model_validator


class Arguments(BaseModel):
    model_config = ConfigDict(extra='forbid')


class StartArguments(Arguments):
    goal: str = Field(min_length=3, max_length=8000)
    capability: str | None = Field(default=None, pattern=r'^[a-z][a-z0-9_-]{0,63}$')
    provider: str | None = Field(default=None, pattern=r'^[a-z][a-z0-9_-]{0,63}$')
    providers: list[str] = Field(default_factory=list)
    provider_source_text: str | None = Field(default=None, max_length=1000)
    creation_requested: bool = False


class DefaultProviderArguments(Arguments):
    capability: str = Field(pattern=r'^[a-z][a-z0-9_-]{0,63}$')
    provider: str = Field(pattern=r'^[a-z][a-z0-9_-]{0,63}$')


class TargetArguments(Arguments):
    task_id: str = Field(pattern=r'^task_[a-f0-9]{32}$')


class ChangeArguments(TargetArguments):
    goal_revision: int = Field(ge=0)
    change: str = Field(min_length=3, max_length=8000)


class AnswerArguments(Arguments):
    question_id: str = Field(pattern=r'^question_[a-f0-9]{32}$')
    answer: str = Field(min_length=1, max_length=8000)


class StartCall(Arguments):
    name: Literal['start_task']
    arguments: StartArguments


class ReviseCall(Arguments):
    name: Literal['revise_task']
    arguments: ChangeArguments


class StatusCall(Arguments):
    name: Literal['get_task_status']
    arguments: TargetArguments


class CancelCall(Arguments):
    name: Literal['cancel_task']
    arguments: TargetArguments


class AnswerCall(Arguments):
    name: Literal['answer_question']
    arguments: AnswerArguments


class HealthCall(Arguments):
    name: Literal['get_system_status']
    arguments: Arguments


class DefaultProviderCall(Arguments):
    name: Literal['set_default_provider']
    arguments: DefaultProviderArguments


class PreferenceArguments(Arguments):
    key: str = Field(min_length=1, max_length=128)
    value: str = Field(min_length=1, max_length=1000)


class SetPreferenceCall(Arguments):
    name: Literal['set_user_preference']
    arguments: PreferenceArguments


class ReportIssueArguments(Arguments):
    issue: str = Field(min_length=3, max_length=4000)
    task_id: str | None = Field(default=None, pattern=r'^task_[a-f0-9]{32}$')
    skill_name: str | None = Field(default=None, pattern=r'^[a-z][a-z0-9_-]{0,63}$')


class ReportIssueCall(Arguments):
    name: Literal['report_issue']
    arguments: ReportIssueArguments


class ConnectOAuthArguments(Arguments):
    service_key: str = Field(pattern=r'^[a-z][a-z0-9_-]{0,63}$')


class ConnectOAuthCall(Arguments):
    name: Literal['connect_oauth']
    arguments: ConnectOAuthArguments


class InspectCapabilitiesCall(Arguments):
    name: Literal['inspect_capabilities']
    arguments: Arguments


class SearchMemoryArguments(Arguments):
    query: str = Field(min_length=2, max_length=500)
    limit: int = Field(default=6, ge=1, le=12)


class SearchMemoryCall(Arguments):
    name: Literal['search_memory']
    arguments: SearchMemoryArguments


class RecentTasksArguments(Arguments):
    limit: int = Field(default=5, ge=1, le=15)


class GetRecentTasksCall(Arguments):
    name: Literal['get_recent_tasks']
    arguments: RecentTasksArguments


class InspectSensesArguments(Arguments):
    resource: str = Field(pattern=r'^[a-z][a-z0-9_]{0,63}$')


class InspectSensesCall(Arguments):
    name: Literal['inspect_senses']
    arguments: InspectSensesArguments


class SelectProviderArguments(TargetArguments):
    provider: str = Field(pattern=r'^[a-z][a-z0-9_-]{0,63}$')


class SelectProviderCall(Arguments):
    name: Literal['select_provider']
    arguments: SelectProviderArguments


class ResolveScopeArguments(TargetArguments):
    answer: str = Field(min_length=1, max_length=8000)


class ResolveScopeCall(Arguments):
    name: Literal['resolve_scope']
    arguments: ResolveScopeArguments


class RecoverTaskArguments(TargetArguments):
    reason: str = Field(min_length=3, max_length=4000)


class RecoverTaskCall(Arguments):
    name: Literal['recover_task']
    arguments: RecoverTaskArguments


class CreateReminderArguments(Arguments):
    message: str = Field(min_length=2, max_length=2000)
    kind: Literal['reminder', 'task'] = 'reminder'
    effect: Literal['none', 'read', 'write'] = 'none'
    run_at_iso: str | None = Field(default=None, max_length=120)
    delay_minutes: float | None = Field(default=None, gt=0, le=525600)
    cron_expr: str | None = Field(default=None, max_length=100)
    interval_minutes: float | None = Field(default=None, ge=1, le=525600)
    timezone: str | None = Field(default=None, max_length=64)


class CreateReminderCall(Arguments):
    name: Literal['create_reminder']
    arguments: CreateReminderArguments


class ListRemindersCall(Arguments):
    name: Literal['list_reminders']
    arguments: Arguments


class ReminderTargetArguments(Arguments):
    job_id: str = Field(min_length=4, max_length=64)


class CancelReminderCall(Arguments):
    name: Literal['cancel_reminder']
    arguments: ReminderTargetArguments


class SnoozeReminderArguments(ReminderTargetArguments):
    delay_minutes: float | None = Field(default=None, gt=0, le=525600)
    run_at_iso: str | None = Field(default=None, max_length=120)


class SnoozeReminderCall(Arguments):
    name: Literal['snooze_reminder']
    arguments: SnoozeReminderArguments


ToolCall = Annotated[Union[StartCall, ReviseCall, StatusCall, CancelCall, AnswerCall, HealthCall,
                           DefaultProviderCall, SetPreferenceCall, ReportIssueCall,
                           ConnectOAuthCall, InspectCapabilitiesCall,
                           SearchMemoryCall, GetRecentTasksCall, InspectSensesCall,
                           SelectProviderCall, ResolveScopeCall, RecoverTaskCall,
                           CreateReminderCall, ListRemindersCall, CancelReminderCall, SnoozeReminderCall],
                     Field(discriminator='name')]


class PreferenceUpdate(Arguments):
    key: str = Field(min_length=1, max_length=64, pattern=r'^[a-z][a-z0-9_-]{0,63}$')
    value: str = Field(min_length=1, max_length=500)
    source_text: str = Field(min_length=3, max_length=1000)


class AssistantTurn(Arguments):
    reply: str = Field(default='', max_length=16000)
    tool_calls: list[ToolCall] = Field(default_factory=list, max_length=4)
    preference_updates: list[PreferenceUpdate] = Field(default_factory=list, max_length=8)

    @model_validator(mode='after')
    def validate_outcome(self):
        if not self.reply.strip() and not self.tool_calls and not self.preference_updates:
            raise ValueError('El turno debe contener una respuesta, una operación concreta o una preferencia')
        if len(self.tool_calls) > 1:
            read_only = {'search_memory', 'get_recent_tasks', 'inspect_senses'}
            if any(tc.name not in read_only for tc in self.tool_calls):
                raise ValueError('Solo se permite una herramienta de acción por turno')
        return self

    def intent(self):
        if not self.tool_calls:
            return {'action': 'GENERAL_CHAT', 'reply': self.reply}
        call = self.tool_calls[0]
        args = call.arguments.model_dump()
        if call.name == 'start_task':
            providers_list = []
            for p in (args.get('providers') or []):
                cleaned = str(p or '').strip().lower()
                if cleaned and cleaned not in providers_list:
                    providers_list.append(cleaned)
            single = args.get('provider')
            if single and single not in providers_list:
                providers_list.insert(0, single)
            effective_single = providers_list[0] if len(providers_list) == 1 else None
            return {'action': 'ACTION_REQUIRED', 'extracted_goal': args['goal'], 'reply': self.reply,
                    'capability': args.get('capability'),
                    'provider': effective_single,
                    'providers': providers_list,
                    'provider_source_text': args.get('provider_source_text'),
                    'creation_requested': args.get('creation_requested', False),
                    'tool_call': call.model_dump()}
        return {'action': 'TOOL_CALL', 'reply': self.reply, 'tool_call': call.model_dump()}
