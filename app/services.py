"""业务服务层。

设计要点：
- workshop_count / switch_ref 是预计算结果，补录、撤回、划转都做增量维护，
  网页读数直接取 workshop_count，不重扫 inspection 明细。
- switch_team 记录“车间 × 道岔 × 工班”的合巡关系（每班引用笔数），
  是分摊的唯一依据；team_allocation 保存精确份额与向下截断到百分之一台后的
  最终分摊。日常补录/撤回只改动受影响道岔的合巡关系，并只重排受影响车间的
  百分位余量，不重算整月、也不读 inspection 明细。
- inspection_ledger 记录每笔改动，并把“当时归属下”的车间台数快照一并入账；
  meta.ledger_seq 是单调水位，划转生效时用它校验准备期后有无新改动。
- 划转分两阶段：prepare 只在只读事务外做预计算（读明细），
  apply 在单个写事务里按预计算结果做增量更新，不再扫描巡检明细。
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from fractions import Fraction

from . import db

# 合巡分摊派生数据的版本号：老数据卷首次启动时据此一次性回填
DERIVED_VERSION = 1

ACTIVE = "ACTIVE"
WITHDRAWN = "WITHDRAWN"
PENDING = "PENDING"
EFFECTIVE = "EFFECTIVE"
FAILED = "FAILED"


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _begin(conn: sqlite3.Connection) -> None:
    conn.execute("BEGIN IMMEDIATE")


def _seq(conn: sqlite3.Connection) -> int:
    row = conn.execute(
        "SELECT value FROM meta WHERE key='ledger_seq'"
    ).fetchone()
    return int(row["value"])


def _workshop_count(
    conn: sqlite3.Connection, month: str, workshop_id: int
) -> int:
    row = conn.execute(
        "SELECT distinct_switches FROM workshop_count "
        "WHERE month=? AND workshop_id=?",
        (month, workshop_id),
    ).fetchone()
    return int(row["distinct_switches"]) if row else 0


def _team_workshop(conn: sqlite3.Connection, team_id: int) -> int:
    row = conn.execute(
        "SELECT workshop_id FROM team WHERE id=?", (team_id,)
    ).fetchone()
    if row is None:
        raise ValueError("工班不存在")
    return int(row["workshop_id"])


# ------------------------------------------------- 合巡关系与工班分摊（派生数据）

def _hundredths(share: Fraction) -> int:
    """把“台”为单位的份额换算成百分之一台的整数部分（向下取整）。"""
    scaled = share * 100
    return scaled.numerator // scaled.denominator


def _fraction_parts(value: Fraction) -> tuple[int, int]:
    return value.numerator, value.denominator


def _switch_group(
    conn: sqlite3.Connection, month: str, workshop_id: int, switch_no: str
) -> set[int]:
    """某车间某道岔当前参与合巡的工班集合（同班多笔也只出现一次）。"""
    rows = conn.execute(
        "SELECT team_id FROM switch_team "
        "WHERE month=? AND workshop_id=? AND switch_no=? AND ref_count>0",
        (month, workshop_id, switch_no),
    ).fetchall()
    return {int(r["team_id"]) for r in rows}


def _get_team_share(
    conn: sqlite3.Connection, month: str, workshop_id: int, team_id: int
) -> Fraction:
    row = conn.execute(
        "SELECT share_num, share_den FROM team_allocation "
        "WHERE month=? AND workshop_id=? AND team_id=?",
        (month, workshop_id, team_id),
    ).fetchone()
    if row is None:
        return Fraction(0)
    return Fraction(int(row["share_num"]), int(row["share_den"]) or 1)


def _set_team_share(
    conn: sqlite3.Connection,
    month: str,
    workshop_id: int,
    team_id: int,
    share: Fraction,
) -> None:
    num, den = _fraction_parts(share)
    conn.execute(
        """
        INSERT INTO team_allocation(
            month, workshop_id, team_id, share_num, share_den)
        VALUES (?,?,?,?,?)
        ON CONFLICT(month, workshop_id, team_id) DO UPDATE SET
            share_num=excluded.share_num, share_den=excluded.share_den
        """,
        (month, workshop_id, team_id, num, den),
    )


def _ensure_allocation_rows(
    conn: sqlite3.Connection, month: str, workshop_id: int
) -> None:
    """为车间现行每个工班补齐分摊行（缺省份额 0），不重算已有份额。"""
    conn.execute(
        """
        INSERT OR IGNORE INTO team_allocation(month, workshop_id, team_id)
        SELECT ?, ?, id FROM team WHERE workshop_id=?
        """,
        (month, workshop_id, workshop_id),
    )


def _recompute_workshop_distribution(
    conn: sqlite3.Connection, month: str, workshop_id: int
) -> None:
    """按已存份额重排本车间百分位余量，逐班得到最终分摊。

    - 每班先向下截到百分之一台；
    - 余下的百分之一台按小数余量从大到小逐班补 1，余量相同按工班编号升序；
    - 只处理这一个车间、只读 team_allocation / switch_team，不读 inspection。
    """
    _ensure_allocation_rows(conn, month, workshop_id)
    # 已划走或已不存在的工班不再占本车间分摊行
    conn.execute(
        """
        DELETE FROM team_allocation
        WHERE month=? AND workshop_id=?
          AND team_id NOT IN (SELECT id FROM team WHERE workshop_id=?)
        """,
        (month, workshop_id, workshop_id),
    )

    total_switches = int(
        conn.execute(
            "SELECT distinct_switches FROM workshop_count "
            "WHERE month=? AND workshop_id=?",
            (month, workshop_id),
        ).fetchone()["distinct_switches"]
    )

    rows = conn.execute(
        "SELECT team_id, share_num, share_den FROM team_allocation "
        "WHERE month=? AND workshop_id=? ORDER BY team_id",
        (month, workshop_id),
    ).fetchall()

    items = []
    for r in rows:
        share = Fraction(int(r["share_num"]), int(r["share_den"]) or 1)
        scaled = share * 100
        floor = scaled.numerator // scaled.denominator
        remainder = scaled - floor
        items.append(
            {
                "team_id": int(r["team_id"]),
                "share": share,
                "floor": floor,
                "remainder": remainder,
                "allocated": floor,
            }
        )

    leftover = total_switches * 100 - sum(it["floor"] for it in items)
    if leftover < 0 or leftover > len(items):
        # 合巡关系与份额失配：整笔事务回滚，保留上一次已入账的分摊
        raise RuntimeError(
            f"分摊份额与去重台数不一致（车间 {workshop_id}，"
            f"带分配余量 {leftover}）"
        )

    # 余量从大到小；相同余量按工班编号升序
    order = sorted(items, key=lambda it: (-it["remainder"], it["team_id"]))
    for it in order[:leftover]:
        it["allocated"] += 1

    for it in items:
        rem_num, rem_den = _fraction_parts(it["remainder"])
        conn.execute(
            """
            UPDATE team_allocation SET
                floor_hundredths=?, allocated_hundredths=?,
                remainder_num=?, remainder_den=?
            WHERE month=? AND workshop_id=? AND team_id=?
            """,
            (
                it["floor"],
                it["allocated"],
                rem_num,
                rem_den,
                month,
                workshop_id,
                it["team_id"],
            ),
        )


def _apply_switch_team_delta(
    conn: sqlite3.Connection,
    month: str,
    workshop_id: int,
    switch_no: str,
    team_id: int,
    delta: int,
) -> bool:
    """增量维护某道岔的合巡班次，并按新旧合巡关系调整各班精确份额。

    返回合巡班次集合是否变化（同班多笔只改引用数，不改变分摊）。
    """
    if delta == 0:
        return False
    before = _switch_group(conn, month, workshop_id, switch_no)
    if delta > 0:
        conn.execute(
            """
            INSERT INTO switch_team(
                month, workshop_id, switch_no, team_id, ref_count)
            VALUES (?,?,?,?,?)
            ON CONFLICT(month, workshop_id, switch_no, team_id) DO UPDATE SET
                ref_count=ref_count+excluded.ref_count
            """,
            (month, workshop_id, switch_no, team_id, delta),
        )
    else:
        conn.execute(
            "UPDATE switch_team SET ref_count=ref_count+? "
            "WHERE month=? AND workshop_id=? AND switch_no=? AND team_id=?",
            (delta, month, workshop_id, switch_no, team_id),
        )
        conn.execute(
            "DELETE FROM switch_team WHERE month=? AND workshop_id=? "
            "AND switch_no=? AND team_id=? AND ref_count<=0",
            (month, workshop_id, switch_no, team_id),
        )
    after = _switch_group(conn, month, workshop_id, switch_no)
    if before == after:
        return False

    k_before, k_after = len(before), len(after)
    for tid in before | after:
        old_part = Fraction(1, k_before) if tid in before else Fraction(0)
        new_part = Fraction(1, k_after) if tid in after else Fraction(0)
        diff = new_part - old_part
        if diff:
            _set_team_share(
                conn,
                month,
                workshop_id,
                tid,
                _get_team_share(conn, month, workshop_id, tid) + diff,
            )
    return True


def _rebuild_workshop_shares(
    conn: sqlite3.Connection, month: str, workshop_id: int
) -> None:
    """一次性从 switch_team 重算某车间各班的精确份额（仅升级回填用）。"""
    _ensure_allocation_rows(conn, month, workshop_id)
    conn.execute(
        "UPDATE team_allocation SET share_num=0, share_den=1 "
        "WHERE month=? AND workshop_id=?",
        (month, workshop_id),
    )
    rows = conn.execute(
        "SELECT switch_no, team_id FROM switch_team "
        "WHERE month=? AND workshop_id=? AND ref_count>0 "
        "ORDER BY switch_no, team_id",
        (month, workshop_id),
    ).fetchall()
    groups: dict[str, list[int]] = {}
    for r in rows:
        groups.setdefault(r["switch_no"], []).append(int(r["team_id"]))
    for team_ids in groups.values():
        k = len(team_ids)
        for tid in team_ids:
            _set_team_share(
                conn,
                month,
                workshop_id,
                tid,
                _get_team_share(conn, month, workshop_id, tid)
                + Fraction(1, k),
            )
    _recompute_workshop_distribution(conn, month, workshop_id)


def _pending_transfer_id(
    conn: sqlite3.Connection, month: str, team_id: int
) -> int | None:
    row = conn.execute(
        "SELECT id FROM transfer WHERE month=? AND team_id=? AND status=? "
        "ORDER BY id DESC LIMIT 1",
        (month, team_id, PENDING),
    ).fetchone()
    return int(row["id"]) if row else None


def _append_ledger(
    conn: sqlite3.Connection,
    event_type: str,
    record_no: str,
    month: str,
    team_id: int,
    workshop_id: int,
    switch_no: str | None,
    result: str,
    detail: dict | None = None,
) -> int:
    count_after = _workshop_count(conn, month, workshop_id)
    seq = _seq(conn) + 1
    conn.execute(
        """
        INSERT INTO inspection_ledger(
            seq, event_type, record_no, month, team_id, workshop_id,
            switch_no, result, workshop_count_after, detail,
            pending_transfer_id, event_time)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            seq,
            event_type,
            record_no,
            month,
            team_id,
            workshop_id,
            switch_no,
            result,
            count_after,
            json.dumps(detail or {}, ensure_ascii=False),
            _pending_transfer_id(conn, month, team_id),
            _now(),
        ),
    )
    conn.execute(
        "UPDATE meta SET value=? WHERE key='ledger_seq'", (str(seq),)
    )
    return seq


# ---------------------------------------------------------------- 补录 / 撤回

def add_inspection(
    conn: sqlite3.Connection,
    month: str,
    record_no: str,
    team_id: int,
    switch_no: str,
) -> dict:
    record_no = (record_no or "").strip()
    switch_no = (switch_no or "").strip()
    if not record_no:
        raise ValueError("记录号不能为空")
    if not switch_no:
        raise ValueError("道岔号不能为空")
    _team_workshop(conn, team_id)  # 校验工班

    _begin(conn)
    try:
        db.ensure_month_rows(conn, month)
        existing = conn.execute(
            "SELECT * FROM inspection WHERE record_no=?", (record_no,)
        ).fetchone()

        if existing is not None and existing["status"] == ACTIVE:
            # 同一笔重送：不重复入账，只留一条 DUPLICATE 流水
            ws_id = _team_workshop(conn, existing["team_id"])
            seq = _append_ledger(
                conn, "ADD", record_no, existing["month"],
                existing["team_id"], ws_id, existing["switch_no"],
                "DUPLICATE",
                {
                    "submitted": {"team_id": team_id, "switch_no": switch_no},
                    "stored": {
                        "team_id": existing["team_id"],
                        "switch_no": existing["switch_no"],
                        "month": existing["month"],
                    },
                },
            )
            conn.commit()
            return {
                "result": "DUPLICATE",
                "record_no": record_no,
                "seq": seq,
                "workshop_count": _workshop_count(
                    conn, existing["month"], ws_id
                ),
            }

        if existing is not None:  # 撤回后重送：原地恢复，仍不新增一笔
            eff_month = existing["month"]
            eff_team = existing["team_id"]
            eff_switch = existing["switch_no"]
            reactivated = True
        else:
            eff_month = month
            eff_team = team_id
            eff_switch = switch_no
            reactivated = False

        ws_id = _team_workshop(conn, eff_team)
        ref = conn.execute(
            "SELECT ref_count FROM switch_ref "
            "WHERE month=? AND workshop_id=? AND switch_no=?",
            (eff_month, ws_id, eff_switch),
        ).fetchone()
        is_new_switch = ref is None
        if is_new_switch:
            conn.execute(
                "INSERT INTO switch_ref(month, workshop_id, switch_no, ref_count) "
                "VALUES (?,?,?,1)",
                (eff_month, ws_id, eff_switch),
            )
            conn.execute(
                "UPDATE workshop_count SET distinct_switches = distinct_switches + 1 "
                "WHERE month=? AND workshop_id=?",
                (eff_month, ws_id),
            )
        else:
            conn.execute(
                "UPDATE switch_ref SET ref_count = ref_count + 1 "
                "WHERE month=? AND workshop_id=? AND switch_no=?",
                (eff_month, ws_id, eff_switch),
            )

        if reactivated:
            conn.execute(
                "UPDATE inspection SET status=?, team_id=?, switch_no=?, "
                "month=?, updated_at=? WHERE record_no=?",
                (ACTIVE, eff_team, eff_switch, eff_month, _now(), record_no),
            )
        else:
            conn.execute(
                "INSERT INTO inspection(record_no, month, team_id, switch_no, "
                "status, created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
                (record_no, eff_month, eff_team, eff_switch,
                 ACTIVE, _now(), _now()),
            )

        # 合巡关系 +1；仅当该道岔的合巡班次变化时才重排本车间百分位余量
        group_changed = _apply_switch_team_delta(
            conn, eff_month, ws_id, eff_switch, eff_team, 1
        )
        if group_changed:
            _recompute_workshop_distribution(conn, eff_month, ws_id)

        seq = _append_ledger(
            conn, "ADD", record_no, eff_month, eff_team, ws_id,
            eff_switch, "BOOKED",
            {"reactivated": reactivated, "new_switch_for_workshop": is_new_switch},
        )
        conn.commit()
        return {
            "result": "BOOKED",
            "record_no": record_no,
            "month": eff_month,
            "switch_no": eff_switch,
            "seq": seq,
            "new_switch": is_new_switch,
            "workshop_count": _workshop_count(conn, eff_month, ws_id),
        }
    except Exception:
        conn.rollback()
        raise


def withdraw_inspection(
    conn: sqlite3.Connection, month: str, record_no: str
) -> dict:
    record_no = (record_no or "").strip()
    if not record_no:
        raise ValueError("记录号不能为空")

    row = conn.execute(
        "SELECT * FROM inspection WHERE record_no=?", (record_no,)
    ).fetchone()
    if row is None:
        return {"result": "NOT_FOUND", "record_no": record_no}

    _begin(conn)
    try:
        ws_id = _team_workshop(conn, row["team_id"])
        if row["status"] == WITHDRAWN:
            seq = _append_ledger(
                conn, "WITHDRAW", record_no, row["month"],
                row["team_id"], ws_id, row["switch_no"],
                "ALREADY_WITHDRAWN", None,
            )
            conn.commit()
            return {
                "result": "ALREADY_WITHDRAWN",
                "record_no": record_no,
                "seq": seq,
                "workshop_count": _workshop_count(conn, row["month"], ws_id),
            }

        conn.execute(
            "UPDATE switch_ref SET ref_count = ref_count - 1 "
            "WHERE month=? AND workshop_id=? AND switch_no=?",
            (row["month"], ws_id, row["switch_no"]),
        )
        ref = conn.execute(
            "SELECT ref_count FROM switch_ref "
            "WHERE month=? AND workshop_id=? AND switch_no=?",
            (row["month"], ws_id, row["switch_no"]),
        ).fetchone()
        if ref is None or int(ref["ref_count"]) <= 0:
            # 该道岔在本车间已无任何巡检引用：去重台数 -1
            conn.execute(
                "DELETE FROM switch_ref WHERE month=? AND workshop_id=? "
                "AND switch_no=?",
                (row["month"], ws_id, row["switch_no"]),
            )
            conn.execute(
                "UPDATE workshop_count SET distinct_switches = "
                "distinct_switches - 1 WHERE month=? AND workshop_id=?",
                (row["month"], ws_id),
            )

        conn.execute(
            "UPDATE inspection SET status=?, updated_at=? WHERE record_no=?",
            (WITHDRAWN, _now(), record_no),
        )
        # 合巡关系 -1；同班还有别的笔数时合巡班次不变，分摊原样保留
        group_changed = _apply_switch_team_delta(
            conn, row["month"], ws_id, row["switch_no"], row["team_id"], -1
        )
        if group_changed:
            _recompute_workshop_distribution(conn, row["month"], ws_id)
        seq = _append_ledger(
            conn, "WITHDRAW", record_no, row["month"], row["team_id"],
            ws_id, row["switch_no"], "BOOKED", None,
        )
        conn.commit()
        return {
            "result": "BOOKED",
            "record_no": record_no,
            "month": row["month"],
            "switch_no": row["switch_no"],
            "seq": seq,
            "workshop_count": _workshop_count(conn, row["month"], ws_id),
        }
    except Exception:
        conn.rollback()
        raise


# ---------------------------------------------------------------- 工班划转

def prepare_transfer(
    conn: sqlite3.Connection,
    month: str,
    team_id: int,
    to_workshop_id: int,
) -> dict:
    """读阶段：校验 + 预计算划转方案（此时可以读 inspection 明细）。"""
    team = conn.execute(
        "SELECT * FROM team WHERE id=?", (team_id,)
    ).fetchone()
    if team is None:
        raise ValueError("工班不存在")
    target = conn.execute(
        "SELECT id, name FROM workshop WHERE id=?", (to_workshop_id,)
    ).fetchone()
    if target is None:
        raise ValueError("目标车间不存在")
    from_ws = int(team["workshop_id"])
    if from_ws == to_workshop_id:
        raise ValueError("目标车间与现行归属相同，无需划转")

    _begin(conn)
    try:
        db.ensure_month_rows(conn, month)
        # 同一工班旧的 PENDING 单自动作废，只保留最新一份准备
        conn.execute(
            "UPDATE transfer SET status=?, detail=?, applied_at=? "
            "WHERE team_id=? AND month=? AND status=?",
            (
                FAILED,
                json.dumps({"reason": "被新的划转准备取代"}, ensure_ascii=False),
                _now(), team_id, month, PENDING,
            ),
        )

        # —— 只读预计算：本工班当月每台道岔的巡检引用数 ——
        team_switches = conn.execute(
            "SELECT switch_no, COUNT(*) AS c FROM inspection "
            "WHERE month=? AND team_id=? AND status=? GROUP BY switch_no",
            (month, team_id, ACTIVE),
        ).fetchall()

        plan = []
        for r in team_switches:
            switch_no = r["switch_no"]
            team_refs = int(r["c"])
            src_ref = conn.execute(
                "SELECT ref_count FROM switch_ref "
                "WHERE month=? AND workshop_id=? AND switch_no=?",
                (month, from_ws, switch_no),
            ).fetchone()
            source_refs_before = int(src_ref["ref_count"]) if src_ref else 0
            tgt_ref = conn.execute(
                "SELECT ref_count FROM switch_ref "
                "WHERE month=? AND workshop_id=? AND switch_no=?",
                (month, to_workshop_id, switch_no),
            ).fetchone()
            target_had = tgt_ref is not None and int(tgt_ref["ref_count"]) > 0
            source_loses = source_refs_before > 0 and team_refs >= source_refs_before
            plan.append({
                "switch_no": switch_no,
                "team_refs": team_refs,
                "source_refs_before": source_refs_before,
                "source_loses": source_loses,
                "target_had": target_had,
            })

        source_delta = -sum(1 for p in plan if p["source_loses"])
        target_delta = sum(1 for p in plan if not p["target_had"])
        prepare_seq = _seq(conn)
        cur = conn.execute(
            """
            INSERT INTO transfer(month, team_id, from_workshop_id,
                to_workshop_id, status, prepare_seq, detail, created_at)
            VALUES (?,?,?,?,?,?,?,?)
            """,
            (
                month, team_id, from_ws, to_workshop_id, PENDING, prepare_seq,
                json.dumps(
                    {
                        "plan": plan,
                        "source_delta": source_delta,
                        "target_delta": target_delta,
                    },
                    ensure_ascii=False,
                ),
                _now(),
            ),
        )
        transfer_id = int(cur.lastrowid)
        conn.commit()
        return {
            "transfer_id": transfer_id,
            "team_id": team_id,
            "from_workshop_id": from_ws,
            "to_workshop_id": to_workshop_id,
            "prepare_seq": prepare_seq,
            "plan": plan,
            "source_delta": source_delta,
            "target_delta": target_delta,
        }
    except Exception:
        conn.rollback()
        raise


def _fail_transfer(
    conn: sqlite3.Connection, transfer_id: int, reason: str
) -> dict:
    _begin(conn)
    try:
        conn.execute(
            "UPDATE transfer SET status=?, detail=?, applied_at=? WHERE id=?",
            (
                FAILED,
                json.dumps({"reason": reason}, ensure_ascii=False),
                _now(), transfer_id,
            ),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return {
        "result": FAILED,
        "transfer_id": transfer_id,
        "reason": reason,
    }


def apply_transfer(
    conn: sqlite3.Connection, transfer_id: int, force_fail: bool = False
) -> dict:
    """写阶段：单事务按预计算方案做增量更新，不重扫 inspection 明细。"""
    tr = conn.execute(
        "SELECT * FROM transfer WHERE id=?", (transfer_id,)
    ).fetchone()
    if tr is None:
        raise ValueError("划转单不存在")
    if tr["status"] != PENDING:
        return {
            "result": tr["status"],
            "transfer_id": transfer_id,
            "reason": f"划转单已闭环（{tr['status']}），不能重复生效",
            "noop": True,
        }

    if force_fail:
        out = _fail_transfer(conn, transfer_id, "模拟划转失败（演示用）")
        out["workshop_unchanged"] = True
        return out

    detail = json.loads(tr["detail"])
    plan = detail["plan"]
    month = tr["month"]
    team_id = int(tr["team_id"])
    from_ws = int(tr["from_workshop_id"])
    to_ws = int(tr["to_workshop_id"])

    _begin(conn)
    try:
        # 1) 水位校验：准备之后若有任何巡检改动入账，本单作废，需重新准备
        seq_now = _seq(conn)
        if seq_now != int(tr["prepare_seq"]):
            conn.rollback()
            return _fail_transfer(
                conn, transfer_id,
                f"准备后已有 {seq_now - int(tr['prepare_seq'])} 笔改动入账，"
                "请重新准备划转",
            )

        # 2) 归属校验：工班仍在原车间
        team = conn.execute(
            "SELECT workshop_id FROM team WHERE id=?", (team_id,)
        ).fetchone()
        if team is None or int(team["workshop_id"]) != from_ws:
            conn.rollback()
            return _fail_transfer(
                conn, transfer_id, "工班归属已变化，划转单作废"
            )

        # 3) 按预计算方案增量维护 switch_ref / workshop_count（不查明细表）
        for p in plan:
            sw = p["switch_no"]
            n = int(p["team_refs"])

            if p["source_loses"]:
                src = conn.execute(
                    "SELECT ref_count FROM switch_ref "
                    "WHERE month=? AND workshop_id=? AND switch_no=?",
                    (month, from_ws, sw),
                ).fetchone()
                if src is None or int(src["ref_count"]) != p["source_refs_before"]:
                    raise RuntimeError(f"源车间道岔 {sw} 引用数与预计算不一致")
                conn.execute(
                    "DELETE FROM switch_ref "
                    "WHERE month=? AND workshop_id=? AND switch_no=?",
                    (month, from_ws, sw),
                )
                conn.execute(
                    "UPDATE workshop_count SET distinct_switches = "
                    "distinct_switches - 1 WHERE month=? AND workshop_id=?",
                    (month, from_ws),
                )
            else:
                conn.execute(
                    "UPDATE switch_ref SET ref_count = ref_count - ? "
                    "WHERE month=? AND workshop_id=? AND switch_no=?",
                    (n, month, from_ws, sw),
                )

            if p["target_had"]:
                conn.execute(
                    "UPDATE switch_ref SET ref_count = ref_count + ? "
                    "WHERE month=? AND workshop_id=? AND switch_no=?",
                    (n, month, to_ws, sw),
                )
            else:
                conn.execute(
                    "INSERT INTO switch_ref(month, workshop_id, switch_no, ref_count) "
                    "VALUES (?,?,?,?)",
                    (month, to_ws, sw, n),
                )
                conn.execute(
                    "UPDATE workshop_count SET distinct_switches = "
                    "distinct_switches + 1 WHERE month=? AND workshop_id=?",
                    (month, to_ws),
                )

            # 合巡关系随班划转：源车间移出本班，目标车间并入本班。
            # 即使去重台数没变（源车间还有人巡、目标车间已有该道岔），
            # 两边参与均分的工班集合都变了，份额必须按新关系重算。
            _apply_switch_team_delta(conn, month, from_ws, sw, team_id, -n)
            _apply_switch_team_delta(conn, month, to_ws, sw, team_id, n)

        # 4) 归属与划转单同时更新
        conn.execute(
            "UPDATE team SET workshop_id=? WHERE id=?", (to_ws, team_id)
        )
        # 归属变了：源车间去掉该班长，目标车间补上该班长，重排两边百分位余量。
        # 只动这两个车间的分摊派生数据，不重算整月、不读巡检明细。
        _recompute_workshop_distribution(conn, month, from_ws)
        _recompute_workshop_distribution(conn, month, to_ws)
        conn.execute(
            "UPDATE transfer SET status=?, apply_seq=?, applied_at=? WHERE id=?",
            (EFFECTIVE, _seq(conn), _now(), transfer_id),
        )
        conn.commit()
        return {
            "result": EFFECTIVE,
            "transfer_id": transfer_id,
            "team_id": team_id,
            "from_workshop_id": from_ws,
            "to_workshop_id": to_ws,
            "moved_switches": sum(1 for p in plan if p["source_loses"]),
            "gained_switches": sum(1 for p in plan if not p["target_had"]),
            "from_count": _workshop_count(conn, month, from_ws),
            "to_count": _workshop_count(conn, month, to_ws),
        }
    except Exception:
        conn.rollback()
        raise


def cancel_transfer(conn: sqlite3.Connection, transfer_id: int) -> dict:
    tr = conn.execute(
        "SELECT id, status FROM transfer WHERE id=?", (transfer_id,)
    ).fetchone()
    if tr is None:
        raise ValueError("划转单不存在")
    if tr["status"] != PENDING:
        raise ValueError(f"划转单状态为 {tr['status']}，不能取消")
    return _fail_transfer(conn, transfer_id, "人工取消划转准备")


# ------------------------------------------------- 老数据卷一次性回填（启动时）

def ensure_derived_data(conn: sqlite3.Connection, month: str) -> bool:
    """为已存在的 SQLite 数据卷补齐合巡关系与分摊。

    只在版本号落后时执行一次：读一次 inspection 明细重建 switch_team，
    再按 switch_ref 重算份额与分摊。返回是否做了回填。
    日常补录/撤回/划转不会走这里，查询分摊也不会读明细。
    """
    row = conn.execute(
        "SELECT value FROM meta WHERE key='derived_version'"
    ).fetchone()
    if row is not None and int(row["value"]) >= DERIVED_VERSION:
        return False

    _begin(conn)
    try:
        db.ensure_month_rows(conn, month)
        conn.execute("DELETE FROM switch_team WHERE month=?", (month,))
        conn.execute(
            """
            INSERT INTO switch_team(
                month, workshop_id, switch_no, team_id, ref_count)
            SELECT i.month, t.workshop_id, i.switch_no, i.team_id, COUNT(*)
            FROM inspection i JOIN team t ON t.id=i.team_id
            WHERE i.month=? AND i.status=?
            GROUP BY i.month, t.workshop_id, i.switch_no, i.team_id
            """,
            (month, ACTIVE),
        )
        for w in conn.execute("SELECT id FROM workshop").fetchall():
            _rebuild_workshop_shares(conn, month, int(w["id"]))
        conn.execute(
            "INSERT INTO meta(key, value) VALUES ('derived_version', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (str(DERIVED_VERSION),),
        )
        conn.commit()
        return True
    except Exception:
        conn.rollback()
        raise


def reconcile_allocation(conn: sqlite3.Connection, month: str) -> dict:
    """校验并只读重报某月各车间：份额合计 = 去重台数，分摊合计 = 去重台数。

    仅用于自测/排障；不会写库。返回各车间校验结果。
    """
    out = []
    for w in conn.execute("SELECT id, name FROM workshop ORDER BY id").fetchall():
        wid = int(w["id"])
        total = _workshop_count(conn, month, wid)
        share_sum = Fraction(0)
        allocated = 0
        for r in conn.execute(
            "SELECT share_num, share_den, allocated_hundredths "
            "FROM team_allocation WHERE month=? AND workshop_id=?",
            (month, wid),
        ).fetchall():
            share_sum += Fraction(int(r["share_num"]), int(r["share_den"]) or 1)
            allocated += int(r["allocated_hundredths"])
        out.append(
            {
                "workshop_id": wid,
                "workshop_name": w["name"],
                "distinct_switches": total,
                "share_sum": share_sum,
                "allocated_hundredths": allocated,
                "share_ok": share_sum == total,
                "allocated_ok": allocated == total * 100,
            }
        )
    return {"month": month, "workshops": out,
            "ok": all(r["share_ok"] and r["allocated_ok"] for r in out)}


# ---------------------------------------------------------------- 查询（供网页）

def allocation_view(conn: sqlite3.Connection, month: str, workshop_id: int) -> dict:
    """某车间各班本月折算台数。

    只读 team_allocation / switch_team / workshop_count / team，
    不读 inspection 明细，也不重算整月分摊。
    所有 SELECT 放在同一个只读事务里，保证工班归属、去重台数与分摊
    取自同一已入账状态（不会被并发写入撕成两半）。
    """
    if not conn.in_transaction:
        conn.execute("BEGIN")
        started = True
    else:
        started = False
    try:
        workshop = conn.execute(
            "SELECT id, name FROM workshop WHERE id=?", (workshop_id,)
        ).fetchone()
        if workshop is None:
            raise ValueError("车间不存在")

        total = _workshop_count(conn, month, workshop_id)
        rows = conn.execute(
            """
            SELECT t.id, t.name,
                   COALESCE(a.share_num, 0)            AS share_num,
                   COALESCE(a.share_den, 1)            AS share_den,
                   COALESCE(a.floor_hundredths, 0)     AS floor_hundredths,
                   COALESCE(a.allocated_hundredths, 0) AS allocated_hundredths,
                   COALESCE(a.remainder_num, 0)        AS remainder_num,
                   COALESCE(a.remainder_den, 1)        AS remainder_den,
                   (SELECT COUNT(*) FROM switch_team st
                     WHERE st.month=? AND st.workshop_id=?
                       AND st.team_id=t.id AND st.ref_count>0) AS switches
            FROM team t
            LEFT JOIN team_allocation a
              ON a.month=? AND a.workshop_id=? AND a.team_id=t.id
            WHERE t.workshop_id=?
            ORDER BY t.id
            """,
            (month, workshop_id, month, workshop_id, workshop_id),
        ).fetchall()
    finally:
        # 只读事务用回滚结束，释放快照；不写库
        if started:
            conn.rollback()

    teams = []
    allocated_sum = 0
    for r in rows:
        share = Fraction(int(r["share_num"]), int(r["share_den"]) or 1)
        remainder = Fraction(
            int(r["remainder_num"]), int(r["remainder_den"]) or 1
        )
        allocated_sum += int(r["allocated_hundredths"])
        teams.append(
            {
                "team_id": int(r["id"]),
                "team_name": r["name"],
                "switches": int(r["switches"]),
                "share": share,
                "share_display": f"{float(share):.4f}",
                "floor_display": f"{int(r['floor_hundredths']) / 100:.2f}",
                "allocated_hundredths": int(r["allocated_hundredths"]),
                "allocated_display": f"{int(r['allocated_hundredths']) / 100:.2f}",
                "remainder_display": f"{float(remainder):.4f}",
            }
        )

    return {
        "month": month,
        "workshop_id": int(workshop["id"]),
        "workshop_name": workshop["name"],
        "distinct_switches": total,
        "teams": teams,
        "allocated_sum_hundredths": allocated_sum,
        "allocated_sum_display": f"{allocated_sum / 100:.2f}",
    }


def dashboard(conn: sqlite3.Connection, month: str) -> dict:
    db.ensure_month_rows(conn, month)
    workshops = conn.execute(
        """
        SELECT w.id, w.name,
               COALESCE(wc.distinct_switches, 0) AS distinct_switches
        FROM workshop w
        LEFT JOIN workshop_count wc
          ON wc.workshop_id = w.id AND wc.month = ?
        ORDER BY w.id
        """,
        (month,),
    ).fetchall()

    teams = conn.execute(
        """
        SELECT t.id, t.name, t.workshop_id, w.name AS workshop_name,
               (SELECT COUNT(*) FROM inspection i
                 WHERE i.team_id=t.id AND i.month=? AND i.status=?) AS active_records,
               (SELECT COUNT(DISTINCT i.switch_no) FROM inspection i
                 WHERE i.team_id=t.id AND i.month=? AND i.status=?) AS active_switches
        FROM team t JOIN workshop w ON w.id = t.workshop_id
        ORDER BY t.id
        """,
        (month, ACTIVE, month, ACTIVE),
    ).fetchall()

    switches_per_workshop = {}
    for r in conn.execute(
        "SELECT workshop_id, switch_no, ref_count FROM switch_ref "
        "WHERE month=? ORDER BY workshop_id, switch_no",
        (month,),
    ).fetchall():
        switches_per_workshop.setdefault(r["workshop_id"], []).append(
            {"switch_no": r["switch_no"], "ref_count": r["ref_count"]}
        )

    transfers = conn.execute(
        """
        SELECT tr.*, t.name AS team_name,
               fw.name AS from_name, tw.name AS to_name
        FROM transfer tr
        JOIN team t ON t.id = tr.team_id
        JOIN workshop fw ON fw.id = tr.from_workshop_id
        JOIN workshop tw ON tw.id = tr.to_workshop_id
        WHERE tr.month=?
        ORDER BY tr.id DESC
        """,
        (month,),
    ).fetchall()
    transfer_dicts = []
    for tr in transfers:
        d = dict(tr)
        try:
            d["detail_obj"] = json.loads(tr["detail"])
        except (TypeError, json.JSONDecodeError):
            d["detail_obj"] = {}
        transfer_dicts.append(d)

    ledger = conn.execute(
        """
        SELECT l.*, t.name AS team_name, w.name AS workshop_name
        FROM inspection_ledger l
        LEFT JOIN team t ON t.id = l.team_id
        LEFT JOIN workshop w ON w.id = l.workshop_id
        WHERE l.month=?
        ORDER BY l.seq DESC LIMIT 15
        """,
        (month,),
    ).fetchall()

    return {
        "month": month,
        "workshops": [dict(r) for r in workshops],
        "teams": [dict(r) for r in teams],
        "switches_per_workshop": switches_per_workshop,
        "transfers": transfer_dicts,
        "ledger": [dict(r) for r in ledger],
        "seq": _seq(conn),
    }
