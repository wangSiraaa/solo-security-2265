"""维护班次实作演示：旧回收中断 → 重开 → 真凭据约束 → 两份实际答复。

跑法：python3 src/maintenance_demo.py

剧情对应任务：
* 甲 rack-A 两相容板整架换完；乙 rack-B 当班可单换其中一板。
* 旧回收作业只做完一半；恰在“以为清完”时，board-A1 被本馆合法的保留要求
  重新接上；中断重开可看到更晚的真腾空回条（board-A2）。
* 维护席以“实际换过的位置”推进，凭物理真相层约束已占台位。
* 窗内只能彻底隔离一回。
* 两份实际答复都走正常领用入口（reserve + upload）。
"""

from __future__ import annotations

import tempfile

from plant import Plant, PlantError, swatch_bytes, sha_hex
from client import TenantClient
from maintenance import MaintenanceSeat, MaintenanceError


def hr(t):
    print("\n" + "=" * 78)
    print(t)
    print("=" * 78)


def evacuate(p, client, volume, spec):
    """把一册上载后整册退库并完成回收，返回 (请求号, 内容 sha, 真腾空字节)。"""
    r = client.reserve(volume, [(1, spec)])
    client.upload_all(r, [(1, spec)])
    client.delete_volume(volume)
    p.make_reclaim_job("job-" + volume)
    p.reopen_reclaim("job-" + volume)
    sha = sha_hex(swatch_bytes(spec))
    return r, sha, len(swatch_bytes(spec))


def main():
    db = tempfile.mktemp(suffix=".db")
    p = Plant(db_path=db, physical_capacity=1 << 20, grace_seconds=60)
    for t in ("甲", "乙", "丙"):
        p.register_tenant(t, 100000)
    a = TenantClient(p, "甲")
    b = TenantClient(p, "乙")
    c = TenantClient(p, "丙")

    ra = a.reserve("rack-A", [(1, "type-II-A1"), (2, "type-II-A2")])
    a.upload_all(ra, [(1, "type-II-A1"), (2, "type-II-A2")])
    rb = b.reserve("rack-B", [(1, "type-I-B1")])
    b.upload_all(rb, [(1, "type-I-B1")])
    print("甲 rack-A 已装:", sorted(a.installed_slots("rack-A")))
    print("乙 rack-B 已装:", sorted(b.installed_slots("rack-B")))

    hr("1) 旧回收作业只做完一半（中断）")
    a.delete_volume("rack-A")
    p.make_reclaim_job("job-A")
    step = p.reclaim_step("job-A", count=1)
    print(f"  部分回收: freed={[x['sha'][:8] for x in step['freed']]}"
          f" remaining={step['remaining']} job={p.reclaim_job_state('job-A')['state']}")
    q1 = a.evacuated_view(ra["request_id"])
    print(f"  凭请求号查（甲台外视图）：available={q1['available_count']}"
          f" held={q1['held_count']} pending={q1['pending_reclaim_count']}"
          f" not_yet_freed={q1['not_yet_freed']}")

    hr("2) “以为清完”时，board-A1 被本馆合法保留要求重新接上")
    rh = c.reserve("holder", [(1, "type-II-A1")])
    c.upload_all(rh, [(1, "type-II-A1")])
    truth_a1 = p._physical_truth(sha_hex(swatch_bytes("type-II-A1")))
    print(f"  board-A1 物理真相: present={truth_a1['present']}"
          f" state={truth_a1['physical_state']} ref={truth_a1['refcount']}"
          f" occupied_by={truth_a1['occupants']}")

    hr("3) 中断重开：能看到更晚的真腾空回条（board-A2），但 A1 仍被占")
    reo = p.reopen_reclaim("job-A")
    print(f"  重开结果: freed={[x['sha'][:8] for x in reo['freed']]}"
          f" remaining={reo['remaining']} blocked={reo['blocked']}"
          f" job={p.reclaim_job_state('job-A')['state']}")
    q2 = a.evacuated_view(ra["request_id"])     # 台外：无 occupied_by
    print(f"  重开后甲台外视图: available={q2['available_count']}"
          f" held={q2['held_count']} pending={q2['pending_reclaim_count']}"
          f" fully_cleared={q2['fully_cleared']}")
    for e in q2["entries"]:
        print(f"    status={e['status']:>4} phys={e['physical_state']:>9}"
              f" ref={e['refcount']} held_by_retention={e['held_by_retention']}"
              f" release_ts={e['release_ts']} sha={e['sha'][:8]}")
    print("  => A1 不并入可交容量；A2 才是真腾空。")

    hr("4) 维护席：机构批准 + 版位相容 + 本班隔离试验台（唯一一次）")
    seat = MaintenanceSeat(p, shift_id="shift-1205", operator="值班维护")
    apA = seat.grant_approval(scope="rack-A", max_boards=2)
    print("  机构批准 rack-A:", apA["approval_id"], "max=2")
    seat.open_bench()
    try:
        seat.isolate_once("rack-A", ra["request_id"], [1, 2])
    except MaintenanceError as e:
        print("  整架隔离被拒（槽1 原板仍被占，不能隔离成空）:", e.code)
    iso = seat.isolate_once("rack-A", ra["request_id"], [2])
    print(f"  隔离槽2成功: iso_count={iso['iso_count']} isolated_at={iso['isolated_at']}")
    try:
        seat.isolate_once("rack-A", ra["request_id"], [2])
    except MaintenanceError as e:
        print("  第二次彻底隔离被拒（窗内只一次）:", e.code)

    hr("5) 实际答复①：甲 rack-A 整架计划（换两块新板）—— 正常领用入口")
    answer1 = seat.requisition(
        "rack-A", ra["request_id"], apA["approval_id"],
        [(1, "type-II-N1", "type-II"), (2, "type-II-N2", "type-II")])
    print(f"  答复: decision={answer1['decision']}")
    print(f"    已装(slot): {[x['slot'] for x in answer1['installed']]}")
    print(f"    阻断: {[(b['slot'], b['code']) for b in answer1['blocked']]}")
    print(f"    held={answer1['held_count']}"
          f" truly_evacuated={answer1['evaluated_evacuated_bytes']}"
          f" consumed={answer1['consumed_bytes']}"
          f" headroom={answer1['remaining_headroom_bytes']}")
    print(f"    can_issue_formal_order={answer1['can_issue_formal_order']}"
          f"（{answer1['note']}）")
    print("  已装以页表为准:", sorted(seat.installed_slots("rack-A")))

    hr("6) 乙 rack-B：旧板真退库产生真腾空容量")
    b.delete_volume("rack-B")
    p.make_reclaim_job("job-B")
    p.reopen_reclaim("job-B")
    qb = b.evacuated_view(rb["request_id"])
    print(f"  乙 rack-B 请求清单: available={qb['available_count']}"
          f" bytes={qb['available_physical_bytes']}"
          f" fully_cleared={qb['fully_cleared']}")

    hr("7) 实际答复②：乙 rack-B 当班单换一板 —— 正常领用入口")
    apB = seat.grant_approval(scope="rack-B", max_boards=1)
    answer2 = seat.requisition(
        "rack-B", rb["request_id"], apB["approval_id"], [(1, "type-I-B2", "type-I")])
    print(f"  答复: decision={answer2['decision']}"
          f" installed={[x['slot'] for x in answer2['installed']]}"
          f" can_issue_formal_order={answer2['can_issue_formal_order']}")
    print(f"  已装（以页表为准）: {sorted(seat.installed_slots('rack-B'))}"
          f" sha={[v['sha'][:8] for v in seat.installed_slots('rack-B').values()]}")

    hr("8) 撤回与补换：只撤实装、先撤后换、预算不足不可虚装")
    w = seat.withdraw("rack-B", 1)
    print(f"  撤回 slot1: withdrawn={w['withdrawn_sha'][:8]}"
          f" installed_after={list(w['installed_after'])}")
    # rack-B 清单预算已用尽 -> 补换被拒（真凭据：不拿 pending 当容量）
    try:
        seat.reinstall("rack-B", 1, "type-I-B3", "type-I", rb["request_id"])
    except MaintenanceError as e:
        print("  预算用尽的补换被拒:", e.code)
    # 另行真腾空 400B（丙 spare）后，补换成功并实装登记
    rsp, spar_sha, _ = evacuate(p, c, "spare", "spare-sp")
    seat.reinstall("rack-B", 1, "type-I-B3", "type-I", rsp["request_id"])
    inst_after = seat.installed_slots("rack-B")
    print("  补换成功（由 spare 真腾空供预算）:",
          [(k, v['sha'][:8]) for k, v in inst_after.items()])
    print("  相容性 type-II@rack-B:1 ->",
          seat.slot_compatibility("rack-B", 1, "type-II"))
    print("  归回实作:", seat.returned("rack-B"))

    hr("9) 撤销两项：只撤一项释放事实（保批准）；撤人员资质（保来源）")
    rv, rv_sha, _ = evacuate(p, c, "revtest", "rev-sp")
    apR = seat.grant_approval(scope="rack-B", max_boards=1)
    # 让 rack-B slot1 空出来，方可验证“撤销后同一位置不再可换”
    seat.withdraw("rack-B", 1)
    rev1 = seat.revoke_release_fact(rv["request_id"], rv_sha, apR["approval_id"],
                                    reason="释放事实复核撤销")
    print("  撤销释放事实:", rev1["sha"][:8],
          "批准仍有效=", rev1["approval_still_active"])
    m_after = seat.manifest(rv["request_id"])
    print("  撤销后清单: available=", m_after["available_count"],
          "revoked=", m_after["revoked_count"],
          "entry.status=", [e["status"] for e in m_after["entries"]])
    # 核实“是否换成”：同一位置由已撤销的释放事实供预算 -> 被阻断
    ans_rev = seat.requisition("rack-B", rv["request_id"], apR["approval_id"],
                               [(1, "type-I-R2", "type-I")])
    print("  撤销后再领用: decision=", ans_rev["decision"],
          "blocked=", [(b['slot'], b['code']) for b in ans_rev['blocked']])
    rev2 = seat.revoke_qualification("维护员-乙", apR["approval_id"], reason="资质过期")
    print("  撤人员资质: subject=", rev2["target_subject"],
          "来源保留=", rev2["source_preserved"],
          "批准仍在=", seat.approval_state(apR["approval_id"])["active"])
    print("  撤销记录:",
          [(r["kind"], (r["target_sha"] or "")[:8], r["target_subject"], r["source"])
           for r in seat.revocation_state()])

    hr("10) 正单：只有已全部清腾的请求才可出")
    try:
        seat.formal_order(ra["request_id"])
    except MaintenanceError as e:
        print("  rack-A 请求出正单被拒（仍有 held）:", e.code)
    order = seat.formal_order(rb["request_id"])
    print("  rack-B 正单:", {k: order[k] for k in
          ("order_id", "request_id", "available_count",
           "available_physical_bytes", "state")})

    hr("11) 现场查：试验台、装入板与没交清的请求")
    site = seat.onsite_inspect(["rack-A", "rack-B"], [ra["request_id"], rb["request_id"]])
    print("  试验台:", site["bench"])
    print("  装入板 rack-A:",
          {k: v["sha"][:8] for k, v in site["installed"]["rack-A"].items()})
    print("  装入板 rack-B:",
          {k: v["sha"][:8] for k, v in site["installed"]["rack-B"].items()})
    print("  没交清的请求:")
    for u in site["uncleared_requests"]:
        print(f"    {u['request_id']} vol={u['volume_id']} held={u['held_count']}"
              f" pending={u['pending_reclaim_count']} revoked={u['revoked_count']}"
              f" held_detail={[(h['sha'][:8], h['occupied_by']) for h in u['held']]}")

    print("\n演示完成。")


if __name__ == "__main__":
    main()
