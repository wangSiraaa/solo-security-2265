"""维护席与“物理真相约束已占台位”的性质断言。

覆盖任务的关键不变式：
* 旧作业“以为清完”后被合法保留要求重新接上的块，不得并入可交容量；
* 重开只放出更晚的真腾空回条；
* 已装板以页表为准，撤回需命中、补换需先空；
* 隔离窗内只一次，且不能把被占台位隔离成空；
* 撤一项释放事实保批准；撤资质保来源；
* 正单仅对 fully_cleared 请求。
"""

import unittest

from plant import Plant, PlantError, swatch_bytes, sha_hex
from client import TenantClient
from maintenance import MaintenanceSeat, MaintenanceError


def make(capacity=1 << 20, grace=60, quota=100000):
    p = Plant(physical_capacity=capacity, grace_seconds=grace)
    for t in ("甲", "乙", "丙"):
        p.register_tenant(t, quota)
    return (p, TenantClient(p, "甲"), TenantClient(p, "乙"), TenantClient(p, "丙"))


class ReclaimTruthTest(unittest.TestCase):
    def test_reattached_block_not_counted_as_freed(self):
        p, a, b, c = make()
        ra = a.reserve("rack-A", [(1, "A1"), (2, "A2")])
        a.upload_all(ra, [(1, "A1"), (2, "A2")])
        a.delete_volume("rack-A")
        p.make_reclaim_job("job-A")
        step = p.reclaim_step("job-A", count=1)
        self.assertGreater(step["remaining"], 0)
        q1 = a.evacuated_view(ra["request_id"])
        self.assertEqual(q1["available_count"], 1)
        self.assertGreater(q1["not_yet_freed"], 0)

        # “以为清完”间隙：A1 被合法保留要求重新接上
        rc = c.reserve("holder", [(1, "A1")])
        c.upload_all(rc, [(1, "A1")])
        self.assertTrue(p._physical_truth(sha_hex(swatch_bytes("A1")))["present"])

        reo = p.reopen_reclaim("job-A")
        self.assertGreaterEqual(reo["blocked"], 1)
        self.assertEqual(p.reclaim_job_state("job-A")["state"], "open")

        q2 = a.evacuated_view(ra["request_id"])
        # 只有 A2 是真腾空；A1 仍被占
        self.assertEqual(q2["available_count"], 1)
        self.assertEqual(q2["held_count"], 1)
        self.assertEqual(q2["not_yet_freed"], 1)
        self.assertFalse(q2["fully_cleared"])
        held = q2["entries"][[e["status"] for e in q2["entries"]].index("held")]
        self.assertTrue(held["held_by_retention"])
        # 台外视图不外泄跨户占用身份
        self.assertNotIn("occupied_by", held)

    def test_trusted_manifest_exposes_occupant(self):
        p, a, b, c = make()
        ra = a.reserve("rack-A", [(1, "A1")])
        a.upload_all(ra, [(1, "A1")])
        a.delete_volume("rack-A")
        p.make_reclaim_job("job-A")
        p.reclaim_step("job-A", count=1)
        rc = c.reserve("holder", [(1, "A1")])
        c.upload_all(rc, [(1, "A1")])
        p.reopen_reclaim("job-A")
        man = p.evacuated_manifest(ra["request_id"])
        self.assertEqual(man["held_count"], 1)
        self.assertEqual(man["held_pages"][0]["occupied_by"], ["丙"])

    def test_blocked_then_released_becomes_available(self):
        p, a, b, c = make()
        ra = a.reserve("rack-A", [(1, "A1")])
        a.upload_all(ra, [(1, "A1")])
        a.delete_volume("rack-A")
        p.make_reclaim_job("job-A")
        # 先真正释放该块（块被删除 -> absent）
        p.reclaim_step("job-A", count=10 ** 9)
        self.assertFalse(p._physical_truth(sha_hex(swatch_bytes("A1")))["present"])
        # 释放后、重开前，占有方合法重新接上 -> 形成新的 live 块
        rc = c.reserve("holder", [(1, "A1")])
        r = c.upload(rc["request_id"], 1, "A1")
        self.assertEqual(r["state"], "received")
        self.assertTrue(p._physical_truth(sha_hex(swatch_bytes("A1")))["present"])
        # 重开：条目按真相校正为 blocked，不得算腾空
        reo = p.reopen_reclaim("job-A")
        self.assertEqual(reo["blocked"], 1)
        q = p.evacuated_manifest(ra["request_id"])
        self.assertEqual(q["available_count"], 0)
        self.assertEqual(q["held_count"], 1)
        # 占有方合法释放保留 -> 块转 pending_reclaim；再重开真正腾空
        c.release_retention("holder")
        p.tick(61)
        c.settle_release("holder")
        reo2 = p.reopen_reclaim("job-A")
        self.assertEqual(reo2["blocked"], 0)
        q2 = p.evacuated_manifest(ra["request_id"])
        self.assertEqual(q2["available_count"], 1)
        self.assertTrue(q2["fully_cleared"])

    def test_repeated_page_not_double_counted(self):
        p, a, b, c = make()
        ra = a.reserve("rack-A", [(1, "P"), (2, "P")])
        a.upload_all(ra, [(1, "P"), (2, "P")])
        a.delete_volume("rack-A")
        p.make_reclaim_job("job-A")
        p.reopen_reclaim("job-A")
        q = p.evacuated_manifest(ra["request_id"])
        # 两个页位共享同一 SHA，腾出容量只算一次
        self.assertEqual(q["available_count"], 1)
        self.assertEqual(q["available_physical_bytes"], 400)


class MaintenanceSeatTest(unittest.TestCase):
    def setUp(self):
        self.p, self.a, self.b, self.c = make()
        self.seat = MaintenanceSeat(self.p, shift_id="s1", operator="op")
        self.apA = self.seat.grant_approval("rack-A", max_boards=2)
        self.apB = self.seat.grant_approval("rack-B", max_boards=1)

    def test_full_rack_held_blocks_slot_but_installs_other(self):
        ra = self.a.reserve("rack-A", [(1, "A1"), (2, "A2")])
        self.a.upload_all(ra, [(1, "A1"), (2, "A2")])
        self.a.delete_volume("rack-A")
        self.p.make_reclaim_job("job-A"); self.p.reclaim_step("job-A", 1)
        rc = self.c.reserve("holder", [(1, "A1")]); self.c.upload_all(rc, [(1, "A1")])
        self.p.reopen_reclaim("job-A")
        ans = self.seat.requisition(
            "rack-A", ra["request_id"], self.apA["approval_id"],
            [(1, "N1", "type-II"), (2, "N2", "type-II")])
        self.assertEqual([x["slot"] for x in ans["installed"]], [2])
        self.assertEqual([(x["slot"], x["code"]) for x in ans["blocked"]],
                         [(1, "slot_held_by_retention")])
        self.assertFalse(ans["can_issue_formal_order"])
        # 已装如实反映，未被虚报为未装
        self.assertIn(2, self.seat.installed_slots("rack-A"))

    def test_single_board_swap_via_normal_entry(self):
        rb = self.b.reserve("rack-B", [(1, "B1")])
        self.b.upload_all(rb, [(1, "B1")])
        self.b.delete_volume("rack-B")
        self.p.make_reclaim_job("job-B"); self.p.reopen_reclaim("job-B")
        ans = self.seat.requisition(
            "rack-B", rb["request_id"], self.apB["approval_id"],
            [(1, "B2", "type-I")])
        self.assertEqual(ans["decision"], "installed_all")
        self.assertTrue(ans["can_issue_formal_order"])
        self.assertIn(1, self.seat.installed_slots("rack-B"))

    def test_withdraw_requires_installed_and_reinstall_requires_empty(self):
        rb = self.b.reserve("rack-B", [(1, "B1")]); self.b.upload_all(rb, [(1, "B1")])
        # 空槽（无已装板）即撤 -> 拒绝
        with self.assertRaises(MaintenanceError) as cm:
            self.seat.withdraw("rack-B", 2)
        self.assertEqual(cm.exception.code, "nothing_installed")
        # 装一块（先退旧 + 回收 + 换新）
        self.b.delete_volume("rack-B"); self.p.make_reclaim_job("job-B")
        self.p.reopen_reclaim("job-B")
        ans = self.seat.requisition("rack-B", rb["request_id"],
                                    self.apB["approval_id"], [(1, "B2", "type-I")])
        self.assertEqual(ans["decision"], "installed_all")
        # 已装时补换 -> 拒绝（不得覆盖未撤的板）
        with self.assertRaises(MaintenanceError) as cm:
            self.seat.reinstall("rack-B", 1, "B3", "type-I")
        self.assertEqual(cm.exception.code, "slot_not_empty")
        # 撤后补换可行（预算另给）
        w = self.seat.withdraw("rack-B", 1)
        self.assertEqual(list(w["installed_after"]), [])

    def test_incompatible_board_rejected(self):
        c = self.seat.slot_compatibility("rack-B", 1, "type-II")
        self.assertFalse(c["ok"])
        ev = self.seat.evaluate("rack-B", "req-x", self.apB["approval_id"],
                                [(1, "X", "type-II")])
        self.assertFalse(ev["slots"][0]["ok"])
        self.assertEqual(ev["slots"][0]["code"], "incompatible_board")

    def test_isolation_window_only_once_and_not_held(self):
        ra = self.a.reserve("rack-A", [(1, "A1"), (2, "A2")])
        self.a.upload_all(ra, [(1, "A1"), (2, "A2")])
        self.a.delete_volume("rack-A")
        self.p.make_reclaim_job("job-A"); self.p.reclaim_step("job-A", 1)
        rc = self.c.reserve("holder", [(1, "A1")]); self.c.upload_all(rc, [(1, "A1")])
        self.p.reopen_reclaim("job-A")
        self.seat.open_bench()
        with self.assertRaises(MaintenanceError) as cm:
            self.seat.isolate_once("rack-A", ra["request_id"], [1, 2])
        self.assertEqual(cm.exception.code, "slot_not_truly_vacated")
        iso = self.seat.isolate_once("rack-A", ra["request_id"], [2])
        self.assertEqual(iso["iso_count"], 1)
        with self.assertRaises(MaintenanceError) as cm:
            self.seat.isolate_once("rack-A", ra["request_id"], [2])
        self.assertEqual(cm.exception.code, "isolation_window_exhausted")

    def test_revoke_release_fact_keeps_approval_and_blocks_slot(self):
        rv, sha, _ = self._evacuate("spare", "sp", self.c)
        # 让 rack-B slot1 空着接受换装
        ap = self.seat.grant_approval("rack-B", max_boards=1)
        rev = self.seat.revoke_release_fact(rv["request_id"], sha, ap["approval_id"])
        self.assertTrue(rev["approval_still_active"])
        self.assertTrue(self.seat.approval_state(ap["approval_id"])["active"])
        ans = self.seat.requisition("rack-B", rv["request_id"], ap["approval_id"],
                                    [(1, "R2", "type-I")])
        self.assertEqual(ans["decision"], "blocked")
        self.assertEqual(ans["blocked"][0]["code"], "release_fact_revoked")

    def test_revoke_qualification_preserves_source(self):
        ap = self.seat.grant_approval("rack-A", max_boards=1)
        rev = self.seat.revoke_qualification("维护员-乙", ap["approval_id"])
        self.assertEqual(rev["source_preserved"], ap["approval_id"])
        self.assertTrue(self.seat.approval_state(ap["approval_id"])["active"])

    def test_formal_order_only_when_fully_cleared(self):
        ra = self.a.reserve("rack-A", [(1, "A1"), (2, "A2")])
        self.a.upload_all(ra, [(1, "A1"), (2, "A2")])
        self.a.delete_volume("rack-A")
        self.p.make_reclaim_job("job-A"); self.p.reclaim_step("job-A", 1)
        rc = self.c.reserve("holder", [(1, "A1")]); self.c.upload_all(rc, [(1, "A1")])
        self.p.reopen_reclaim("job-A")
        with self.assertRaises(MaintenanceError) as cm:
            self.seat.formal_order(ra["request_id"])
        self.assertEqual(cm.exception.code, "request_not_fully_cleared")
        rb = self.b.reserve("rack-B", [(1, "B1")]); self.b.upload_all(rb, [(1, "B1")])
        self.b.delete_volume("rack-B"); self.p.make_reclaim_job("job-B")
        self.p.reopen_reclaim("job-B")
        order = self.seat.formal_order(rb["request_id"])
        self.assertEqual(order["state"], "issued")

    def test_onsite_inspect_reports_uncleared(self):
        ra = self.a.reserve("rack-A", [(1, "A1"), (2, "A2")])
        self.a.upload_all(ra, [(1, "A1"), (2, "A2")])
        self.a.delete_volume("rack-A")
        self.p.make_reclaim_job("job-A"); self.p.reclaim_step("job-A", 1)
        rc = self.c.reserve("holder", [(1, "A1")]); self.c.upload_all(rc, [(1, "A1")])
        self.p.reopen_reclaim("job-A")
        site = self.seat.onsite_inspect(["rack-A"], [ra["request_id"]])
        self.assertEqual(len(site["uncleared_requests"]), 1)
        self.assertEqual(site["uncleared_requests"][0]["held_count"], 1)

    # ---- helpers ----
    def _evacuate(self, volume, spec, client):
        r = client.reserve(volume, [(1, spec)])
        client.upload_all(r, [(1, spec)])
        client.delete_volume(volume)
        self.p.make_reclaim_job("job-" + volume)
        self.p.reopen_reclaim("job-" + volume)
        return r, sha_hex(swatch_bytes(spec)), len(swatch_bytes(spec))


if __name__ == "__main__":
    unittest.main(verbosity=2)
