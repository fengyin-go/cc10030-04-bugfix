"""货物登记领域服务：跨模块业务链路（航次→货物、装载→舱单凭据→卸货）校验。"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.services.cross_module import (
    cargo_discharge_eligibility,
    check_cargo_tonnage,
    find_discharge_voucher,
    voyage_not_completed,
)
from app.store import store


class CargoService(BaseModuleService):
    MODULE = "cargo"
    ENTITY = "货物"
    OPERATION_TERM = "确认装载"
    LIST_FIELDS = [
        "货物品名", "托运方", "件数", "总吨数", "装载航次", "装货港", "卸货港",
        "卸货资格", "卸货凭据", "备注说明",
    ]
    REQUIRED_FIELDS = ["货物品名", "托运方", "件数"]
    STATUS_ORDER = ["草稿", "待装载", "已装载", "已卸货"]
    ACTION_RULES = {"确认装载": "已装载", "调整数量": "已装载", "确认卸货": "已卸货"}
    NEGATIVE_ACTIONS = []

    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]] | tuple[dict[str, Any] | None, str]:
        # 跨模块校验必须在创建条目之前执行，避免自身条目被重复计入吨位

        # 跨模块校验：装载航次必须存在且未完成
        voyage_id = values.get("装载航次", "")
        if voyage_id:
            ok, msg = voyage_not_completed(voyage_id)
            if not ok:
                return None, f"货物登记失败：{msg}"

        # 跨模块校验：总吨位不能超过船舶载重吨
        tonnage_str = str(values.get("总吨数", "0"))
        try:
            tonnage = float(tonnage_str)
        except (ValueError, TypeError):
            tonnage = 0.0
        if tonnage > 0 and voyage_id:
            ok, msg = check_cargo_tonnage(voyage_id, tonnage)
            if not ok:
                return None, f"货物登记失败：{msg}"

        # 基础必填校验和创建
        entry, missing = super().create_entry(values)
        if entry is None:
            return None, missing
        return entry, []

    def list_entries(self, **kwargs: Any) -> tuple[list[dict[str, Any]], int]:
        rows, total = super().list_entries(**kwargs)
        for row in rows:
            self._annotate(row)
        return rows, total

    def get_entry(self, entry_id: int) -> dict[str, Any] | None:
        entry = super().get_entry(entry_id)
        if entry is not None:
            self._annotate(entry)
        return entry

    def _annotate(self, row: dict[str, Any]) -> dict[str, Any]:
        """补充卸货资格与凭据信息，让港代理在列表上分清可受理与空态。"""
        eligible, reason, item = cargo_discharge_eligibility(row)
        status = row.get("status", "")
        if status == "已卸货":
            row["卸货资格"] = "已完成卸货"
            row["卸货凭据"] = row.get("卸货凭据编号") or (item or {}).get("凭据编号", "—")
        elif eligible:
            row["卸货资格"] = "可受理"
            row["卸货凭据"] = (item or {}).get("凭据编号", "—")
        else:
            row["卸货资格"] = "暂不可受理"
            row["卸货凭据"] = reason
        return row

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"

        if action == "确认卸货":
            # 幂等：已卸货货票再次提交申请不重复扣减件数
            if entry.get("status") == "已卸货":
                voucher_no = entry.get("卸货凭据编号", "原凭据")
                return entry, f"货票 {entry_id} 已凭 {voucher_no} 完成卸货，重复申请不重复扣减"

            # 核对该货票具备卸货资格：必须已确认装载，且在已签发舱单的可卸货清单上
            eligible, reason, voucher_item = cargo_discharge_eligibility(entry)
            if not eligible:
                return None, f"确认卸货失败：{reason}"

            manifest_row, list_item = find_discharge_voucher(entry)
            if manifest_row is None or list_item is None:
                return None, (
                    f"确认卸货失败：货票 {entry_id} 暂无确认装载凭据，"
                    "未进入已签发舱单的可卸货清单"
                )
            if list_item.get("卸货状态") == "已卸货":
                return None, f"确认卸货失败：凭据 {list_item.get('凭据编号')} 已使用，不能重复扣减"

            result, base_msg = super().run_action(entry_id, action)
            if result is None:
                return result, base_msg

            # 本次凭据与可卸货清单、舱单三者关联
            voucher_no = list_item.get("凭据编号", "")
            result["卸货凭据编号"] = voucher_no
            result["卸货舱单编号"] = manifest_row.get("id")
            list_item["卸货状态"] = "已卸货"
            try:
                manifest_row["累计已卸货件数"] = int(manifest_row.get("累计已卸货件数", 0)) + int(
                    float(str(entry.get("件数", 0)))
                )
            except (ValueError, TypeError):
                manifest_row["累计已卸货件数"] = int(manifest_row.get("累计已卸货件数", 0))

            self._annotate(result)
            return result, (
                f"货票 {entry_id} 确认卸货成功：凭据 {voucher_no} 已关联舱单 {manifest_row.get('id')} "
                f"的可卸货清单，本次扣减 {entry.get('件数')} 件"
            )

        return super().run_action(entry_id, action)
