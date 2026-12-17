"""config 里的数值项写坏了不能让 import 当场崩(ROC1.0 审查)。

config 是模块级求值, deskcore.app 间接 import 它: 原来 LIBRARIAN_TIMEOUT_SEC、MAX_INJECTED_MEMORIES_PER_SCOPE 等几项用裸
``float()`` / ``int()`` 解析, Railway 上有人手滑填成 ``60s``、``nan`` 或留个空值, uvicorn 就起不来、整个写作台不可用。
现在都走 ``config._bounded_number``: 写坏退回默认、越界夹到界内。

另钉根目录那三个花钱开关(合规复检 / 失败位补量 / 反馈归并)默认关: 它们只作用于已停服的 Streamlit/worker 路径,
线上写作台不读; 哪天重新拉起要 owner 批准后显式设 1。

用 runpy 换一套环境变量把 config.py 从头跑一遍, 不动已经 import 的那个 config。
"""
from __future__ import annotations

import os
import runpy
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

# 名字 → (默认值, 类型)
NUMBERS = {
    "LIBRARIAN_TIMEOUT_SEC": (60.0, float),
    "MAX_INJECTED_MEMORIES_PER_SCOPE": (18, int),
    "MEMORY_AUTO_CONFIRM_THRESHOLD": (3, int),
    "DEDUP_REGEN_MAX_RETRIES": (2, int),
    "DEDUP_SEMANTIC_THRESHOLD": (0.92, float),
    "MAX_IMAGE_DIMENSION": (1568, int),
    "SESSION_SEAL_THRESHOLD": (0.8, float),
}
SPEND_SWITCHES = ("ENABLE_COMPLIANCE_CHECK", "ENABLE_UNDERCOUNT_TOPUP", "ENABLE_MEMORY_MERGE")


def _config_with(env: dict) -> dict:
    saved = dict(os.environ)
    try:
        for name in (*NUMBERS, *SPEND_SWITCHES):
            os.environ.pop(name, None)
        os.environ.update(env)
        return runpy.run_path(str(ROOT / "config.py"))
    finally:
        os.environ.clear()
        os.environ.update(saved)


@pytest.mark.parametrize("raw", ["8s", "nan", "", "inf"])
@pytest.mark.parametrize("name", sorted(NUMBERS))
def test_a_bad_value_falls_back_to_the_default_instead_of_crashing_import(name, raw):
    default, typ = NUMBERS[name]
    got = _config_with({name: raw})[name]
    assert got == default and type(got) is typ


@pytest.mark.parametrize("name", sorted(NUMBERS))
def test_no_env_keeps_todays_default(name):
    default, typ = NUMBERS[name]
    got = _config_with({})[name]
    assert got == default and type(got) is typ


def test_good_values_still_win_and_out_of_range_is_clamped():
    cfg = _config_with({"LIBRARIAN_TIMEOUT_SEC": "45", "MAX_INJECTED_MEMORIES_PER_SCOPE": "24",
                        "SESSION_SEAL_THRESHOLD": "0.7", "MAX_IMAGE_DIMENSION": "99999"})
    assert cfg["LIBRARIAN_TIMEOUT_SEC"] == 45.0
    assert cfg["MAX_INJECTED_MEMORIES_PER_SCOPE"] == 24
    assert cfg["SESSION_SEAL_THRESHOLD"] == 0.7
    assert cfg["MAX_IMAGE_DIMENSION"] == 8192
    assert _config_with({"LIBRARIAN_TIMEOUT_SEC": "0"})["LIBRARIAN_TIMEOUT_SEC"] == 1.0


def test_zero_soft_rule_cap_still_means_the_default_in_deskcore():
    """MAX_INJECTED_MEMORIES_PER_SCOPE=0 原来就「视同默认, 不是关掉」(core.soft_rule_cap 的 ``or 18``): 下限放 0, 不夹成 1。"""
    assert _config_with({"MAX_INJECTED_MEMORIES_PER_SCOPE": "0"})["MAX_INJECTED_MEMORIES_PER_SCOPE"] == 0


@pytest.mark.parametrize("name", SPEND_SWITCHES)
def test_legacy_spend_switches_default_off_and_can_still_be_turned_on(name):
    assert _config_with({})[name] is False
    assert _config_with({name: "1"})[name] is True
    assert _config_with({name: "0"})[name] is False
