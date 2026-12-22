"""Provider-neutral tool-call contract. Model output proposes; Core authorizes."""
from typing import Literal, Union, Annotated
from pydantic import BaseModel, ConfigDict, Field, model_validator


class Arguments(BaseModel):
    model_config = ConfigDict(extra='forbid')


class StartArguments(Arguments):
    goal: str = Field(min_length=3, max_length=8000)
    capability: str | None = Field(default=None, pattern=r'^[a-z][a-z0-9_-]{0,63}$')
    provider: str | None = Field(default=None, pattern=r'^[a-z][a-z0-9_-]{0,63}$')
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


ToolCall = Annotated[Union[StartCall, ReviseCall, StatusCall, CancelCall, AnswerCall, HealthCall,
                           DefaultProviderCall, SetPreferenceCall, ReportIssueCall,
                           ConnectOAuthCall, InspectCapabilitiesCall],
                     Field(discriminator='name')]


class PreferenceUpdate(Arguments):
    key: Literal['name', 'city', 'country', 'units', 'language', 'sign', 'timezone']
    value: str = Field(min_length=1, max_length=200)
    source_text: str = Field(min_length=3, max_length=1000)


class AssistantTurn(Arguments):
    reply: str = Field(default='', max_length=16000)
    tool_calls: list[ToolCall] = Field(default_factory=list, max_length=1)
    preference_updates: list[PreferenceUpdate] = Field(default_factory=list, max_length=8)

    @model_validator(mode='after')
    def validate_outcome(self):
        if not self.reply.strip() and not self.tool_calls and not self.preference_updates:
            raise ValueError('El turno debe contener una respuesta, una operación concreta o una preferencia')
        return self

    def intent(self):
        if not self.tool_calls:
            return {'action': 'GENERAL_CHAT', 'reply': self.reply}
        call = self.tool_calls[0]
        args = call.arguments.model_dump()
        if call.name == 'start_task':
            return {'action': 'ACTION_REQUIRED', 'extracted_goal': args['goal'], 'reply': self.reply,
                    'capability': args.get('capability'), 'provider': args.get('provider'),
                    'provider_source_text': args.get('provider_source_text'),
                    'creation_requested': args.get('creation_requested', False),
                    'tool_call': call.model_dump()}
        return {'action': 'TOOL_CALL', 'reply': self.reply, 'tool_call': call.model_dump()}
