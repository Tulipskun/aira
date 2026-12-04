"""How much an agent may do, and what each action costs in permission.

Reading is level 1 and writing inside the project is 2. The level is a property of the
deployment, not of a model, so it is read from config once. There is no level for running
commands here: this deployment offers no shell.
"""
from __future__ import annotations

from .config import config

READ = 1
WRITE = 2


def level_of_tool(name: str, arguments: dict) -> int:
    if name == "send_file":
        return READ
    if name in {"write_file", "edit_file"}:
        return WRITE
    return READ


def allowed(name: str, arguments: dict) -> str:
    """Why this call may not run at the configured level, or "" when it may."""
    needed = level_of_tool(name, arguments)
    current = config.permission_level
    if needed <= current:
        return ""
    return (f"ต้องมีสิทธิ์ระดับ {needed} สำหรับคำสั่งนี้ (ตอนนี้ระดับ {current}) "
            "ให้ขออนุมัติจากเจ้าของก่อน")
