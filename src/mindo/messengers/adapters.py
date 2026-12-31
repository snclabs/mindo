"""Which adapter reaches which messenger."""

from mindo.config.model import Messenger
from mindo.messengers.base import Adapter, NotConnected
from mindo.messengers.slack import Slack


def make(messenger: Messenger, mode: str) -> Adapter:
    """The adapter for a messenger and a way to reach it. Raises NotConnected where there is
    none in this version."""
    if mode == "api" and messenger.kind == "slack":
        if messenger.bot_token is not None and messenger.app_token is not None:
            return Slack(messenger.bot_token.reveal(), messenger.app_token.reveal())
    raise NotConnected(f"{messenger.kind} cannot be reached by {mode} in this version of mindo")
