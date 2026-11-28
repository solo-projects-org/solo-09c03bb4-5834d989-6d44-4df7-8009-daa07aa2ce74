"""合巡分摊自测：python -m unittest -v

覆盖：
11. 每台由有有效巡检的工班均分，同班多笔只占一份
12. 向下截到百分之一台后，按小数余量从大到小补齐，余量相同按工班编号升序
13. 补录、撤回成功后按新的合巡关系重算（即使去重台数没变）
14. 划转成功后按新合巡关系分摊（即使两边去重台数都没变）
15. 划转失败/写事务出错时沿用已入账的分摊
16. 查询分摊不读巡检明细，日常入账不重算整月
17. 老数据卷启动时一次性回填，且回填幂等
"""
from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from fractions import Fraction


class AllocationTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        os.environ["INSPECTION_DB"] = os.path.join(self._tmp.name, "test.db")
        os.environ["INSPECTION_MONTH"] = "2026-11"
        from app import db as dbmod
        from app import services

        self.dbmod = dbmod
        self.services = services
        self.conn = dbmod.connect()
        dbmod.init_db(self.conn)
        self.month = "2026-11"
        self.team = {r["name"]: r["id"] for r in self.conn.execute(
            "SELECT id,name FROM team")}
        self.ws = {r["name"]: r["id"] for r in self.conn.execute(
            "SELECT id,name FROM workshop")}

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()
        os.environ.pop("INSPECTION_DB", None)
        os.environ.pop("INSPECTION_MONTH", None)

    # ------------------------------------------------------------ helpers
    def add(self, rec, team_name, switch):
        if self.conn.in_transaction:
            self.conn.commit()
        return self.services.add_inspection(
            self.conn, self.month, rec, self.team[team_name], switch
        )

    def withdraw(self, rec):
        if self.conn.in_transaction:
            self.conn.commit()
        return self.services.withdraw_inspection(self.conn, self.month, rec)

    def alloc(self, workshop_name, team_names=("一工班", "二工班")):
        view = self.services.allocation_view(
            self.conn, self.month, self.ws[workshop_name]
        )
        by_id = {t["team_id"]: t for t in view["teams"]}
        return view, [by_id[self.team[n]] for n in team_names]

    def assert_balanced(self, workshop_name):
        chk = self.services.reconcile_allocation(self.conn, self.month)
        row = next(w for w in chk["workshops"]
                   if w["workshop_id"] == self.ws[workshop_name])
        self.assertTrue(row["share_ok"], "份额合计 != 去重台数")
        self.assertTrue(row["allocated_ok"], "分摊合计 != 去重台数")

    # ------------------------------------------------------------ tests
    def test_11_split_evenly_and_same_team_multiple_records_counts_once(self):
        self.add("R1", "一工班", "101#")
        self.add("R2", "一工班", "101#")   # 同班第二笔，仍只占一份
        self.add("R3", "二工班", "101#")
        view, (t1, t2) = self.alloc("一车间")
        self.assertEqual(view["distinct_switches"], 1)
        self.assertEqual(t1["share"], Fraction(1, 2))
        self.assertEqual(t2["share"], Fraction(1, 2))
        self.assertEqual(t1["allocated_display"], "0.50")
        self.assertEqual(t2["allocated_display"], "0.50")
        self.assertEqual(view["allocated_sum_display"], "1.00")
        self.assert_balanced("一车间")

    def test_12_larger_remainder_wins_over_smaller_team_id(self):
        # 三车间凑够 4 个工班：五、六 + 划入的一、二工班
        for name in ("一工班", "二工班"):
            prep = self.services.prepare_transfer(
                self.conn, self.month, self.team[name], self.ws["三车间"]
            )
            self.assertEqual(
                self.services.apply_transfer(
                    self.conn, prep["transfer_id"])["result"],
                "EFFECTIVE",
            )
        # 301# 五/六/一 合巡、302# 五/一/二 合巡：
        #   五 = 1/3+1/3 = 2/3（余量 0.6667）
        #   一 = 1/3+1/3 = 2/3（余量 0.6667）
        #   六 = 1/3      （余量 0.3333）
        #   二 = 1/3      （余量 0.3333）
        self.add("R1", "五工班", "301#")
        self.add("R2", "六工班", "301#")
        self.add("R3", "一工班", "301#")
        self.add("R4", "五工班", "302#")
        self.add("R5", "一工班", "302#")
        self.add("R6", "二工班", "302#")
        view, teams = self.alloc(
            "三车间", ("五工班", "六工班", "一工班", "二工班")
        )
        self.assertEqual(view["distinct_switches"], 2)
        by_name = {t["team_name"]: t for t in teams}
        self.assertEqual(by_name["五工班"]["share"], Fraction(2, 3))
        self.assertEqual(by_name["一工班"]["share"], Fraction(2, 3))
        self.assertEqual(by_name["六工班"]["share"], Fraction(1, 3))
        self.assertEqual(by_name["二工班"]["share"], Fraction(1, 3))
        # 4 班合计 2 台：向下截断后 0.66+0.66+0.33+0.33=1.98，余 2 个百分位
        # 余量大的先补（五、一），而不是按编号给二/六
        self.assertEqual(by_name["一工班"]["floor_display"], "0.66")
        self.assertEqual(by_name["五工班"]["floor_display"], "0.66")
        self.assertEqual(by_name["六工班"]["floor_display"], "0.33")
        self.assertEqual(by_name["二工班"]["floor_display"], "0.33")
        self.assertEqual(by_name["一工班"]["allocated_display"], "0.67")
        self.assertEqual(by_name["五工班"]["allocated_display"], "0.67")
        self.assertEqual(by_name["六工班"]["allocated_display"], "0.33")
        self.assertEqual(by_name["二工班"]["allocated_display"], "0.33")
        self.assertEqual(view["allocated_sum_display"], "2.00")
        self.assert_balanced("三车间")

    def test_13_remainder_tiebreak_and_rounding(self):
        # 三车间：五、六工班，再加划入一工班 -> 3 班共 1 台，各 1/3
        self.add("R1", "五工班", "301#")
        self.add("R2", "六工班", "301#")
        self.add("R3", "一工班", "301#")
        # 直接把一工班放到三车间不现实，用 prepare/apply 划转实现
        prep = self.services.prepare_transfer(
            self.conn, self.month, self.team["一工班"], self.ws["三车间"]
        )
        self.services.apply_transfer(self.conn, prep["transfer_id"])
        view, (t5, t6, t1) = self.alloc(
            "三车间", ("五工班", "六工班", "一工班")
        )
        self.assertEqual(view["distinct_switches"], 1)
        for t in (t5, t6, t1):
            self.assertEqual(t["share"], Fraction(1, 3))
            self.assertEqual(t["floor_display"], "0.33")
            self.assertEqual(t["remainder_display"], "0.3333")
        # 余下 1 个百分位，三班余量相同 -> 按工班编号升序补 1
        by_id = sorted([t5, t6, t1], key=lambda t: t["team_id"])
        self.assertEqual(by_id[0]["allocated_display"], "0.34")
        self.assertEqual(by_id[1]["allocated_display"], "0.33")
        self.assertEqual(by_id[2]["allocated_display"], "0.33")
        self.assertEqual(view["allocated_sum_display"], "1.00")
        self.assert_balanced("三车间")

    def test_14_add_and_withdraw_recalculate_even_if_count_unchanged(self):
        self.add("R1", "一工班", "101#")
        self.add("R2", "二工班", "101#")   # 1 台，1/2 + 1/2
        self.assert_balanced("一车间")

        # 一工班再补一笔 101#：同班多笔只占一份，分摊不变
        self.add("R3", "一工班", "101#")
        _, (t1, t2) = self.alloc("一车间")
        self.assertEqual(t1["allocated_display"], "0.50")
        self.assertEqual(t2["allocated_display"], "0.50")

        # 二工班撤回唯一一笔：去重台数仍是 1，但合巡关系变了 -> 一工班独占 1 台
        self.withdraw("R2")
        view, (t1, t2) = self.alloc("一车间")
        self.assertEqual(view["distinct_switches"], 1)   # 台数没变
        self.assertEqual(t1["allocated_display"], "1.00")
        self.assertEqual(t2["allocated_display"], "0.00")
        self.assertEqual(t1["switches"], 1)
        self.assertEqual(t2["switches"], 0)
        self.assert_balanced("一车间")

    def test_15_transfer_recalculates_even_if_counts_unchanged(self):
        # 一车间：101# 一工班 + 二工班；二车间：101# 三工班
        self.add("R1", "一工班", "101#")
        self.add("R2", "二工班", "101#")
        self.add("R3", "三工班", "101#")
        # 一工班划到二车间：一车间还有二工班（台数不变），
        # 二车间本就有 101#（台数不变），但两边合巡关系都变了
        before_src, _ = self.alloc("一车间")
        before_dst, _ = self.alloc("二车间", ("三工班", "四工班"))
        self.assertEqual(before_src["distinct_switches"], 1)
        self.assertEqual(before_dst["distinct_switches"], 1)

        prep = self.services.prepare_transfer(
            self.conn, self.month, self.team["一工班"], self.ws["二车间"]
        )
        out = self.services.apply_transfer(self.conn, prep["transfer_id"])
        self.assertEqual(out["result"], "EFFECTIVE")
        self.assertEqual(out["from_count"], 1)
        self.assertEqual(out["to_count"], 1)

        # 源车间现在只剩二工班，独占 1 台
        src, (t2,) = self.alloc("一车间", ("二工班",))
        self.assertEqual(src["distinct_switches"], 1)
        self.assertEqual(t2["allocated_display"], "1.00")

        # 目标车间三工班 + 一工班均分 1 台
        dst, (t3, t1) = self.alloc("二车间", ("三工班", "一工班"))
        self.assertEqual(dst["distinct_switches"], 1)
        self.assertEqual(t3["allocated_display"], "0.50")
        self.assertEqual(t1["allocated_display"], "0.50")
        self.assert_balanced("一车间")
        self.assert_balanced("二车间")

    def test_16_failed_transfer_keeps_booked_allocation(self):
        self.add("R1", "一工班", "101#")
        self.add("R2", "二工班", "101#")
        _, before = self.alloc("一车间")
        prep = self.services.prepare_transfer(
            self.conn, self.month, self.team["一工班"], self.ws["二车间"]
        )
        out = self.services.apply_transfer(
            self.conn, prep["transfer_id"], force_fail=True
        )
        self.assertEqual(out["result"], "FAILED")
        _, after = self.alloc("一车间")
        self.assertEqual(
            [t["allocated_hundredths"] for t in before],
            [t["allocated_hundredths"] for t in after],
        )
        # 准备期有新改动导致生效作废：改动本身照常入账并进入分摊
        self.add("R3", "二工班", "102#")
        prep2 = self.services.prepare_transfer(
            self.conn, self.month, self.team["一工班"], self.ws["二车间"]
        )
        self.add("R4", "二工班", "103#")   # 水位变化
        self.assertEqual(
            self.services.apply_transfer(
                self.conn, prep2["transfer_id"])["result"], "FAILED"
        )
        self.assert_balanced("一车间")
        view, (t1, t2) = self.alloc("一车间")
        # 101# 1/2+1/2，102#、103# 均归二工班
        self.assertEqual(t1["share"], Fraction(1, 2))
        self.assertEqual(t2["share"], Fraction(5, 2))
        self.assert_balanced("一车间")

    def test_17_query_and_daily_books_do_not_read_inspection(self):
        self.add("R1", "一工班", "101#")
        self.add("R2", "二工班", "101#")
        self.add("R3", "一工班", "102#")
        self.assert_balanced("一车间")

        # 查询分摊：任何含 inspection 的 SQL 都视为违规
        seen = []

        def trace(sql):
            if sql and "inspection" in sql.lower():
                seen.append(sql)

        self.conn.set_trace_callback(trace)
        try:
            self.services.allocation_view(
                self.conn, self.month, self.ws["一车间"]
            )
        finally:
            self.conn.set_trace_callback(None)
        self.assertEqual(seen, [], f"分摊查询读了巡检明细：{seen}")

        # 日常补录/撤回：只重排受影响车间，不重扫 inspection 统计整月。
        # 允许按 record_no 读单笔状态，但不允许对 inspection 做 COUNT/GROUP BY。
        heavy = []

        def trace2(sql):
            low = (sql or "").lower()
            if "inspection" in low and ("count(" in low or "group by" in low):
                heavy.append(sql)

        self.conn.set_trace_callback(trace2)
        try:
            self.add("R4", "二工班", "104#")
            self.withdraw("R4")
        finally:
            self.conn.set_trace_callback(None)
        self.assertEqual(heavy, [], f"日常入账扫描了整月明细：{heavy}")
        self.assert_balanced("一车间")

    def test_18_backfill_existing_volume_is_idempotent(self):
        self.add("R1", "一工班", "101#")
        self.add("R2", "二工班", "101#")
        self.add("R3", "三工班", "201#")
        # 模拟“升级前的老数据卷”：删掉派生表与版本号
        self.conn.execute("DELETE FROM switch_team")
        self.conn.execute("DELETE FROM team_allocation")
        self.conn.execute("DELETE FROM meta WHERE key='derived_version'")
        self.conn.commit()
        self.assertTrue(self.services.ensure_derived_data(self.conn, self.month))
        view, (t1, t2) = self.alloc("一车间")
        self.assertEqual(t1["allocated_display"], "0.50")
        self.assertEqual(t2["allocated_display"], "0.50")
        self.assert_balanced("一车间")
        # 第二次启动不再回填
        self.assertFalse(self.services.ensure_derived_data(self.conn, self.month))
        # 只增量维护：回填后继续补录，分摊立刻反映新关系
        self.withdraw("R2")
        _, (t1, t2) = self.alloc("一车间")
        self.assertEqual(t1["allocated_display"], "1.00")
        self.assertEqual(t2["allocated_display"], "0.00")

    def test_19_write_failure_keeps_last_booked_allocation(self):
        self.add("R1", "一工班", "101#")
        self.add("R2", "二工班", "101#")
        _, before = self.alloc("一车间")
        # 让分摊写入失败：拆掉 team_allocation 表
        self.conn.execute("ALTER TABLE team_allocation RENAME TO team_allocation_bak")
        self.conn.commit()
        with self.assertRaises(sqlite3.OperationalError):
            self.add("R3", "二工班", "102#")
        # 补录事务整体回滚：巡检明细没有留下这一笔
        cnt = self.conn.execute(
            "SELECT COUNT(*) c FROM inspection WHERE record_no='R3'"
        ).fetchone()["c"]
        self.assertEqual(cnt, 0)
        self.conn.execute("ALTER TABLE team_allocation_bak RENAME TO team_allocation")
        self.conn.commit()
        _, after = self.alloc("一车间")
        self.assertEqual(
            [t["allocated_hundredths"] for t in before],
            [t["allocated_hundredths"] for t in after],
        )
        self.assert_balanced("一车间")


if __name__ == "__main__":
    unittest.main(verbosity=2)
