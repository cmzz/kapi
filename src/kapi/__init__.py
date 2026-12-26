"""kapi: Agent skill 的确定性执行层 CLI（执行机械动作，让 LLM 专注决策）。"""

__version__ = "2.0.2"

from . import _legacy as _legacy

_legacy.migrate_env()
