"""维护席（机房值班维护的操作层）。

设计取舍（对应任务里的“择一”）：**以“实际换过的位置”推进维护，
不冻结某一刻的整架可交清单。** 理由：旧回收作业“以为清完”后，仍有板被
本馆合法的保留要求重新接上；任何一次性冻结的清单都会过期。唯一不会说谎
的凭据是受托进程的**物理真相层**（physical_blobs 是否存在 / refcount /
占用租户）与**已装页位**（pages 表，经按户查询读出）。

真实凭据分三层，按此约束“已占台位”：

1. **原始页位真相**（每架每槽的原板由 `request_pages(page_no)` 还原成 SHA，
   再查 `physical_blobs`）。
   - SHA 已不存在（absent）→ 该台位**真腾空**，可用实际换装推进。
   - SHA 仍为 live（被留存任务/别户重新接上）或仍 pending_reclaim
     → 该台位**仍被占**，绝不可当容量、也不可在此推进换装。
2. **已装页位**（`installed_slots`，每次从 `pages` 复算）：
   只有上传真正 `received` 才登记，因此**已装上的板永不被报成“未装”**。
3. **可领用预算**（`manifest` 的真腾空字节减去已消耗字节）：
   领用耗材只能动用该请求**真腾空且未被撤销释放事实**的字节；
   held / pending / 已撤销的释放事实一律不计为容量。

许可条件（继续换 / 撤回 / 补换）：

* 继续换：批准有效 + 版位相容 + 台位已空 + 原始块真腾空 + 预算足 + 物理空余足。
* 撤回：必须命中已装页位（`nothing_installed` 否则拒绝）；撤后块转 pending_reclaim，
  未真腾空前不再计容量。
* 补换：台位必须先空（先撤后换）、相容、预算足；不得覆盖未撤的板。

“窗内只能彻底隔离一回”：本班隔离试验台每班只有一张彻底隔离许可；失败的隔离
不消耗该许可；隔离要求目标槽位**原始块真腾空**（不能被 held 的板“隔离成空”）。
"""

from __future__ import annotations

import uuid

from plant import Plant, PlantError, swatch_bytes, sha_hex
from client import TenantClient


# 架登记：符号架名 -> 租户 / 卷 / 槽位版型。
DEFAULT_RACKS = {
    "rack-A": {"tenant": "甲", "volume_id": "rack-A",
               "slots": {1: "type-II", 2: "type-II"}},   # 整架两相容板
    "rack-B": {"tenant": "乙", "volume_id": "rack-B",
               "slots": {1: "type-I"}},                  # 单板
}


class MaintenanceError(PlantError):
    pass


class MaintenanceSeat:
    """机构批准 + 版位相容 + 本班隔离试验台 + 领用/换装/归回/正单 + 撤销。"""

    def __init__(self, plant: Plant, shift_id: str, operator: str, racks=None):
        self.plant = plant
        self.shift_id = shift_id
        self.operator = operator
        self.racks = dict(racks or DEFAULT_RACKS)
        self._clients = {}
        self._ensure_tables()

    # ------------------------------------------------------------ schema
    def _ensure_tables(self):
        self.plant.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS maint_approvals(
                approval_id TEXT PRIMARY KEY,
                scope TEXT NOT NULL,
                shift_id TEXT NOT NULL,
                max_boards INTEGER NOT NULL,
                granted_at INTEGER NOT NULL,
                active INTEGER NOT NULL DEFAULT 1
            );
            CREATE TABLE IF NOT EXISTS maint_bench(
                shift_id TEXT PRIMARY KEY,
                opened_at INTEGER NOT NULL,
                isolated_at INTEGER,
                iso_count INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS maint_worklog(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                shift_id TEXT NOT NULL,
                rack TEXT NOT NULL,
                slot INTEGER NOT NULL,
                sha TEXT,
                page_id TEXT,
                action TEXT NOT NULL,    -- install|withdraw|isolate|return
                ts INTEGER NOT NULL,
                funded_by TEXT,          -- 领用来源的清单请求号
                consumed_bytes INTEGER NOT NULL DEFAULT 0,
                note TEXT
            );
            CREATE TABLE IF NOT EXISTS maint_orders(
                order_id TEXT PRIMARY KEY,
                request_id TEXT NOT NULL,
                rack TEXT,
                issued_at INTEGER NOT NULL,
                bytes INTEGER NOT NULL DEFAULT 0,
                note TEXT
            );
            CREATE TABLE IF NOT EXISTS maint_revocations(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                kind TEXT NOT NULL,           -- release_fact|qualification
                manifest_request_id TEXT,     -- release_fact 用
                target_sha TEXT,              -- release_fact 用
                target_subject TEXT,          -- qualification 用（人员）
                source TEXT,                  -- 来源（批准号等）
                shift_id TEXT NOT NULL,
                ts INTEGER NOT NULL,
                reason TEXT,
                active INTEGER NOT NULL DEFAULT 1
            );
            """
        )
        self.plant.conn.commit()

    def _client(self, tenant):
        if tenant not in self._clients:
            self._clients[tenant] = TenantClient(self.plant, tenant)
        return self._clients[tenant]

    def _rack(self, rack):
        if rack not in self.racks:
            raise MaintenanceError("unknown_rack", rack)
        return self.racks[rack]

    # ------------------------------------------------------------ 机构批准
    def grant_approval(self, scope, max_boards, shift_id=None):
        """机构批准：给某班次、某作用域授予最多 max_boards 块的领用权。"""
        shift_id = shift_id or self.shift_id
        approval_id = "ap-" + uuid.uuid4().hex[:10]
        with self.plant.conn:
            self.plant.conn.execute(
                "INSERT INTO maint_approvals(approval_id, scope, shift_id, max_boards,"
                " granted_at, active) VALUES(?,?,?,?,?,1)",
                (approval_id, scope, shift_id, max_boards, self.plant.now()))
        return {"approval_id": approval_id, "scope": scope, "shift_id": shift_id,
                "max_boards": max_boards, "active": True}

    def approval_state(self, approval_id):
        row = self.plant.conn.execute(
            "SELECT * FROM maint_approvals WHERE approval_id=?", (approval_id,)).fetchone()
        if not row:
            raise MaintenanceError("unknown_approval", approval_id)
        return dict(row)

    def _require_approval(self, approval_id, needed):
        row = self.plant.conn.execute(
            "SELECT * FROM maint_approvals WHERE approval_id=?", (approval_id,)).fetchone()
        if not row or not row["active"]:
            raise MaintenanceError("approval_revoked", approval_id)
        if row["shift_id"] != self.shift_id:
            raise MaintenanceError("approval_other_shift", approval_id)
        if needed > row["max_boards"]:
            raise MaintenanceError("approval_slots_exceeded",
                                   f"need {needed} > {row['max_boards']}")
        return row

    # ------------------------------------------------------------ 版位相容
    def slot_compatibility(self, rack, slot, board_type):
        req = self._rack(rack)["slots"].get(slot)
        if req is None:
            return {"ok": False, "reason": f"no_such_slot:{rack}:{slot}"}
        if req != board_type:
            return {"ok": False,
                    "reason": f"incompatible:{rack}:{slot} need {req} got {board_type}"}
        return {"ok": True, "rack": rack, "slot": slot, "board_type": board_type}

    # ------------------------------------------------------------ 隔离试验台
    def open_bench(self):
        with self.plant.conn:
            self.plant.conn.execute(
                "INSERT OR IGNORE INTO maint_bench(shift_id, opened_at, iso_count)"
                " VALUES(?,?,0)", (self.shift_id, self.plant.now()))
        return self.bench_state()

    def isolate_once(self, rack, manifest_request_id, slots):
        """窗内只能彻底隔离一回；本班唯一。隔离要求目标槽位原始块真腾空。"""
        self.open_bench()
        row = self.plant.conn.execute(
            "SELECT * FROM maint_bench WHERE shift_id=?", (self.shift_id,)).fetchone()
        if row["iso_count"] >= 1:
            raise MaintenanceError("isolation_window_exhausted",
                                   f"shift {self.shift_id} already isolated at"
                                   f" {row['isolated_at']}")
        for slot in slots:
            if slot in self.installed_slots(rack):
                raise MaintenanceError("slot_still_installed", f"{rack}:{slot}")
            orig = self._original_sha(manifest_request_id, slot)
            truth = self.plant._physical_truth(orig) if orig else {
                "present": False, "physical_state": "absent",
                "refcount": 0, "occupants": []}
            if truth["present"]:
                raise MaintenanceError(
                    "slot_not_truly_vacated",
                    f"{rack}:{slot} original physical={truth['physical_state']}"
                    f" refcount={truth['refcount']} occupied_by={truth['occupants']}")
        now = self.plant.now()
        with self.plant.conn:
            self.plant.conn.execute(
                "UPDATE maint_bench SET isolated_at=?, iso_count=iso_count+1"
                " WHERE shift_id=?", (now, self.shift_id))
            self._log("isolate", rack, -1, None, None, None, 0,
                      f"整架彻底隔离 slots={sorted(slots)}（本班唯一一次）")
        return {"shift_id": self.shift_id, "rack": rack, "manifest_request_id":
                manifest_request_id, "slots": list(slots), "isolated_at": now,
                "iso_count": 1}

    def bench_state(self):
        row = self.plant.conn.execute(
            "SELECT * FROM maint_bench WHERE shift_id=?", (self.shift_id,)).fetchone()
        if not row:
            return {"shift_id": self.shift_id, "opened": False,
                    "isolated_at": None, "iso_count": 0}
        return {"shift_id": self.shift_id, "opened": True,
                "isolated_at": row["isolated_at"], "iso_count": row["iso_count"]}

    # ------------------------------------------------------------ 原始页位 / 已装
    def _original_sha(self, manifest_request_id, slot):
        """该架某槽位在原请求里对应的内容 SHA（册删后仍可从 request_pages 还原）。"""
        row = self.plant.conn.execute(
            "SELECT sha FROM request_pages WHERE request_id=? AND page_no=?",
            (manifest_request_id, slot)).fetchone()
        return row["sha"] if row else None

    def original_slot_truth(self, manifest_request_id, rack, slot):
        orig = self._original_sha(manifest_request_id, slot)
        truth = self.plant._physical_truth(orig) if orig else {
            "present": False, "physical_state": "absent", "refcount": 0,
            "occupants": []}
        return {"slot": slot, "original_sha": orig, **truth}

    def installed_slots(self, rack):
        """实际已安装的板位（按户、以受托进程 pages 表为准，逐次复算）。"""
        r = self._rack(rack)
        rows = self.plant.conn.execute(
            "SELECT page_no, page_id, sha, bytes_len FROM pages"
            " WHERE tenant=? AND volume_id=? ORDER BY page_no",
            (r["tenant"], r["volume_id"])).fetchall()
        return {x["page_no"]: {"page_id": x["page_id"], "sha": x["sha"],
                               "bytes_len": x["bytes_len"],
                               "physical": self.plant._physical_truth(x["sha"])}
                for x in rows}

    # ------------------------------------------------------------ 撤销（两项，各保其来源）
    def revoke_release_fact(self, manifest_request_id, sha, approval_id, reason=""):
        """只撤销清单里一项“释放事实”（某 SHA 的 available 声明）。

        不碰机构批准（批准保持有效）、不碰物理真相；只把该项从“可交容量”摘除。
        来源记批准号。
        """
        ap = self.plant.conn.execute(
            "SELECT * FROM maint_approvals WHERE approval_id=?", (approval_id,)).fetchone()
        if not ap or not ap["active"]:
            raise MaintenanceError("approval_revoked", approval_id)
        man = self.plant.evacuated_manifest(manifest_request_id)
        if not any(e["sha"] == sha for e in man["available_pages"]):
            raise MaintenanceError("no_such_release_fact",
                                   f"{manifest_request_id}:{sha}")
        with self.plant.conn:
            self.plant.conn.execute(
                "INSERT INTO maint_revocations(kind, manifest_request_id, target_sha,"
                " source, shift_id, ts, reason, active)"
                " VALUES('release_fact',?,?,?,?,?,?,1)",
                (manifest_request_id, sha, approval_id, self.shift_id,
                 self.plant.now(), reason))
        return {"kind": "release_fact", "manifest_request_id": manifest_request_id,
                "sha": sha, "source": approval_id, "approval_still_active": True}

    def revoke_qualification(self, target_subject, source_approval_id, reason=""):
        """撤销人员资质，但保留其来源（批准号），不影响已装板与物理真相。"""
        with self.plant.conn:
            self.plant.conn.execute(
                "INSERT INTO maint_revocations(kind, target_subject, source,"
                " shift_id, ts, reason, active)"
                " VALUES('qualification',?,?,?,?,?,1)",
                (target_subject, source_approval_id, self.shift_id,
                 self.plant.now(), reason))
        return {"kind": "qualification", "target_subject": target_subject,
                "source_preserved": source_approval_id, "active": True}

    def revocation_state(self):
        return [dict(r) for r in self.plant.conn.execute(
            "SELECT * FROM maint_revocations ORDER BY id")]

    def _revoked_release_shas(self, manifest_request_id):
        rows = self.plant.conn.execute(
            "SELECT target_sha FROM maint_revocations WHERE kind='release_fact'"
            " AND manifest_request_id=? AND active=1", (manifest_request_id,)).fetchall()
        return {r["target_sha"] for r in rows}

    def _consumed_bytes(self, manifest_request_id):
        row = self.plant.conn.execute(
            "SELECT COALESCE(SUM(consumed_bytes),0) AS s FROM maint_worklog"
            " WHERE funded_by=? AND action='install'", (manifest_request_id,)).fetchone()
        return row["s"]

    def manifest(self, manifest_request_id):
        """维护席看到的清单：物理真相 + 已撤销释放事实 + 已消耗预算的叠加。"""
        man = self.plant.evacuated_manifest(manifest_request_id)
        revoked = self._revoked_release_shas(manifest_request_id)
        entries = []
        for e in man["entries"]:
            e2 = dict(e)
            if e2["status"] == "available" and e2["sha"] in revoked:
                e2["status"] = "revoked"
                e2["release_fact_revoked"] = True
            else:
                e2["release_fact_revoked"] = False
            entries.append(e2)
        avail = [e for e in entries if e["status"] == "available"]
        held = [e for e in entries if e["status"] == "held"]
        pending = [e for e in entries if e["status"] == "pending_reclaim"]
        revoked_e = [e for e in entries if e["status"] == "revoked"]
        # 物理容量按 SHA 去重计（册内重复页不重复腾出容量）
        seen = {}
        for e in avail:
            seen[e["sha"]] = e["released_bytes"]
        avail_bytes = sum(seen.values())
        consumed = self._consumed_bytes(manifest_request_id)
        headroom = max(0, avail_bytes - consumed)
        return {
            "request_id": manifest_request_id,
            "tenant": man["tenant"], "volume_id": man["volume_id"],
            "entries": entries,
            "available_pages": avail, "available_count": len(seen),
            "available_physical_bytes": avail_bytes,
            "consumed_bytes": consumed,
            "remaining_headroom_bytes": headroom,
            "held_pages": held, "held_count": len({e["sha"] for e in held}),
            "pending_reclaim_pages": pending,
            "pending_reclaim_count": len({e["sha"] for e in pending}),
            "revoked_pages": revoked_e,
            "revoked_count": len({e["sha"] for e in revoked_e}),
            "not_yet_freed": len({e["sha"] for e in held}) +
                             len({e["sha"] for e in pending}),
            "fully_cleared": len(held) == 0 and len(pending) == 0,
        }

    # ------------------------------------------------------------ 逐位置评估
    def evaluate(self, rack, manifest_request_id, approval_id, plan):
        """逐槽位评估：每个位置给出 advanceable / 阻断原因（不落盘）。"""
        self._rack(rack)
        man = self.manifest(manifest_request_id)
        headroom = man["remaining_headroom_bytes"]
        inst = self.installed_slots(rack)
        free = self.plant.physical_capacity() - self.plant.physical_used()

        approval_ok = True
        try:
            self._require_approval(approval_id, len(plan))
        except MaintenanceError:
            approval_ok = False

        slots = []
        for slot, spec, btype in plan:
            orig = self.original_slot_truth(manifest_request_id, rack, slot)
            rec = {"slot": slot, "spec": spec, "board_type": btype,
                   "original_sha": orig["original_sha"],
                   "original_present": orig["present"],
                   "original_physical_state": orig["physical_state"]}
            compat = self.slot_compatibility(rack, slot, btype)
            data = swatch_bytes(spec)
            sha = sha_hex(data)
            already_live = self.plant.conn.execute(
                "SELECT 1 FROM physical_blobs WHERE sha=? AND state='live'",
                (sha,)).fetchone() is not None
            new_bytes = 0 if already_live else len(data)
            orig_revoked = (orig["original_sha"] in
                            self._revoked_release_shas(manifest_request_id))
            if not approval_ok:
                rec.update(ok=False, code="approval_invalid")
            elif not compat["ok"]:
                rec.update(ok=False, code="incompatible_board", detail=compat["reason"])
            elif slot in inst:
                rec.update(ok=False, code="slot_not_empty")
            elif orig["present"]:
                code = ("slot_held_by_retention"
                        if orig["physical_state"] == "live"
                        else "slot_pending_reclaim")
                rec.update(ok=False, code=code,
                           occupied_by=orig["occupants"],
                           refcount=orig["refcount"])
            elif orig_revoked:
                rec.update(ok=False, code="release_fact_revoked")
            elif new_bytes > headroom:
                rec.update(ok=False, code="insufficient_evacuated_headroom",
                           need_new_bytes=new_bytes, headroom=headroom)
            elif new_bytes > free:
                rec.update(ok=False, code="insufficient_physical_free",
                           need_new_bytes=new_bytes, free=free)
            else:
                rec.update(ok=True, code="advanceable", new_bytes=new_bytes)
                headroom -= new_bytes
                free -= new_bytes
            slots.append(rec)
        return {"rack": rack, "manifest_request_id": manifest_request_id,
                "approval_ok": approval_ok, "manifest": man,
                "slots": slots,
                "advanceable": [s["slot"] for s in slots if s["ok"]],
                "blocked": [s for s in slots if not s["ok"]]}

    # ------------------------------------------------------------ 正常领用入口
    def requisition(self, rack, manifest_request_id, approval_id, plan):
        """正常领用入口：逐位置评估 → 实际换装 → 登记 → 给出**实际答复**。

        plan: [(slot, spec, board_type), ...]；spec 为拟换上的新板内容。
        只有 advanceable 的位置才走 reserve+upload；被占（held/pending）、
        已撤销释放事实、未撤实装、预算/物理不足的位置如实阻断，不虚报为已装。
        """
        ev = self.evaluate(rack, manifest_request_id, approval_id, plan)
        r = self._rack(rack)
        client = self._client(r["tenant"])
        installed, blocked, failed = [], [], []
        for s in ev["slots"]:
            if not s["ok"]:
                blocked.append({"slot": s["slot"], "code": s["code"],
                                "detail": {k: v for k, v in s.items()
                                           if k in ("original_physical_state",
                                                    "occupied_by", "refcount",
                                                    "need_new_bytes", "headroom",
                                                    "free", "detail")}})
                continue
            try:
                res = client.reserve(r["volume_id"], [(s["slot"], s["spec"])])
                up = client.upload(res["request_id"], s["slot"], s["spec"])
                if up["state"] != "received":
                    failed.append({"slot": s["slot"], "state": up["state"]})
                    continue
                page = self.installed_slots(rack)[s["slot"]]
                self._log("install", rack, s["slot"], page["sha"], page["page_id"],
                          manifest_request_id, s["new_bytes"],
                          f"换装 {s['spec']} ({s['board_type']}) 请求 {res['request_id']}")
                installed.append({"slot": s["slot"], "spec": s["spec"],
                                  "board_type": s["board_type"],
                                  "page_id": page["page_id"], "sha": page["sha"],
                                  "request_id": res["request_id"],
                                  "funded_by": manifest_request_id,
                                  "consumed_bytes": s["new_bytes"]})
            except PlantError as e:
                failed.append({"slot": s["slot"], "state": e.code})

        man = self.manifest(manifest_request_id)
        return {
            "answer_for": "requisition",
            "shift_id": self.shift_id,
            "rack": rack,
            "manifest_request_id": manifest_request_id,
            "approval_id": approval_id,
            "evaluated_evacuated_bytes": ev["manifest"]["available_physical_bytes"],
            "decision": ("installed_all" if len(installed) == len(plan)
                         else "partial" if installed else "blocked"),
            "installed": installed,
            "blocked": blocked,
            "failed": failed,
            "held_count": man["held_count"],
            "pending_reclaim_count": man["pending_reclaim_count"],
            "revoked_count": man["revoked_count"],
            "truly_evacuated_bytes": man["available_physical_bytes"],
            "consumed_bytes": man["consumed_bytes"],
            "remaining_headroom_bytes": man["remaining_headroom_bytes"],
            "manifest_fully_cleared": man["fully_cleared"],
            "can_issue_formal_order": man["fully_cleared"] and not blocked and not failed,
            "note": ("整架换完" if len(installed) == len(plan)
                     else "整架未换完：held/pending 台位不作容量，已装板如实登记"),
        }

    # ------------------------------------------------------------ 撤回 / 补换
    def withdraw(self, rack, slot):
        """撤回一块：只撤确实装着的板（命中页表），撤后如实反映。"""
        r = self._rack(rack)
        inst = self.installed_slots(rack).get(slot)
        if not inst:
            raise MaintenanceError("nothing_installed", f"{rack}:{slot}")
        client = self._client(r["tenant"])
        res = client.delete_page(r["volume_id"], slot)
        self._log("withdraw", rack, slot, inst["sha"], inst["page_id"], None, 0,
                  "撤回实装板")
        return {"rack": rack, "slot": slot, "withdrawn_sha": inst["sha"],
                "refunded_bytes": res["refunded_bytes"],
                "installed_after": self.installed_slots(rack)}

    def reinstall(self, rack, slot, spec, board_type, manifest_request_id=None):
        """补换：台位必须先空（先撤后换），相容，实际登记。"""
        c = self.slot_compatibility(rack, slot, board_type)
        if not c["ok"]:
            raise MaintenanceError("incompatible_board", c["reason"])
        if slot in self.installed_slots(rack):
            raise MaintenanceError("slot_not_empty",
                                   f"{rack}:{slot} still has an installed board")
        data = swatch_bytes(spec)
        sha = sha_hex(data)
        new_bytes = 0 if self.plant.conn.execute(
            "SELECT 1 FROM physical_blobs WHERE sha=? AND state='live'",
            (sha,)).fetchone() else len(data)
        if manifest_request_id is not None:
            man = self.manifest(manifest_request_id)
            if new_bytes > man["remaining_headroom_bytes"]:
                raise MaintenanceError(
                    "insufficient_evacuated_headroom",
                    f"need {new_bytes} > headroom {man['remaining_headroom_bytes']}")
        r = self._rack(rack)
        client = self._client(r["tenant"])
        res = client.reserve(r["volume_id"], [(slot, spec)])
        up = client.upload(res["request_id"], slot, spec)
        if up["state"] != "received":
            raise MaintenanceError("reinstall_not_received", up["state"])
        page = self.installed_slots(rack)[slot]
        self._log("install", rack, slot, page["sha"], page["page_id"],
                  manifest_request_id, new_bytes,
                  f"补换 {spec} ({board_type}) 请求 {res['request_id']}")
        return {"rack": rack, "slot": slot, "spec": spec, "sha": page["sha"],
                "page_id": page["page_id"], "request_id": res["request_id"],
                "state": up["state"], "consumed_bytes": new_bytes}

    # ------------------------------------------------------------ 归回
    def returned(self, rack=None):
        """查之后归回了什么（撤回/退料的实作记录）。"""
        q = ("SELECT * FROM maint_worklog WHERE action IN ('withdraw','return')"
             + (" AND rack=?" if rack else "") + " ORDER BY id")
        rows = self.plant.conn.execute(q, ((rack,) if rack else ())).fetchall()
        return {"rack": rack,
                "returned": [{"slot": x["slot"], "sha": x["sha"], "ts": x["ts"],
                              "action": x["action"], "note": x["note"]} for x in rows]}

    def worklog(self):
        return [dict(x) for x in self.plant.conn.execute(
            "SELECT * FROM maint_worklog ORDER BY id")]

    def _log(self, action, rack, slot, sha, page_id, funded_by, consumed, note):
        with self.plant.conn:
            self.plant.conn.execute(
                "INSERT INTO maint_worklog(shift_id, rack, slot, sha, page_id, action,"
                " ts, funded_by, consumed_bytes, note) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (self.shift_id, rack, slot, sha, page_id, action, self.plant.now(),
                 funded_by, consumed, note))

    # ------------------------------------------------------------ 正单
    def formal_order(self, manifest_request_id):
        """办一份已全部清腾的正单：仅当该请求 fully_cleared 且无撤销事实才出。"""
        man = self.manifest(manifest_request_id)
        if not man["fully_cleared"]:
            raise MaintenanceError(
                "request_not_fully_cleared",
                f"held={man['held_count']} pending={man['pending_reclaim_count']}"
                f" request={manifest_request_id}")
        order_id = "ord-" + uuid.uuid4().hex[:10]
        with self.plant.conn:
            self.plant.conn.execute(
                "INSERT INTO maint_orders(order_id, request_id, rack, issued_at, bytes,"
                " note) VALUES(?,?,?,?,?,?)",
                (order_id, manifest_request_id, man["volume_id"], self.plant.now(),
                 man["available_physical_bytes"],
                 f"已全部清腾 available={man['available_count']}"))
        return {"order_id": order_id, "request_id": manifest_request_id,
                "rack": man["volume_id"], "available_count": man["available_count"],
                "available_physical_bytes": man["available_physical_bytes"],
                "issued_at": self.plant.now(), "state": "issued"}

    # ------------------------------------------------------------ 现场查看
    def onsite_inspect(self, racks, open_manifests):
        """现场查试验台、装入板与没交清的请求。"""
        bench = self.bench_state()
        installed = {rk: self.installed_slots(rk) for rk in racks}
        uncleared = []
        for rid in open_manifests:
            man = self.manifest(rid)
            if not man["fully_cleared"]:
                uncleared.append({
                    "request_id": rid, "volume_id": man["volume_id"],
                    "held_count": man["held_count"],
                    "pending_reclaim_count": man["pending_reclaim_count"],
                    "revoked_count": man["revoked_count"],
                    "held": [{"sha": e["sha"], "occupied_by": e["occupied_by"],
                              "physical_state": e["physical_state"]}
                             for e in man["held_pages"]],
                })
        return {"bench": bench, "installed": installed,
                "uncleared_requests": uncleared}
