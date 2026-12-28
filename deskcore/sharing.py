"""写手把自己的规则分享给同事(docs/deskcore.md §3.69)。这里只有判断, 不碰库。

库里没有新列: 分享就是把写手名下那一行从 ``layer='personal'`` 换成 ``'team'``、``severity`` 记成 ``'soft'``(只作建议),
``user_id`` 还是他。原来的团队规则记在团队身份或更早的几个身份名下, 所以「团队层、软的、记在现在某位写手自己的身份名下」就是
那位写手分享的; 名字取自钥匙表。钥匙表里没有这个人了(离职、换了身份), 这条就当普通的团队规则。

谁能改团队层的规则(D-208 原来只有团队规则管理员; TV D-299 改成下面这样, 每次改动都留痕、能撤):
  · 写手分享的: 分享的人自己(别的写手只能对自己关掉);
  · 原来那些软的、只管一个项目的: 这个团队的写手都能停用、降回试用、恢复;
  · 硬约束、所有项目通用的: 还是只有团队规则管理员。
"""
from __future__ import annotations

from . import identity, store

NAMELESS = "同事"


def _soft(row: dict) -> bool:
    return (row.get("severity") or "soft").lower() != "hard"


def multi_writer(uid, team) -> bool:
    """写手有自己的身份(不是全队共用一个)。"""
    return bool(uid and team) and str(uid) != str(team)


def sharer(row: dict | None, team) -> str | None:
    """这条是哪位写手分享的(user_id); 不是分享来的回 None。"""
    row = row or {}
    uid = str(row.get("user_id") or "")
    shared = (uid and uid != str(team or "") and store.row_layer(row) == "team" and row.get("scope") == "project" and _soft(row)
              and uid in identity.personal_names())
    return uid if shared else None


def sharer_name(uid) -> str:
    return identity.personal_names().get(str(uid)) or NAMELESS


def others_advice(row: dict, uid) -> bool:
    """团队层里不是自己名下的软规则: 写手能只对自己关掉的就是这些。"""
    return store.row_layer(row) == "team" and _soft(row) and str(row.get("user_id") or "") != str(uid or "")


def someone_elses(row: dict, uid, team) -> bool:
    """记在别的写手个人名下的(同事分享的; 分享的人不在钥匙表里了也算)。录规则时他说的那句原话是跟写作台说的, 不给别人看。"""
    owner = str(row.get("user_id") or "")
    return bool(owner) and owner not in (str(uid or ""), str(team or ""))


def can_manage(row: dict | None, uid, team, admin: bool) -> bool:
    """这位写手能不能改这一条(停用、恢复、升降档、方向)。项目归不归这个团队由调用方另外核。"""
    if not row or not uid:
        return False
    if store.row_layer(row) == "personal":
        return str(row.get("user_id") or "") == str(uid)
    if admin:
        return True
    if not multi_writer(uid, team) or not _soft(row) or row.get("scope") != "project":
        return False
    return sharer(row, team) in (None, str(uid))
