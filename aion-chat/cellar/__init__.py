"""不知归酒窖独立领域模块对外统一门面。

主系统仅通过本模块的极简函数接入，不在主业务代码中分散实现酒窖逻辑；
模块停用或不可用时所有读取接口保守返回空值、不阻塞主服务与聊天链路。
"""

from .protocol import (
    CELLAR_ACTION_RE,
    CELLAR_PROFILE_READ_RE,
    CELLAR_PROFILE_UPDATE_RE,
    build_peer_dm_cellar_prompt,
    build_space_context_blocks,
    format_cellar_failure_notices,
    process_reply_commands,
    strip_cellar_commands,
)
from .schema import (
    CELLAR_CLOSE_ATTACHMENT_TYPE,
    CELLAR_MEMORY_EVENT_TYPES,
    CELLAR_OPEN_ATTACHMENT_TYPE,
    ensure_cellar_tables,
    is_memory_eligible_cellar_message,
)
from .service import (
    end_session_for_space,
    get_active_session_for_space,
    set_session_privacy_for_space,
)
from .state import (
    INTOXICATION_BLOCK_HEADER,
    SOBER_REVOCATION_NOTICE,
    build_actor_intoxication_prompt,
    is_cellar_enabled,
)

__all__ = [
    "CELLAR_ACTION_RE",
    "CELLAR_CLOSE_ATTACHMENT_TYPE",
    "CELLAR_MEMORY_EVENT_TYPES",
    "CELLAR_OPEN_ATTACHMENT_TYPE",
    "CELLAR_PROFILE_READ_RE",
    "CELLAR_PROFILE_UPDATE_RE",
    "INTOXICATION_BLOCK_HEADER",
    "SOBER_REVOCATION_NOTICE",
    "build_actor_intoxication_prompt",
    "build_peer_dm_cellar_prompt",
    "build_space_context_blocks",
    "end_session_for_space",
    "ensure_cellar_tables",
    "format_cellar_failure_notices",
    "get_active_session_for_space",
    "is_cellar_enabled",
    "is_memory_eligible_cellar_message",
    "process_reply_commands",
    "set_session_privacy_for_space",
    "strip_cellar_commands",
]
