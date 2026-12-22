"""
项目配置里的小工具（纯函数，不连库）。

写作台 ``deskcore/core.py`` 的 ``open_project`` 用它解战术配置：库里的 ``tactics`` 存的是 JSON 字符串。
建项目、改设置、角色池那些网页界面 2026-12-22 随老工作台删了；建项目走写作台的 ``create_project`` 工具。
"""

from __future__ import annotations

import json


def get_tactic_prompt_suffix(project: dict, tactic_name: str) -> str:
    tactics = _parse_json_field(project.get("tactics"), [])
    for t in tactics:
        if t.get("name") == tactic_name:
            return t.get("prompt_suffix", "")
    return ""


def _parse_json_field(value, default):
    if value is None:
        return default
    if isinstance(value, (list, dict)):
        return value
    try:
        return json.loads(value)
    except (json.JSONDecodeError, TypeError):
        return default
