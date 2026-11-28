"""舱单编制领域服务：跨模块业务链路（货物→舱单→可卸货清单→幂等）校验。"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.services.cross_module import (
    LOADED_CARGO_STATUSES,
    duplicate_manifest_check,
    voyage_cargo_loading,
    voyage_exists,
)


def _to_int(value: Any) -> int:
    try:
        return int(float(str(value)))
    except (ValueError, TypeError):
        return 0


def _to_float(value: Any) -> float:
    try:
        return float(str(value))
    except (ValueError, TypeError):
        return 0.0


class ManifestService(BaseModuleService):
    MODULE = "manifest"
    ENTITY = "舱单"
    OPERATION_TERM = "签发舱单"
    LIST_FIELDS = [
        "航次编号", "货物清单", "托运方汇总", "件数合计", "吨位合计",
        "可卸货清单", "待装载货票", "编制日期", "签发人员", "备注说明",
    ]
    REQUIRED_FIELDS = ["航次编号", "货物清单", "托运方汇总"]
    STATUS_ORDER = ["草稿", "待签发", "已签发", "已归档"]
    ACTION_RULES = {"签发舱单": "已签发", "退回修正": "草稿", "归档舱单": "已归档"}
    NEGATIVE_ACTIONS = []

    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]] | tuple[dict[str, Any] | None, str]:
        # 基础必填校验
        entry, missing = super().create_entry(values)
        if entry is None:
            return None, missing

        # 跨模块校验：航次必须存在
        voyage_id = values.get("航次编号", "")
        if voyage_id:
            ok, msg = voyage_exists(voyage_id)
            if not ok:
                return None, f"舱单编制失败：{msg}"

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
        """给舱单行补充待装载货票提示，让页面分清空态与可受理状态。"""
        voyage_id = str(row.get("航次编号", ""))
        _all_loaded, _cargo_rows, pending = voyage_cargo_loading(voyage_id)
        if row.get("status") == "已签发":
            row["待装载货票"] = "无（全船已装船）"
        elif pending:
            row["待装载货票"] = "；".join(
                f"货票{item.get('id')}（{item.get('货物品名', '')}，当前状态：{item.get('status', '')}）"
                for item in pending
            )
        else:
            row["待装载货票"] = "无"
        return row

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        entry = self.get_entry(entry_id)
        if entry is None:
            return super().run_action(entry_id, action)

        if action == "签发舱单":
            # 幂等：已签发舱单重复提交直接返回，不重建清单、不重复扣减
            if entry.get("status") == "已签发":
                return entry, "舱单已签发，无需重复操作"

            voyage_id = str(entry.get("航次编号", ""))

            # 同一航次只允许一张已签发舱单
            ok, msg = duplicate_manifest_check(voyage_id)
            if not ok:
                return None, f"签发失败：{msg}"

            all_loaded, cargo_rows, pending = voyage_cargo_loading(voyage_id)
            if not cargo_rows:
                return None, f"签发失败：航次 {voyage_id} 没有已装载货物"
            if pending:
                # 待装载货票未取得装船确认，不能进舱单、不能显示成已签发
                detail = "、".join(
                    f"货票{item.get('id')}（{item.get('货物品名', '')}，状态：{item.get('status', '')}）"
                    for item in pending
                )
                return None, (
                    f"签发失败：航次 {voyage_id} 仍有待装载货票：{detail}；"
                    "全船装载完成前不能签发舱单，港代理暂无可卸货清单"
                )

            # 以实际已装船货票重建舱单内容，保证与货物登记列表一致
            loaded_rows = sorted(
                (row for row in cargo_rows if row.get("status") in LOADED_CARGO_STATUSES),
                key=lambda row: int(row.get("id", 0)),
            )
            vouchers: list[dict[str, Any]] = []
            total_pieces = 0
            total_tonnage = 0.0
            shipper_pieces: dict[str, int] = {}
            manifest_lines: list[str] = []

            for cargo_row in loaded_rows:
                pieces = _to_int(cargo_row.get("件数"))
                tonnage = _to_float(cargo_row.get("总吨数"))
                total_pieces += pieces
                total_tonnage += tonnage
                shipper = str(cargo_row.get("托运方", "") or "未填托运方")
                shipper_pieces[shipper] = shipper_pieces.get(shipper, 0) + pieces
                voucher_no = f"UNLD-{voyage_id}-C{cargo_row.get('id')}"
                vouchers.append({
                    "凭据编号": voucher_no,
                    "货票编号": cargo_row.get("id"),
                    "货物品名": cargo_row.get("货物品名", ""),
                    "托运方": shipper,
                    "件数": pieces,
                    "总吨数": tonnage,
                    "卸货港": cargo_row.get("卸货港", ""),
                    "卸货状态": "待卸货",
                })
                manifest_lines.append(
                    f"{cargo_row.get('货物品名', '')}{pieces}件（货票{cargo_row.get('id')}）"
                )

            entry["货物清单"] = "；".join(manifest_lines)
            entry["托运方汇总"] = "；".join(f"{name}{pieces}件" for name, pieces in shipper_pieces.items())
            entry["件数合计"] = total_pieces
            entry["吨位合计"] = round(total_tonnage, 3)
            # 可卸货清单：港代理只凭这里的凭据受理实际到港货票
            entry["可卸货清单"] = vouchers
            entry["累计已卸货件数"] = 0

            result, base_msg = super().run_action(entry_id, action)
            if result is None:
                return result, base_msg
            self._annotate(result)
            return result, (
                f"舱单已签发：可卸货清单含 {len(vouchers)} 张货票，"
                f"全船合计 {total_pieces} 件，港代理可凭清单凭据受理卸货"
            )

        return super().run_action(entry_id, action)
