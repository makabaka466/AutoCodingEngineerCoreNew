"""审批快照服务的历史模块名，共用同一份文件核对限额。"""

import sys

from autocoding_agent.services.approval import snapshot

sys.modules[__name__] = snapshot
