"""Modular coordination package split by responsibility."""
from app.mind.coordination.presentation import (
    _typing_loop,
    normalize_manifest,
    _humanize_missing_question,
    humanize_worker_output,
)
from app.mind.coordination.conversation_mixin import ConversationCoordinationMixin
from app.mind.coordination.replies_mixin import ReplyCoordinationMixin
from app.mind.coordination.recipes_mixin import RecipeAndControlMixin
from app.mind.coordination.state_machine_mixin import StateMachineMixin

__all__ = [
    '_typing_loop',
    'normalize_manifest',
    '_humanize_missing_question',
    'humanize_worker_output',
    'ConversationCoordinationMixin',
    'ReplyCoordinationMixin',
    'RecipeAndControlMixin',
    'StateMachineMixin',
]
