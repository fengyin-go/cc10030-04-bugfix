"""舱单签发与货物交接链路：A/B 两票独立受理、可卸货清单与卸货凭据联动。

场景：
- 甲公司 A 票 4 件先装船；乙公司 B 票 6 件补报装载，港代理此时正受理 A 的卸货；
- B 装载回执返回前，A 也不能取得卸货凭据（舱单含待装载项，不能签发）；
- B 装好后全船舱单按两票核对合计 10 件；
- A 单独凭清单凭据受理卸货，B 失败时能查到「暂无确认装载凭据」原因；
- A 重复提交卸货申请幂等，不重复扣减 4 件。
"""
from __future__ import annotations

from app.services.cargo import CargoService
from app.services.cross_module import cargo_discharge_eligibility
from app.services.manifest import ManifestService
from app.services.vessel import VesselService
from app.services.voyage import VoyageService
from app.store import store


def _setup_voyage() -> int:
    vessel_svc = VesselService()
    entry, result = vessel_svc.create_entry({
        "船名": "交接链路测试船", "总吨位": "30000", "载重吨": "50000",
    })
    assert entry is not None, result
    vessel_svc.run_action(entry["id"], "确认档案")

    voyage_svc = VoyageService()
    voyage, result = voyage_svc.create_entry({
        "船舶编号": entry["id"], "航线编号": 3, "计划离港": "2026-12-01",
    })
    assert voyage is not None, result
    return int(voyage["id"])


def _create_cargo(name: str, shipper: str, pieces: str, voyage_id: int) -> dict:
    svc = CargoService()
    entry, result = svc.create_entry({
        "货物品名": name,
        "托运方": shipper,
        "件数": pieces,
        "总吨数": "2",
        "装载航次": voyage_id,
        "装货港": "上海港",
        "卸货港": "宁波港",
    })
    assert entry is not None, result
    return entry


class TestManifestDischargeChain:
    def test_full_ab_scenario(self):
        voyage_id = _setup_voyage()
        cargo_svc = CargoService()
        manifest_svc = ManifestService()

        # A 票 4 件已装船，B 票 6 件仅补报、尚未确认装载
        ticket_a = _create_cargo("A 票机械件", "甲公司", "4", voyage_id)
        ticket_b = _create_cargo("B 票电子件", "乙公司", "6", voyage_id)
        ok, _ = cargo_svc.run_action(ticket_a["id"], "确认装载")
        assert ok is not None

        manifest, _ = manifest_svc.create_entry({
            "航次编号": voyage_id,
            "货物清单": "待核对",
            "托运方汇总": "待核对",
        })
        assert manifest is not None

        # 1. B 装载回执返回前，含待装载货票的舱单不能签发
        result, msg = manifest_svc.run_action(manifest["id"], "签发舱单")
        assert result is None, "有待装载货票时舱单不得签发"
        assert "待装载" in msg
        manifest_row = store.find("manifest", manifest["id"])
        assert manifest_row["status"] != "已签发", "页面不得把待签发舱单显示成已签发"

        # 2. 此时 A 尝试办理卸货：暂无确认装载凭据（清单未签发）
        ok_a, reason_a, item_a = cargo_discharge_eligibility(
            store.find("cargo", ticket_a["id"]))
        assert ok_a is False and item_a is None
        assert "暂无确认装载凭据" in reason_a
        result, msg = cargo_svc.run_action(ticket_a["id"], "确认卸货")
        assert result is None
        assert "暂无确认装载凭据" in msg

        # B 同样不可受理，且能查到明确原因
        ok_b, reason_b, _ = cargo_discharge_eligibility(
            store.find("cargo", ticket_b["id"]))
        assert ok_b is False
        assert "暂无确认装载凭据" in reason_b and "未确认装载" in reason_b

        # 3. 装好 B 后全船舱单可按两票核对，合计 10 件
        cargo_svc.run_action(ticket_b["id"], "确认装载")
        result, msg = manifest_svc.run_action(manifest["id"], "签发舱单")
        assert result is not None, msg
        assert result["件数合计"] == 10
        assert result["吨位合计"] == 4.0
        vouchers = result["可卸货清单"]
        assert len(vouchers) == 2
        assert {v["货票编号"] for v in vouchers} == {ticket_a["id"], ticket_b["id"]}
        assert all(v["卸货状态"] == "待卸货" for v in vouchers)

        # 4. A 可单独受理；B 独立受理路径上的失败原因可查询
        ok_a, reason_a, item_a = cargo_discharge_eligibility(
            store.find("cargo", ticket_a["id"]))
        assert ok_a is True and item_a["凭据编号"] == f"UNLD-{voyage_id}-C{ticket_a['id']}"

        # 列表注解：A 显示可受理，B 在未受理前显示可受理但两票各自独立
        rows, total = cargo_svc.list_entries(filters={"装载航次": str(voyage_id)}, size=100)
        assert total == 2
        by_id = {int(row["id"]): row for row in rows}
        assert by_id[ticket_a["id"]]["卸货资格"] == "可受理"
        assert by_id[ticket_a["id"]]["卸货凭据"].startswith("UNLD-")

        # 5. A 凭清单凭据确认卸货，凭据与舱单关联并扣减 4 件
        result, msg = cargo_svc.run_action(ticket_a["id"], "确认卸货")
        assert result is not None, msg
        assert result["卸货凭据编号"] == f"UNLD-{voyage_id}-C{ticket_a['id']}"
        assert result["卸货舱单编号"] == manifest["id"]
        manifest_row = store.find("manifest", manifest["id"])
        assert manifest_row["累计已卸货件数"] == 4
        used = next(v for v in manifest_row["可卸货清单"] if v["货票编号"] == ticket_a["id"])
        assert used["卸货状态"] == "已卸货"

        # 6. A 再次提交卸货申请：幂等，不重复扣减
        result2, msg2 = cargo_svc.run_action(ticket_a["id"], "确认卸货")
        assert result2 is not None and "不重复扣减" in msg2
        assert store.find("manifest", manifest["id"])["累计已卸货件数"] == 4

        # B 的凭据仍未使用，可独立受理
        ok_b, reason_b, item_b = cargo_discharge_eligibility(
            store.find("cargo", ticket_b["id"]))
        assert ok_b is True and item_b["件数"] == 6
        result_b, msg_b = cargo_svc.run_action(ticket_b["id"], "确认卸货")
        assert result_b is not None, msg_b
        assert store.find("manifest", manifest["id"])["累计已卸货件数"] == 10

        # 7. 舱单重复签发幂等，且清单不被重建
        result3, msg3 = manifest_svc.run_action(manifest["id"], "签发舱单")
        assert result3 is not None and "无需重复操作" in msg3
        assert result3["件数合计"] == 10

    def test_manifest_list_annotates_pending_tickets(self):
        voyage_id = _setup_voyage()
        manifest_svc = ManifestService()
        ticket = _create_cargo("待装货票", "丙公司", "3", voyage_id)

        manifest, _ = manifest_svc.create_entry({
            "航次编号": voyage_id, "货物清单": "x", "托运方汇总": "y",
        })
        rows, total = manifest_svc.list_entries(
            filters={"航次编号": str(voyage_id)}, size=100)
        assert total == 1
        row = next(item for item in rows if int(item["id"]) == manifest["id"])
        assert f"货票{ticket['id']}" in row["待装载货票"]

        # 空态：没有可卸货清单，直到整船完成并签发
        assert not row.get("可卸货清单")

    def test_discharge_failure_reason_visible_in_list(self):
        voyage_id = _setup_voyage()
        cargo_svc = CargoService()
        ticket = _create_cargo("未装船货票", "丁公司", "2", voyage_id)
        rows, _ = cargo_svc.list_entries(filters={"装载航次": str(voyage_id)}, size=100)
        row = next(item for item in rows if int(item["id"]) == ticket["id"])
        assert row["卸货资格"] == "暂不可受理"
        assert "暂无确认装载凭据" in row["卸货凭据"]
