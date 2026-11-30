"""How much an agent may do, and what each action costs in permission.

The levels follow the platform plan: reading is level 1, writing inside the project is 2,
running commands is 3, git is 4 and anything that changes the running system is 5. The
level is a property of the deployment, not of a model, so it is read from config once.
"""
from __future__ import annotations

import re

from .config import config

READ = 1
WRITE = 2
EXECUTE = 3
GIT = 4
DEPLOY = 5

GIT_COMMANDS = re.compile(r"\bgit\s+(?:push|merge|rebase|tag|reset\s+--hard)\b", re.I)
DEPLOY_COMMANDS = re.compile(
    r"\b(?:deploy|systemctl|service\s+\w+\s+(?:start|stop|restart)|docker|pkill|killall)\b", re.I)


def level_of_tool(name: str, arguments: dict) -> int:
    if name == "read_file":
        return READ
    if name == "write_file":
        return WRITE
    if name == "bash":
        command = str(arguments.get("command") or "")
        if DEPLOY_COMMANDS.search(command):
            return DEPLOY
        if GIT_COMMANDS.search(command):
            return GIT
        return EXECUTE
    return READ


def allowed(name: str, arguments: dict) -> str:
    """Why this call may not run at the configured level, or "" when it may."""
    needed = level_of_tool(name, arguments)
    current = config.permission_level
    if needed <= current:
        return ""
    return (f"ต้องมีสิทธิ์ระดับ {needed} สำหรับคำสั่งนี้ (ตอนนี้ระดับ {current}) "
            "ให้ขออนุมัติจากเจ้าของก่อน")
