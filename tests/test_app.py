import io
import json
import math
import re
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path

from openpyxl import load_workbook

from app import ASSET_VERSION, create_app, discard_on_error
from calculations import (calculate_summary, composition_ten, haversine_distance,
                          order_species_by_after, round_half_up, unit_volume)
from export_xlsx import build_project_workbook
from param_parser import ParamError, parse_program_params, public_params
from workbook import WorkbookError, parse_workbook, survey_species


ROOT = Path(__file__).resolve().parents[1]
SAMPLE = ROOT / "data" / "中幼林抚育林木采伐调查设计总表.xlsx"
WEIXIN = ROOT / "tpl" / "威信中幼林抚育林木采伐调查设计.上线版.xlsx"

FOREST_SCHEMA = """
CREATE TABLE users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE,
    display_name TEXT,
    password_hash TEXT,
    is_admin INTEGER NOT NULL DEFAULT 0,
    is_active INTEGER NOT NULL DEFAULT 1,
    expires_at TEXT,
    created_at TEXT
);
"""


def make_forest_db(path, users):
    """建一个最小 forest_web.db：只保留鉴权要用的 users 表。"""
    conn = sqlite3.connect(path)
    conn.executescript(FOREST_SCHEMA)
    conn.executemany(
        "INSERT INTO users(id, username, display_name, is_admin, is_active, expires_at)"
        " VALUES(?,?,?,?,?,?)", users,
    )
    conn.commit()
    conn.close()


def workbook_with_params(rows, name="带参数.xlsx"):
    """复制真实工作簿并追加「程序参数」sheet，返回 bytes。"""
    with tempfile.TemporaryDirectory() as temp:
        path = Path(temp) / name
        shutil.copy(SAMPLE, path)
        wb = load_workbook(path)
        ws = wb.create_sheet("程序参数")
        ws.append(["key", "value", "类型", "默认值", "说明", "示例"])
        for row in rows:
            ws.append(row)
        wb.save(path)
        return path.read_bytes()


def workbook_with_composition(text, name="改组成.xlsx"):
    """复制真实工作簿，把第一个小班（块）的「树种组成」改成 text，返回 bytes。

    首表表头在第 2 行、下面有纵向合并（A2:A4…），数据从合并区之后的第一行开始——
    直接写 header_row+1 会把表头改掉，所以按合并区的 max_row+1 定位。
    """
    with tempfile.TemporaryDirectory() as temp:
        path = Path(temp) / name
        shutil.copy(SAMPLE, path)
        wb = load_workbook(path)
        ws = wb.worksheets[0]
        header_row = column = None
        for row in range(1, 16):
            for col in range(1, ws.max_column + 1):
                value = str(ws.cell(row, col).value or "").replace("\n", "").strip()
                if value == "树种组成":
                    header_row, column = row, col
                    break
            if header_row:
                break
        data_start = header_row + 1
        for merged in ws.merged_cells.ranges:
            if merged.min_row <= header_row <= merged.max_row:
                data_start = max(data_start, merged.max_row + 1)
        ws.cell(data_start, column).value = text
        wb.save(path)
        return path.read_bytes()


def workbook_with_unique_column(header="调查编号", param_rows=(), duplicate_numbers=False,
                                duplicate_uids=False, name="唯一列.xlsx"):
    """复制真实工作簿：末尾追加一列唯一编号（U0001…），用于「唯一ID列」用例。

    - duplicate_numbers=True：前两行小班号改成同一个值（模拟跨村重名，真实总表会这样）；
    - duplicate_uids=True：前两行唯一列改成同一个值（模拟坏表，验证上传检查）。
    """
    with tempfile.TemporaryDirectory() as temp:
        path = Path(temp) / name
        shutil.copy(SAMPLE, path)
        wb = load_workbook(path)
        ws = wb.worksheets[0]
        header_row = column = None
        for row in range(1, 16):
            for col in range(1, ws.max_column + 1):
                value = str(ws.cell(row, col).value or "").replace("\n", "").strip()
                if value == "小班号":
                    header_row, column = row, col
                    break
            if header_row:
                break
        data_start = header_row + 1
        for merged in ws.merged_cells.ranges:
            if merged.min_row <= header_row <= merged.max_row:
                data_start = max(data_start, merged.max_row + 1)
        uid_column = ws.max_column + 1
        ws.cell(header_row, uid_column).value = header
        rows = []
        for row in range(data_start, ws.max_row + 1):
            values = [ws.cell(row, col).value for col in range(1, ws.max_column + 1)]
            if all(value is None or str(value).strip() == "" for value in values):
                continue
            rows.append(row)
        for index, row in enumerate(rows, start=1):
            ws.cell(row, uid_column).value = f"U{index:04d}"
        if duplicate_numbers and len(rows) >= 2:
            ws.cell(rows[1], column).value = ws.cell(rows[0], column).value
        if duplicate_uids and len(rows) >= 2:
            ws.cell(rows[1], uid_column).value = ws.cell(rows[0], uid_column).value
        if param_rows:
            params = wb.create_sheet("程序参数")
            params.append(["key", "value", "类型", "默认值", "说明", "示例"])
            for item in param_rows:
                params.append(list(item))
        wb.save(path)
        return path.read_bytes()

def workbook_with_renamed_number(new_name, with_param=True, name="改名小班.xlsx"):
    """把第一个 sheet 的「小班号」表头整体改名（模拟「表里根本没有小班号列」的老系统导出）。

    with_param=True 时同时写参数表 `唯一ID列 = 新列名` —— 用来验证表头定位与显示键的兜底。
    """
    with tempfile.TemporaryDirectory() as temp:
        path = Path(temp) / name
        shutil.copy(SAMPLE, path)
        wb = load_workbook(path)
        ws = wb.worksheets[0]
        for row in range(1, 16):
            for col in range(1, ws.max_column + 1):
                value = str(ws.cell(row, col).value or "").replace("\n", "").strip()
                if value == "小班号":
                    ws.cell(row, col).value = new_name
                    break
            else:
                continue
            break
        if with_param:
            params = wb.create_sheet("程序参数")
            params.append(["key", "value", "类型", "默认值", "说明", "示例"])
            params.append(["唯一ID列", new_name, "列名", "小班号", "", ""])
        wb.save(path)
        return path.read_bytes()


class WorkbookTests(unittest.TestCase):
    def test_parse_base_data_and_plot_schema(self):
        parsed = parse_workbook(SAMPLE)
        self.assertEqual(len(parsed["records"]), 684)
        self.assertEqual(parsed["records"][0]["fields"]["number"], "XP-01")
        # v1.8.8：覆盖主键默认就是小班号，无参数表时行为与 v1.8.7 完全一致
        self.assertEqual(parsed["id_column"], "小班号")
        self.assertEqual(parsed["records"][0]["uid"], "XP-01")
        self.assertEqual([item["name"] for item in parsed["records"][0]["species"]], ["云南松", "其他阔叶"])
        self.assertEqual(parsed["schema"]["diameters"], list(range(6, 51, 2)))
        self.assertEqual(set(parsed["schema"]["species"]), {"云南松", "油杉", "其他阔叶", "栎类"})
        self.assertEqual(parsed["schema"]["area_factor"], 15)

    def test_workbook_without_param_sheet_defaults_to_photo_only(self):
        params = parse_workbook(SAMPLE)["params"]
        self.assertEqual(params["功能"], ["拍照"])          # v1.3：默认不显示轨迹（C17）
        self.assertEqual(params["压缩最长边"], 1440)
        self.assertEqual(params["压缩质量"], 0.8)
        self.assertEqual(params["source_sheet"], "")
        # v1.5：照片只存相册，目录/文件名默认由模板给出；项目名称留空由 App 端回落 App 名
        self.assertEqual(params["项目名称"], "")
        self.assertEqual(params["说明"], "")
        self.assertEqual(params["目录"], "{{项目名称}}/{{小班号}}")
        self.assertEqual(params["相片文件名"], "{{项目名称}}_{{小班号}}_样地{{样地号}}_{{时间}}")
        self.assertEqual(params["水印内容"], ["项目名称", "林班", "小班", "时间", "坐标"])  # v1.8.10 林班在小班前
        self.assertEqual(params["唯一ID列"], "小班号")      # v1.8.8 默认小班号

    def test_grouped_volume_matches_sample_formula(self):
        parsed = parse_workbook(SAMPLE)
        params = parsed["schema"]["species"]["云南松"]
        self.assertEqual(unit_volume(params, 6, 8), 0.013)
        survey = {
            "plot_no": "1",
            "trees": {
                "云南松": {"6": {"height": 8, "count": 2}},
                "其他阔叶": {"6": {"height": 8, "count": 2}},
            },
            "cut": {"6": 2},
        }
        summary = calculate_summary(survey, parsed["schema"], ["云南松", "其他阔叶"])
        # v1.8.6：样地株数 = 活立木 4 + 采伐 2；蓄积同理含采伐（0.05 + 0.025）
        self.assertEqual(summary["standing_count"], 4)
        self.assertEqual(summary["plot_count"], 6)
        self.assertEqual(summary["total_volume"], 0.075)
        self.assertEqual(summary["per_hectare_count"], 90)
        self.assertEqual(summary["per_hectare_volume"], 1.125)
        self.assertEqual(summary["cut_count"], 2)

    def test_summary_after_cutting_uses_plot_volume_and_composition(self):
        """v1.6.2：作业后每亩株数 / 两项强度 / 抚育后树种组成（蓄积凑十）。
        采伐只记径阶，混交径阶按株数比例分摊；蓄积强度用样地单株材积口径。"""
        parsed = parse_workbook(SAMPLE)
        schema = parsed["schema"]
        kun, other = schema["species"]["云南松"], schema["species"]["其他阔叶"]
        survey = {
            "plot_no": "1",
            "trees": {
                "云南松": {"6": {"height": 8, "count": 2}, "10": {"height": 10, "count": 2}},
                "其他阔叶": {"6": {"height": 8, "count": 2}},
            },
            "cut": {"6": 2, "50": 2},   # 50 径阶没有调查株数 → 不参与树种分摊
        }
        summary = calculate_summary(survey, schema, ["云南松", "其他阔叶"])
        self.assertEqual(summary["standing_count"], 6)          # 活立木 = 保留
        self.assertEqual(summary["plot_count"], 10)             # 伐前 = 6 + 4
        self.assertEqual(summary["cut_count"], 4)
        self.assertEqual(summary["remaining_count"], 6)         # 保留株数就是活立木
        self.assertEqual(summary["per_mu_count_after"], 6.0)    # 6*15/15
        self.assertEqual(summary["count_intensity"], 40.0)      # 4/(6+4)，2 位小数
        self.assertIsNone(summary["small_class_cut_count"])      # 没传小班面积 → 不折算
        # 径阶 6 采伐 2 株按 2:2 分摊 → 各 1 株，蓄积只用样地单株材积
        expected_cut_volume = unit_volume(kun, 6, 8) + unit_volume(other, 6, 8)
        self.assertEqual(summary["plot_cut_volume"], round_half_up(expected_cut_volume, 3))
        # 蓄积强度的分母是伐前蓄积（活立木 + 采伐），与株数强度同源
        self.assertAlmostEqual(
            summary["volume_intensity"],
            expected_cut_volume / (summary["standing_volume"] + expected_cut_volume) * 100,
            delta=0.006,
        )
        # 传面积才折算：小班采伐株数 = 每亩采伐株数 × 小班面积
        with_area = calculate_summary(survey, schema, ["云南松", "其他阔叶"], 220.72)
        self.assertEqual(with_area["small_class_cut_count"],
                         round_half_up(4 * 15 / 15 * 220.72, 0))
        # 工作簿公式口径保留、且与样地口径不同（防止以后误把强度改回公式口径）
        self.assertNotEqual(summary["cut_volume"], summary["plot_cut_volume"])
        parts = re.findall(r"(\d+)([^\d]+)", summary["composition_after"])
        self.assertEqual(sum(int(value) for value, _ in parts), 10)
        self.assertEqual({name for _, name in parts}, {"云南松", "其他阔叶"})

    def test_plot_count_is_pre_cut_standing_plus_cut(self):
        """v1.8.6 口径回归：样地株数 = 活立木（保留）+ 采伐；保留株数 = 活立木；
        株数强度 = 采伐 ÷ (活立木 + 采伐)。

        真实现场（YJ-1720 样地 2）：活立木 98 株、采伐 23 株 → 样地 121 株、保留 98 株、
        强度 19.01%，与设计总表该小班的 19% 对得上；旧口径 23÷98=23.47% 对不上。
        """
        parsed = parse_workbook(SAMPLE)
        schema = parsed["schema"]
        kun = schema["species"]["云南松"]
        survey = {
            "plot_no": "2",
            "trees": {"云南松": {"8": {"height": 8, "count": 60},
                                 "10": {"height": 9, "count": 38}}},
            "cut": {"8": 15, "10": 8},
        }
        summary = calculate_summary(survey, schema, ["云南松"], 244.3)
        self.assertEqual(summary["standing_count"], 98)
        self.assertEqual(summary["plot_count"], 121)
        self.assertEqual(summary["remaining_count"], 98)
        self.assertEqual(summary["per_hectare_count"], 121 * schema["area_factor"])
        self.assertEqual(summary["per_mu_count_after"], round_half_up(98 * schema["area_factor"] / 15, 1))
        self.assertEqual(summary["count_intensity"], 19.01)        # 23 ÷ 121
        self.assertEqual(summary["small_class_cut_count"], round_half_up(23 * 244.3, 0))
        # 平均胸径按伐前总体（含采伐径阶），不能只算活立木
        expected_dbh = math.sqrt((60 * 64 + 38 * 100 + 15 * 64 + 8 * 100) / 121)
        self.assertAlmostEqual(summary["average_dbh"], expected_dbh, places=6)
        # 采伐蓄积、蓄积强度与伐前蓄积同源
        cut_volume = (unit_volume(kun, 8, 8) * 15) + (unit_volume(kun, 10, 9) * 8)
        self.assertEqual(summary["plot_cut_volume"], round_half_up(cut_volume, 3))
        self.assertEqual(summary["total_volume"], round_half_up(summary["standing_volume"] + cut_volume, 3))
        self.assertAlmostEqual(summary["volume_intensity"],
                               cut_volume / summary["total_volume"] * 100, delta=0.01)

    def test_composition_ten_rounds_to_exactly_ten(self):
        self.assertEqual(composition_ten({"a": 9, "b": 1}), "9a1b")
        self.assertEqual(composition_ten({"a": 5, "b": 5}), "5a5b")
        self.assertEqual(composition_ten({"a": 100, "b": 1}), "10a")
        self.assertEqual(composition_ten({}), "")
        mixed = composition_ten({"a": 3.4, "b": 3.3, "c": 3.3})
        self.assertEqual(sum(int(v) for v, _ in re.findall(r"(\d+)([^\d]+)", mixed)), 10)
        self.assertEqual(composition_ten({"a": 0, "b": 2}), "10b")
        # 树种数 1..9 时系数合计必须恒为 10（含全并列、需要扣减的极端）
        for count in range(1, 10):
            volumes = {chr(0x4E00 + index): 1 for index in range(count)}   # 汉字名，避免与系数数字混淆
            text = composition_ten(volumes)
            total = sum(int(value) for value, _ in re.findall(r"(\d+)([^\d]+)", text))
            self.assertEqual(total, 10, f"{count} 个树种 → {text}")

    def test_species_order_by_after_volume_with_fallbacks(self):
        """v1.6.3：列序按作业后蓄积降序；并列/全 0 各自回退，不按名字乱排（C23）。"""
        fixed = [{"name": name, "coefficient": None}
                 for name in ("云南松", "油杉", "其他阔叶", "栎类")]
        self.assertEqual(
            [item["name"] for item in order_species_by_after(fixed, {"云南松": 2.4, "其他阔叶": 0.3})],
            ["云南松", "其他阔叶", "油杉", "栎类"],          # 有蓄积的降序，没填的保持原序
        )
        self.assertEqual([item["name"] for item in order_species_by_after(fixed, {})],
                         [item["name"] for item in fixed])     # 全 0 且无系数 → 参数字面顺序
        composed = [{"name": "其他阔叶", "coefficient": 1},
                    {"name": "云南松", "coefficient": 9}]
        self.assertEqual([item["name"] for item in order_species_by_after(composed, {})],
                         ["云南松", "其他阔叶"])               # 全 0 但有组成系数 → 系数降序
        tied = [{"name": "油杉", "coefficient": None}, {"name": "云南松", "coefficient": None}]
        self.assertEqual([item["name"] for item in order_species_by_after(tied, {"油杉": 1, "云南松": 1})],
                         ["油杉", "云南松"])                   # 蓄积并列 → 保持原序

    def test_empty_survey_summary_has_zero_intensity(self):
        parsed = parse_workbook(SAMPLE)
        summary = calculate_summary({"trees": {}, "cut": {}}, parsed["schema"],
                                    ["云南松", "其他阔叶"])
        self.assertEqual(summary["count_intensity"], 0.0)
        self.assertEqual(summary["volume_intensity"], 0.0)
        self.assertEqual(summary["composition_after"], "")
        self.assertEqual(summary["per_mu_count_after"], 0.0)

    def test_param_sheet_drives_features_and_compression(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "参数.xlsx"
            path.write_bytes(workbook_with_params([
                ["功能", "拍照", "列表", "拍照;轨迹", "关闭轨迹", ""],
                ["压缩最长边", "1024", "数值", "1440", "", ""],
                ["压缩质量", "0.7", "数值", "0.8", "", ""],
                ["不显示列", "郁闭度", "列表", "", "", ""],
                ["水印内容", "时间;小班", "列表", "", "", ""],
            ]))
            params = parse_workbook(path)["params"]
        self.assertEqual(params["功能"], ["拍照"])
        self.assertEqual(params["压缩最长边"], 1024)
        self.assertEqual(params["压缩质量"], 0.7)
        self.assertEqual(params["不显示列"], ["郁闭度"])
        self.assertEqual(params["水印内容"], ["时间", "小班"])
        self.assertEqual(params["source_sheet"], "程序参数")

    def test_param_sheet_photo_templates_and_project_name(self):
        """v1.5：项目名称 / 说明 / 目录 / 相片文件名 四个 key 进参数表（C20）。"""
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "拍照参数.xlsx"
            path.write_bytes(workbook_with_params([
                ["项目名称", "2025年度中幼林抚育", "文本", "空", "", ""],
                ["说明", "外业现地调查", "文本", "空", "", ""],
                ["目录", "{{项目名称}}/{{小班号}}/样地{{样地号}}", "模板", "", "", ""],
                ["相片文件名", "{{项目名称}}_{{小班号}}_{{时间}}", "模板", "", "", ""],
                ["水印内容", "项目名称;小班;时间", "列表", "", "", ""],
            ]))
            params = parse_workbook(path)["params"]
        self.assertEqual(params["项目名称"], "2025年度中幼林抚育")
        self.assertEqual(params["说明"], "外业现地调查")
        self.assertEqual(params["目录"], "{{项目名称}}/{{小班号}}/样地{{样地号}}")
        self.assertEqual(params["相片文件名"], "{{项目名称}}_{{小班号}}_{{时间}}")
        self.assertEqual(params["水印内容"], ["项目名称", "小班", "时间"])
        self.assertEqual(public_params(params)["项目名称"], "2025年度中幼林抚育")

    def test_param_sheet_accepts_forest_compartment_placeholder(self):
        """v1.8.10：目录/文件名可用 {{林班号}}，水印内容可含「林班」项。"""
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "林班参数.xlsx"
            path.write_bytes(workbook_with_params([
                ["目录", "{{项目名称}}/{{乡镇}}-{{村}}-{{林班号}}-{{小班号}}", "模板", "", "", ""],
                ["相片文件名", "{{乡镇}}-{{村}}-{{林班号}}-{{小班号}}_样地{{样地号}}", "模板", "", "", ""],
                ["水印内容", "项目名称;林班;小班;时间;坐标", "列表", "", "", ""],
            ]))
            params = parse_workbook(path)["params"]
        self.assertEqual(params["目录"], "{{项目名称}}/{{乡镇}}-{{村}}-{{林班号}}-{{小班号}}")
        self.assertEqual(params["相片文件名"], "{{乡镇}}-{{村}}-{{林班号}}-{{小班号}}_样地{{样地号}}")
        self.assertEqual(params["水印内容"], ["项目名称", "林班", "小班", "时间", "坐标"])

    def test_param_sheet_rejects_bad_photo_templates(self):
        """写错的占位符/破坏相册路径的值必须当场报错，不能静默变成空字符串。"""
        cases = [
            ([["目录", "{{小班}}", "模板", "", "", ""]], "未知占位符"),
            ([["相片文件名", "{{小班号}}{{日期}}", "模板", "", "", ""]], "未知占位符"),
            ([["相片文件名", "{{小班号}}/{{样地号}}", "模板", "", "", ""]], "不能包含"),
            ([["目录", "/绝对路径", "模板", "", "", ""]], "相对路径"),
            ([["目录", "../{{小班号}}", "模板", "", "", ""]], ".."),
            ([["项目名称", "2025/中幼林", "文本", "", "", ""]], "项目名称"),
        ]
        for rows, expected in cases:
            with self.subTest(expected=expected):
                with tempfile.TemporaryDirectory() as temp:
                    path = Path(temp) / "坏拍照参数.xlsx"
                    path.write_bytes(workbook_with_params(rows))
                    with self.assertRaises(WorkbookError) as ctx:
                        parse_workbook(path)
                self.assertIn(expected, str(ctx.exception))
                self.assertIn("第2行", str(ctx.exception))

    def test_param_sheet_rejects_bad_values_with_row_number(self):
        cases = [
            ([["功能", "拍照;飞行"]], "未知取值"),
            ([["功能", "拍照；轨迹"]], "全角分隔符"),
            ([["压缩最长边", "100"]], "超出范围"),
            ([["未知键", "1"]], "未知 key"),
            ([["不显示列", "不存在的列"]], "不在基础数据表头中"),
            ([["唯一ID列", "不存在的列"]], "不在基础数据表头中"),
            ([["唯一ID列", ""]], "不能为空"),
        ]
        for rows, expected in cases:
            with self.subTest(expected=expected):
                with tempfile.TemporaryDirectory() as temp:
                    path = Path(temp) / "坏参数.xlsx"
                    path.write_bytes(workbook_with_params(rows))
                    with self.assertRaises(WorkbookError) as ctx:
                        parse_workbook(path)
                self.assertIn(expected, str(ctx.exception))
                self.assertIn("第2行", str(ctx.exception))

    def test_unique_id_column_can_be_another_header(self):
        """v1.8.8：小班号跨村重名时，参数指一列真正唯一的（调查编号）就能正常上传。"""
        blob = workbook_with_unique_column(
            param_rows=[["唯一ID列", "调查编号", "列名", "小班号", "", ""]],
            duplicate_numbers=True,
        )
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "唯一列.xlsx"
            path.write_bytes(blob)
            parsed = parse_workbook(path)
        self.assertEqual(parsed["id_column"], "调查编号")
        self.assertEqual(parsed["params"]["唯一ID列"], "调查编号")
        self.assertEqual(parsed["records"][0]["uid"], "U0001")
        # 小班号仍按原表保留（前两行故意重名），只是不再当主键
        self.assertEqual(parsed["records"][0]["fields"]["number"], "XP-01")
        self.assertEqual(parsed["records"][0]["fields"]["number"],
                         parsed["records"][1]["fields"]["number"])

    def test_duplicate_unique_id_is_rejected_on_upload(self):
        """唯一列重复必须在上传时就炸掉并带行号：否则覆盖会把两条并成一条。"""
        blob = workbook_with_unique_column(
            param_rows=[["唯一ID列", "调查编号", "列名", "小班号", "", ""]],
            duplicate_uids=True,
        )
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "重复唯一列.xlsx"
            path.write_bytes(blob)
            with self.assertRaises(WorkbookError) as ctx:
                parse_workbook(path)
        message = str(ctx.exception)
        self.assertIn("唯一ID列「调查编号」在表内重复", message)
        self.assertIn("U0001（第5、6行）", message)
        self.assertIn("程序参数", message)          # 报错要告诉人怎么改

    def test_worksheet_without_number_header_uses_unique_column(self):
        """表里没有「小班号」列时：参数指了唯一ID列才收，并由它顶替显示/导出键。"""
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "无小班号.xlsx"
            path.write_bytes(workbook_with_renamed_number("调查编号", with_param=False))
            with self.assertRaises(WorkbookError) as ctx:
                parse_workbook(path)
            self.assertIn("未找到“小班号”表头", str(ctx.exception))
            path.write_bytes(workbook_with_renamed_number("调查编号"))
            parsed = parse_workbook(path)
        self.assertEqual(parsed["id_column"], "调查编号")
        self.assertEqual(parsed["records"][0]["fields"]["number"], "XP-01")

    def test_repeated_numbers_are_rejected_without_unique_column(self):
        """没配「唯一ID列」时按小班号查重：重名表拒收，而不是悄悄并成一条。"""
        blob = workbook_with_unique_column(duplicate_numbers=True)
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "重名小班.xlsx"
            path.write_bytes(blob)
            with self.assertRaises(WorkbookError) as ctx:
                parse_workbook(path)
        self.assertIn("唯一ID列「小班号」在表内重复", str(ctx.exception))

    def test_param_sheet_fixed_survey_species_skips_composition(self):
        """v1.6：参数「调查树种」非空 → 调查页固定这几种，不再按树种组成拆分。

        现场口径：混交小班的组成写不准，外业只按四大类点数；固定树种写进配置而不是改数据，
        fields.composition 原文照旧保留，导出/列表仍可追溯。
        """
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "树种参数.xlsx"
            path.write_bytes(workbook_with_params([
                ["调查树种", "云南松  油杉  其他阔叶  栎类", "树种", "空",
                 "空格/顿号分隔", "云南松 油杉"],
            ]))
            parsed = parse_workbook(path)
        self.assertEqual(parsed["params"]["调查树种"], ["云南松", "油杉", "其他阔叶", "栎类"])
        # 组成原文仍按「系数+名称」解析（数据不变），只是调查页不用它
        self.assertEqual([item["name"] for item in parsed["records"][0]["species"]],
                         ["云南松", "其他阔叶"])
        fixed = survey_species(parsed["records"][0]["species"], parsed["params"])
        self.assertEqual([item["name"] for item in fixed], ["云南松", "油杉", "其他阔叶", "栎类"])
        self.assertTrue(all(item["coefficient"] is None for item in fixed))

    def test_fixed_survey_species_accepts_plain_separators(self):
        """非技术人员怎么写都认：顿号、逗号、分号、斜杠混用同一个结果。"""
        cases = ["云南松、油杉、其他阔叶、栎类",
                 "云南松,油杉，其他阔叶;栎类",
                 "云南松/油杉 其他阔叶|栎类"]
        for text in cases:
            with self.subTest(text=text):
                with tempfile.TemporaryDirectory() as temp:
                    path = Path(temp) / "分隔符.xlsx"
                    path.write_bytes(workbook_with_params([
                        ["调查树种", text, "树种", "", "", ""],
                    ]))
                    params = parse_workbook(path)["params"]
                self.assertEqual(params["调查树种"], ["云南松", "油杉", "其他阔叶", "栎类"])

    def test_fixed_survey_species_rejects_duplicate(self):
        """同一个树种写两遍当场拒收（与「未知树种」分开：后者 v1.8.5 起默认借其他阔叶）。"""
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "重复树种参数.xlsx"
            path.write_bytes(workbook_with_params([
                ["调查树种", "云南松 云南松", "树种", "", "", ""],
            ]))
            with self.assertRaises(WorkbookError) as ctx:
                parse_workbook(path)
        self.assertIn("树种重复", str(ctx.exception))
        self.assertIn("第2行", str(ctx.exception))

    def test_unknown_survey_species_defaults_to_broadleaf(self):
        """v1.8.5：调查树种写了样地表没有的树种、又没写「树种公式代用」→ 默认借其他阔叶。

        现场理由：混交林里总有几棵不在省级材积表，漏填那一行就整份工作簿被拒收；
        借了谁仍要留痕（borrowed_from + 默认代用树种），不是静默套用。
        """
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "默认代用.xlsx"
            path.write_bytes(workbook_with_params([
                ["调查树种", "云南松 桦木 其他阔叶", "树种", "", "", ""],
            ]))
            parsed = parse_workbook(path)
        self.assertEqual(parsed["params"]["调查树种"], ["云南松", "桦木", "其他阔叶"])
        self.assertEqual(parsed["params"]["树种公式代用"], {"桦木": "其他阔叶"})
        self.assertEqual(parsed["params"]["默认代用树种"], ["桦木"])
        borrowed = parsed["schema"]["species"]["桦木"]
        source = parsed["schema"]["species"]["其他阔叶"]
        self.assertEqual(borrowed["borrowed_from"], "其他阔叶")
        self.assertEqual((borrowed["a"], borrowed["b"], borrowed["c"]),
                         (source["a"], source["b"], source["c"]))

    def test_default_alias_keeps_explicit_choice(self):
        """显式写了代用目标就按人写的来，默认值不覆盖（木荷=栎类 仍是栎类）。"""
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "显式代用.xlsx"
            path.write_bytes(workbook_with_params([
                ["调查树种", "木荷 其他阔叶", "树种", "", "", ""],
                ["树种公式代用", "木荷=栎类", "代用", "", "", "木荷=栎类"],
            ]))
            parsed = parse_workbook(path)
        self.assertEqual(parsed["params"]["树种公式代用"], {"木荷": "栎类"})
        self.assertEqual(parsed["params"]["默认代用树种"], [])
        self.assertEqual(parsed["schema"]["species"]["木荷"]["borrowed_from"], "栎类")

    def test_default_alias_requires_broadleaf_in_sheet(self):
        """样地表里连「其他阔叶」都没有 → 仍然拒收（没有任何可借的公式，放过去会算出空材积）。"""
        wb = load_workbook(io.BytesIO(workbook_with_params([
            ["调查树种", "木荷", "树种", "", "", ""],
        ])))
        with self.assertRaises(ParamError) as ctx:
            parse_program_params(wb, ["小班号"], species_choices=["云南松"])
        self.assertIn("其他阔叶", str(ctx.exception))
        self.assertIn("第2行", str(ctx.exception))

    def test_species_alias_lets_unlisted_species_into_survey(self):
        """v1.8.2：木荷不在样地表（山茶科无省级材积式）→ 参数里写「木荷=其他阔叶」即可用。

        名字保留（报告要看到木荷），a/b/c 借其他阔叶，schema 里留 borrowed_from 供导出留痕。
        """
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "代用.xlsx"
            path.write_bytes(workbook_with_params([
                ["调查树种", "云南松 木荷 其他阔叶", "树种", "", "", ""],
                ["树种公式代用", "木荷=其他阔叶", "代用", "", "", "木荷=其他阔叶"],
            ]))
            parsed = parse_workbook(path)
        self.assertEqual(parsed["params"]["树种公式代用"], {"木荷": "其他阔叶"})
        self.assertEqual(parsed["params"]["默认代用树种"], [])   # 显式写的，不算默认
        self.assertEqual(parsed["params"]["调查树种"], ["云南松", "木荷", "其他阔叶"])
        borrowed = parsed["schema"]["species"]["木荷"]
        source = parsed["schema"]["species"]["其他阔叶"]
        self.assertEqual(borrowed["borrowed_from"], "其他阔叶")
        self.assertEqual((borrowed["a"], borrowed["b"], borrowed["c"]),
                         (source["a"], source["b"], source["c"]))
        # 调查页固定树种里能出现木荷（survey_species 直接用参数，不再受 schema 限制）
        fixed = survey_species(parsed["records"][0]["species"], parsed["params"])
        self.assertIn("木荷", [item["name"] for item in fixed])

    def test_species_alias_shares_formula_with_target(self):
        """同径阶同株数，木荷蓄积必须与其他阔叶完全一致——代用就是同一套 a/b/c。"""
        survey = {"trees": {"木荷": {"12": {"height": 10, "count": 2}},
                            "其他阔叶": {"12": {"height": 10, "count": 2}}},
                  "cut": {}}
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "代用口径.xlsx"
            path.write_bytes(workbook_with_params([
                ["树种公式代用", "木荷=其他阔叶", "代用", "", "", ""],
            ]))
            schema = parse_workbook(path)["schema"]
        summary = calculate_summary(survey, schema, ["木荷", "其他阔叶"])
        self.assertEqual(summary["species"]["木荷"]["volume"],
                         summary["species"]["其他阔叶"]["volume"])

    def test_species_alias_rejects_bad_config(self):
        """代用写错要当场拒收：目标不存在、左值本来有公式、自己代用自己、缺 =。"""
        cases = [
            ("木荷=华山松", "代用目标"),
            ("云南松=其他阔叶", "已有材积公式"),
            ("木荷=木荷", "不能用自己代用"),
            ("木荷其他阔叶", "不是「树种=公式树种」"),
            ("木荷=其他阔叶 木荷=栎类", "树种重复"),
        ]
        for text, expected in cases:
            with self.subTest(text=text):
                with tempfile.TemporaryDirectory() as temp:
                    path = Path(temp) / "坏代用.xlsx"
                    path.write_bytes(workbook_with_params([
                        ["树种公式代用", text, "代用", "", "", ""],
                    ]))
                    with self.assertRaises(WorkbookError) as ctx:
                        parse_workbook(path)
                self.assertIn(expected, str(ctx.exception))
                self.assertIn("第2行", str(ctx.exception))

    def test_species_alias_is_printed_in_export(self):
        """导出表必须写明借了谁的公式，否则审核查不到木荷的省级材积式。"""
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "代用导出.xlsx"
            path.write_bytes(workbook_with_params([
                ["树种公式代用", "木荷=其他阔叶", "代用", "", "", ""],
            ]))
            parsed = parse_workbook(path)
        sub = {
            "fields": parsed["records"][0]["fields"],
            "species": [{"name": "木荷"}, {"name": "其他阔叶"}],
            "plot_no": "1",
            "survey": {"trees": {"木荷": {"12": {"height": 10, "count": 2}}}, "cut": {}},
            "track": [], "photo_count": 0, "source_row": 3,
        }
        buffer, _ = build_project_workbook("代用.xlsx", parsed["schema"], [sub])
        sheet = load_workbook(io.BytesIO(buffer.getvalue())).worksheets[0]
        rows = [[cell.value for cell in row] for row in sheet.iter_rows(max_col=3)]
        notes = [row for row in rows if row[0] == "材积公式代用"]
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0][1], "木荷→其他阔叶")

    def test_track_interval_is_ignored_while_track_is_off(self):
        """不开轨迹时「轨迹采样间隔」不生效：填 0 不能拖垮整份工作簿。

        真实总表（tpl/中幼林抚育…总表.xlsx）就用 0 表示「不要轨迹」，
        历史上因此整份上传被拒（ParamError 越界），这里锁住该口径。
        """
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "关闭轨迹.xlsx"
            path.write_bytes(workbook_with_params([
                ["功能", "拍照", "列表", "拍照;轨迹", "只拍照", ""],
                ["轨迹采样间隔", "0", "数值", "5", "不开轨迹时填 0", ""],
            ]))
            params = parse_workbook(path)["params"]
        self.assertEqual(params["功能"], ["拍照"])
        self.assertEqual(params["轨迹采样间隔"], 5)          # 回落默认值，不采用非法的 0
        self.assertFalse(public_params(params)["has_track"])

    def test_track_interval_still_validated_when_track_is_on(self):
        """开了轨迹就必须是 1-60；错误在这时才暴露，不被静默吃掉（C17 单开关）。"""
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "开轨迹但间隔非法.xlsx"
            path.write_bytes(workbook_with_params([
                ["功能", "拍照;轨迹", "列表", "拍照", "打开轨迹", ""],
                ["轨迹采样间隔", "0", "数值", "5", "", ""],
            ]))
            with self.assertRaises(WorkbookError) as ctx:
                parse_workbook(path)
        self.assertIn("轨迹采样间隔", str(ctx.exception))
        self.assertIn("超出范围", str(ctx.exception))

    def test_haversine_is_safe_at_antipodal_points(self):
        """v1.8：对跖点 1-value 可能被浮点推成负数，sqrt 抛 ValueError → 保存轨迹 500。

        公式取值域本来就是 [0,1]，夹住后正常点位的距离不变，极端点位也不再炸。
        """
        points = [
            {"lat": 0.0, "lng": 0.0, "timestamp": 0},
            {"lat": 0.0, "lng": 180.0, "timestamp": 1},
        ]
        distance = haversine_distance(points)
        self.assertAlmostEqual(distance, math.pi * 6371000, delta=1.0)


class ApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        forest_db = root / "forest_web.db"
        make_forest_db(forest_db, [
            (1, "admin", "管理员甲", 1, 1, None),
            (2, "worker", "调查员", 0, 1, None),
            (3, "admin2", "管理员乙", 1, 1, None),
            (4, "expired", "过期账号", 1, 1, "2020-01-01"),
            (5, "disabled", "停用账号", 1, 0, None),
        ])
        self.app = create_app(test_config={
            "TESTING": True,
            "DATABASE": str(root / "test.sqlite3"),
            "UPLOAD_DIR": str(root / "uploads"),
            "PHOTO_DIR": str(root / "photos"),
            "BACKUP_DIR": str(root / "backups"),
            "SECRET_KEY": "test-secret",
            "FOREST_DB": str(forest_db),
            "LOCAL_DEV_USER": "",
        })
        self.client = self.app.test_client()
        self.login(1)
        self.project = self.upload(SAMPLE.name, SAMPLE.read_bytes())

    def tearDown(self):
        self.temp.cleanup()

    def login(self, user_id):
        """模拟 forest-data 登录成功后写入的 session（本应用只读不改）。"""
        with self.client.session_transaction() as session:
            session["user_id"] = user_id

    def logout(self):
        with self.client.session_transaction() as session:
            session.clear()

    def upload(self, filename, blob):
        response = self.client.post("/admin/api/projects", data={
            "file": (io.BytesIO(blob), filename),
        }, content_type="multipart/form-data")
        self.assertEqual(response.status_code, 201, response.get_json())
        return response.get_json()["project"]

    def first_sub(self):
        project = self.client.get(f"/api/projects/{self.project['id']}").get_json()
        return project["subcompartments"][0]["id"]

    # ── 鉴权（账号在 forest-data）────────────────────────────
    def test_anonymous_is_sent_to_unified_login(self):
        self.logout()
        response = self.client.get("/api/projects")
        self.assertEqual(response.status_code, 401)
        self.assertIn("/forest/login", response.get_json()["login_url"])
        page = self.client.get("/")
        self.assertEqual(page.status_code, 302)
        self.assertIn("/forest/login?next=/", page.headers["Location"])

    def test_me_exposes_login_and_logout_url(self):
        me = self.client.get("/api/me").get_json()
        self.assertEqual(me["user"], "admin")
        self.assertEqual(me["role"], "admin")
        self.assertIn("/forest/login", me["login_url"])
        self.assertEqual(me["logout_url"], "/forest/logout")

    def test_disabled_and_expired_accounts_are_rejected(self):
        self.logout()
        for user_id in (4, 5):
            with self.subTest(user_id=user_id):
                self.login(user_id)
                self.assertEqual(self.client.get("/api/projects").status_code, 401)
        # 不存在的 user_id 同样拒绝（账号被删）
        self.login(999)
        self.assertEqual(self.client.get("/api/projects").status_code, 401)

    def test_plain_user_cannot_enter_admin(self):
        self.logout()
        self.login(2)
        self.assertEqual(self.client.get("/admin/api/projects").status_code, 403)
        self.assertEqual(self.client.get("/admin/").status_code, 302)
        # 调查接口仍然可用
        self.assertEqual(self.client.get("/api/projects").status_code, 200)

    def test_admin_role_comes_from_forest_users_table(self):
        self.logout()
        self.login(3)
        response = self.client.get("/admin/api/projects")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.get_json()["projects"][0]["can_overwrite"])

    def test_admin_can_overwrite_other_uploader(self):
        self.logout()
        self.login(3)
        response = self.client.post(
            f"/admin/api/projects/{self.project['id']}/update?dry=1",
            data={"file": (io.BytesIO(SAMPLE.read_bytes()), SAMPLE.name)},
            content_type="multipart/form-data",
        )
        self.assertEqual(response.status_code, 200, response.get_json())
        self.assertEqual(response.get_json()["preview"]["matched"], 684)

    # ── 数据 ────────────────────────────────────────────────
    def test_upload_is_moved_to_admin(self):
        response = self.client.post("/api/projects", data={
            "file": (io.BytesIO(SAMPLE.read_bytes()), SAMPLE.name),
        }, content_type="multipart/form-data")
        self.assertEqual(response.status_code, 403)
        self.assertIn("/admin/", response.get_json()["error"])

    # ── 软删除（C25）────────────────────────────────────────
    def test_archive_hides_project_but_keeps_data_and_restores(self):
        """上传错文件：隐藏后 App 列表/详情/导出/小班页都当不存在，后台仍可恢复。"""
        project = self.project
        sub_id = self.first_sub()
        archive_url = f"/admin/api/projects/{project['id']}/archive"

        # 与覆盖同一条确认口径：文件名必须一字不差
        response = self.client.post(archive_url, data={"confirm": "另一个文件.xlsx"})
        self.assertEqual(response.status_code, 400)
        self.assertIn("确认名称不一致", response.get_json()["error"])

        response = self.client.post(archive_url, data={"confirm": project["filename"]})
        self.assertEqual(response.status_code, 200, response.get_json())
        self.assertEqual(response.get_json()["project"]["is_active"], 0)

        ids = [item["id"] for item in self.client.get("/api/projects").get_json()["projects"]]
        self.assertNotIn(project["id"], ids)
        self.assertEqual(self.client.get(f"/api/projects/{project['id']}").status_code, 400)
        self.assertEqual(
            self.client.get(f"/api/projects/{project['id']}/export.xlsx").status_code, 400)
        self.assertEqual(self.client.get(f"/api/subcompartments/{sub_id}").status_code, 400)

        # 数据没有删：后台仍列出来（供恢复与下载源文件）
        rows = self.client.get("/admin/api/projects").get_json()["projects"]
        archived = [row for row in rows if row["id"] == project["id"]]
        self.assertEqual(len(archived), 1)
        self.assertEqual(archived[0]["is_active"], 0)
        source = self.client.get(f"/admin/api/projects/{project['id']}/source")
        self.assertEqual(source.status_code, 200)

        response = self.client.post(f"/admin/api/projects/{project['id']}/restore")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["project"]["is_active"], 1)
        restored = self.client.get(f"/api/projects/{project['id']}")
        self.assertEqual(restored.status_code, 200)
        self.assertEqual(restored.get_json()["subcompartment_count"], project["subcompartment_count"])

    def test_archive_requires_admin(self):
        self.logout()
        self.login(2)
        response = self.client.post(
            f"/admin/api/projects/{self.project['id']}/archive",
            data={"confirm": self.project["filename"]},
        )
        self.assertEqual(response.status_code, 403)

    def test_legacy_login_endpoints_stay_json(self):
        """旧 WebView 缓存的 app.js 还会打这两个接口：必须回 JSON，不能回 404 HTML。"""
        response = self.client.post("/api/login", json={"username": "a", "password": "b"})
        self.assertEqual(response.status_code, 410)
        self.assertTrue(response.is_json)
        self.assertIn("/forest/login", response.get_json()["login_url"])
        users = self.client.get("/admin/api/users")
        self.assertEqual(users.status_code, 410)
        self.assertTrue(users.is_json)

    def test_export_requires_login_and_returns_one_sheet_per_plot(self):
        url = f"/api/projects/{self.project['id']}/export.xlsx"
        self.logout()
        self.assertEqual(self.client.get(url).status_code, 401)
        self.login(1)
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertIn("spreadsheetml", response.headers["Content-Type"])
        self.assertIn(".xlsx", response.headers["Content-Disposition"])
        wb = load_workbook(io.BytesIO(response.data))
        self.assertEqual(len(wb.sheetnames), 684)      # 每个小班默认一块样地 → 684 张 sheet
        self.assertEqual(wb.sheetnames[0], "平甸乡-弥勒村-XP-01-1")  # 乡镇-村-林班号-小班号-样地号
        response.close()

    def test_project_uses_original_filename(self):
        response = self.client.get("/api/projects")
        self.assertEqual(response.get_json()["projects"][0]["filename"], SAMPLE.name)
        self.assertEqual(self.project["subcompartment_count"], 684)
        self.assertEqual(self.project["uploader"], "admin")

    def test_subcompartment_detail_uses_species_composition(self):
        project = self.client.get(f"/api/projects/{self.project['id']}").get_json()
        first = project["subcompartments"][0]
        detail = self.client.get(f"/api/subcompartments/{first['id']}").get_json()
        self.assertEqual(detail["fields"]["number"], "XP-01")
        self.assertEqual([item["name"] for item in detail["species"]], ["云南松", "其他阔叶"])
        self.assertEqual(detail["schema"]["diameters"][0], 6)
        self.assertTrue(detail["params"]["has_photo"])
        self.assertFalse(detail["params"]["has_track"])     # 默认不带轨迹

    def test_fixed_species_param_drives_survey_table(self):
        """v1.7：参数固定 4 个树种 → 调查页只显示 3 个槽位（其余下拉可选），详情/保存/导出同口径。"""
        project = self.upload("固定树种.xlsx", workbook_with_params([
            ["调查树种", "云南松 油杉 其他阔叶 栎类", "树种", "", "四大类", ""],
        ]))
        detail = self.client.get(f"/api/projects/{project['id']}").get_json()
        sub_id = detail["subcompartments"][0]["id"]
        sub = self.client.get(f"/api/subcompartments/{sub_id}").get_json()
        self.assertEqual(len(sub["slots"]), 3)
        self.assertEqual(sub["slot_candidates"], ["云南松", "油杉", "其他阔叶", "栎类"])
        # 4 个候选 → 先按本班组成「9云南松1其他阔叶」占前两槽，参数里多出来的油杉补第 3 槽
        self.assertEqual(sub["slots"], ["云南松", "其他阔叶", "油杉"])
        self.assertEqual([item["name"] for item in sub["species"]], sub["slots"])
        self.assertIsNone(sub["species"][0]["coefficient"])

        response = self.client.put(f"/api/subcompartments/{sub_id}/survey", json={
            "trees": {"云南松": {"6": {"height": 8, "count": 1}},
                      "油杉": {"6": {"height": 9, "count": 2}}},
            "cut": {},
        })
        self.assertEqual(response.status_code, 200, response.get_json())
        summary = response.get_json()["summary"]
        self.assertEqual(set(summary["species"]), {"云南松", "油杉", "其他阔叶"})
        self.assertNotIn("栎类", summary["species"])      # 第 4 个树种在槽位外，不进汇总

        export = self.client.get(f"/api/projects/{project['id']}/export.xlsx")
        self.assertEqual(export.status_code, 200)
        wb = load_workbook(io.BytesIO(export.data))
        values = {cell.value for row in wb.worksheets[0].iter_rows() for cell in row}
        self.assertIn("油杉", values)
        self.assertIn("云南松", values)

    def test_old_survey_survives_switch_to_fixed_species(self):
        """v1.6.1：先按树种组成填过，再覆盖成「调查树种」固定 4 种，页面不能崩、旧数不能丢。

        线上现象：覆盖后详情里树种列变成 4 种，但 plots.survey_json 仍是旧的两树种结构，
        前端 recalculateSurvey 读 trees['油杉']['6'] → TypeError: reading '6'。
        修法：读取时投影成当前树种的完整骨架（缺失补 0），DB 原文不动。
        """
        sub_id = self.first_sub()
        response = self.client.put(f"/api/subcompartments/{sub_id}/survey", json={
            "trees": {"云南松": {"6": {"height": 8, "count": 2}},
                      "其他阔叶": {"6": {"height": 8, "count": 1}}},
            "cut": {},
        })
        self.assertEqual(response.status_code, 200)

        blob = workbook_with_params([
            ["调查树种", "云南松 油杉 其他阔叶 栎类", "树种", "", "", ""],
        ], name=SAMPLE.name)
        response = self.client.post(
            f"/admin/api/projects/{self.project['id']}/update",
            data={"file": (io.BytesIO(blob), SAMPLE.name), "confirm": SAMPLE.name},
            content_type="multipart/form-data",
        )
        self.assertEqual(response.status_code, 200, response.get_json())

        detail = self.client.get(f"/api/subcompartments/{sub_id}").get_json()
        # v1.7：只显示 3 个槽位（云南松 2 株 > 其他阔叶 1 株 > 未填的油杉，按原序）
        self.assertEqual(detail["slots"], ["云南松", "其他阔叶", "油杉"])
        self.assertEqual([item["name"] for item in detail["species"]],
                         ["云南松", "其他阔叶", "油杉"])
        plot = detail["plots"][0]
        trees = plot["survey"]["trees"]
        # 槽位外被挤掉的栎类数据仍保留（换槽位能找回），每个树种都要有完整胸径骨架
        self.assertEqual(set(trees), {"云南松", "油杉", "其他阔叶", "栎类"})
        self.assertEqual(set(trees["油杉"]), {str(dbh) for dbh in detail["schema"]["diameters"]})
        # 旧数据必须原样保留，不能被补骨架冲掉
        self.assertEqual(trees["云南松"]["6"], {"height": 8, "count": 2})
        self.assertEqual(trees["其他阔叶"]["6"], {"height": 8, "count": 1})
        self.assertEqual(trees["油杉"]["6"], {"height": None, "count": 0})
        self.assertTrue(plot["has_survey"])
        self.assertEqual(plot["summary"]["plot_count"], 3)
        # 新结构回存不报错，且槽位外的树种不被裁掉（换槽位还能找回）
        response = self.client.put(f"/api/subcompartments/{sub_id}/survey",
                                   json={"trees": trees, "cut": plot["survey"]["cut"]})
        self.assertEqual(response.status_code, 200, response.get_json())
        self.assertEqual(response.get_json()["summary"]["plot_count"], 3)
        self.assertEqual(set(response.get_json()["survey"]["trees"]),
                         {"云南松", "油杉", "其他阔叶", "栎类"})

    def test_old_survey_survives_composition_change(self):
        """线上真实路径：工作簿没有参数表，只是覆盖后某小班的「树种组成」多了树种。

        组成一变，species_json 就多一列，而旧 survey_json 里没有这个树种的键，
        前端按新列取 trees['油杉']['6'] 依旧会崩 —— 与「调查树种」同一根因，一并守住。
        """
        sub_id = self.first_sub()
        response = self.client.put(f"/api/subcompartments/{sub_id}/survey", json={
            "trees": {"云南松": {"6": {"height": 8, "count": 2}},
                      "其他阔叶": {"6": {"height": 8, "count": 1}}},
            "cut": {},
        })
        self.assertEqual(response.status_code, 200)

        blob = workbook_with_composition("5云南松5油杉", name=SAMPLE.name)
        response = self.client.post(
            f"/admin/api/projects/{self.project['id']}/update",
            data={"file": (io.BytesIO(blob), SAMPLE.name), "confirm": SAMPLE.name},
            content_type="multipart/form-data",
        )
        self.assertEqual(response.status_code, 200, response.get_json())

        detail = self.client.get(f"/api/subcompartments/{sub_id}").get_json()
        # v1.7.1：组成改成「5云南松5油杉」后，旧数据里的「其他阔叶」不再被静默隐藏——
        # 它作为第 3 列保留（不丢数据），要移走就手动换槽位
        self.assertEqual([item["name"] for item in detail["species"]],
                         ["云南松", "其他阔叶", "油杉"])
        plot = detail["plots"][0]
        trees = plot["survey"]["trees"]
        self.assertIn("6", trees["油杉"])                    # 新列有骨架，不再是 undefined
        self.assertEqual(trees["油杉"]["6"], {"height": None, "count": 0})
        self.assertEqual(trees["云南松"]["6"], {"height": 8, "count": 2})
        self.assertEqual(trees["其他阔叶"]["6"], {"height": 8, "count": 1})
        self.assertTrue(plot["has_survey"])
        self.assertEqual(plot["summary"]["plot_count"], 3)

    def test_survey_slots_freeze_and_switch(self):
        """v1.7：树种槽位首次打开即固化，录入不再重排；下拉换槽位才改列序（C23 修订）。

        旧 v1.6.3 的「每次打开按作业后蓄积重排」已取消——录入中列会跳，外业找不到列。
        """
        project = self.upload("列序.xlsx", workbook_with_params([
            ["调查树种", "其他阔叶 云南松", "树种", "", "顺序故意与蓄积相反", ""],
        ]))
        sub_id = self.client.get(
            f"/api/projects/{project['id']}").get_json()["subcompartments"][0]["id"]
        detail = self.client.get(f"/api/subcompartments/{sub_id}").get_json()
        # 2 个候选 → 第 3 槽为空；顺序按本班组成「9云南松1其他阔叶」，不是参数里反着写的顺序
        self.assertEqual(detail["slots"], ["云南松", "其他阔叶", None])
        self.assertEqual([item["name"] for item in detail["species"]], ["云南松", "其他阔叶"])

        response = self.client.put(f"/api/subcompartments/{sub_id}/survey", json={
            "trees": {"云南松": {"18": {"height": 13, "count": 4}},
                      "其他阔叶": {"6": {"height": 7, "count": 1}}},
            "cut": {},
        })
        self.assertEqual(response.status_code, 200, response.get_json())
        detail = self.client.get(f"/api/subcompartments/{sub_id}").get_json()
        # 槽位已固化 → 列序不动（这正是要的：录入中不跳）
        self.assertEqual(detail["slots"], ["云南松", "其他阔叶", None])

        # 下拉换槽位：把其他阔叶换到第一槽
        response = self.client.put(f"/api/subcompartments/{sub_id}/slots",
                                   json={"slots": ["其他阔叶", "云南松", None]})
        self.assertEqual(response.status_code, 200, response.get_json())
        data = response.get_json()
        self.assertEqual(data["slots"], ["其他阔叶", "云南松", None])
        self.assertEqual([item["name"] for item in data["species"]], ["其他阔叶", "云南松"])
        # 数据跟着树种走，没有串列
        self.assertEqual(data["plots"][0]["summary"]["species"]["云南松"]["count"], 4)

    def test_default_slots_follow_composition_not_param_order(self):
        """v1.7：默认槽位先按本小班「树种组成」排，参数里多出来的树种才按原序补位。

        反例（v1.7 开发时踩到）：参数写「云南松 油杉 其他阔叶 栎类」，小班组成是
        「9云南松1其他阔叶」，若直接按参数顺序取前 3，会把本班没有的油杉塞进槽位、
        把真实存在的其他阔叶挤出第 3 位以后。
        """
        project = self.upload("组成优先.xlsx", workbook_with_params([
            ["调查树种", "云南松 油杉 其他阔叶 栎类", "树种", "", "", ""],
        ]))
        sub_id = self.client.get(
            f"/api/projects/{project['id']}").get_json()["subcompartments"][0]["id"]
        detail = self.client.get(f"/api/subcompartments/{sub_id}").get_json()
        self.assertEqual(detail["fields"]["composition"], "9云南松1其他阔叶")
        self.assertEqual(detail["slots"], ["云南松", "其他阔叶", "油杉"])

    def test_slots_expand_to_keep_all_filled_species(self):
        """v1.7.1：v1.6 时代填了 4 个树种的样地，打开时自动扩到 4 槽，汇总与历史一致。

        反例：硬砍成 3 列会让第 4 个树种（实测最多 46 株）从样地株数/蓄积里消失，
        已上报的数据凭空变小。
        """
        project = self.upload("四树种旧数据.xlsx", workbook_with_params([
            ["调查树种", "云南松 油杉 其他阔叶 栎类", "树种", "", "", ""],
        ]))
        sub_id = self.client.get(
            f"/api/projects/{project['id']}").get_json()["subcompartments"][0]["id"]
        # 不先 GET：模拟 v1.6 时代已填 4 个树种、slots_json 仍为空的老样地
        response = self.client.put(f"/api/subcompartments/{sub_id}/survey", json={
            "trees": {"云南松": {"6": {"height": 8, "count": 2}},
                      "油杉": {"6": {"height": 9, "count": 2}},
                      "其他阔叶": {"6": {"height": 8, "count": 2}},
                      "栎类": {"6": {"height": 8, "count": 2}}},
            "cut": {},
        })
        self.assertEqual(response.status_code, 200, response.get_json())
        detail = self.client.get(f"/api/subcompartments/{sub_id}").get_json()
        self.assertEqual(len(detail["slots"]), 4)
        self.assertEqual(set(detail["slots"]), {"云南松", "油杉", "其他阔叶", "栎类"})
        # 4 个树种的 8 株全部计入，一个不少
        self.assertEqual(detail["plots"][0]["summary"]["plot_count"], 8)
        self.assertEqual(len(detail["species"]), 4)

    def test_slot_api_validates_choice(self):
        """v1.7：槽位只能是本小班调查树种、不能重复、至少 3 项。"""
        sub_id = self.first_sub()          # XP-01 组成 9云南松1其他阔叶 → 候选 2 个
        cases = [
            (["云南松", "栎类", None], "不在本小班的调查树种里"),
            (["云南松", "云南松", None], "不能占两个槽位"),
            (["云南松"], "槽位至少 3 项"),
        ]
        for slots, expected in cases:
            with self.subTest(expected=expected):
                response = self.client.put(f"/api/subcompartments/{sub_id}/slots",
                                           json={"slots": slots})
                self.assertEqual(response.status_code, 400)
                self.assertIn(expected, response.get_json()["error"])

    def test_switched_out_species_data_is_kept(self):
        """v1.7：换出槽位 ≠ 删数据；换回来数据还在（只影响显示与汇总）。"""
        project = self.upload("换槽保留.xlsx", workbook_with_params([
            ["调查树种", "云南松 其他阔叶", "树种", "", "", ""],
        ]))
        sub_id = self.client.get(
            f"/api/projects/{project['id']}").get_json()["subcompartments"][0]["id"]
        self.client.get(f"/api/subcompartments/{sub_id}").get_json()     # 固化槽位
        self.client.put(f"/api/subcompartments/{sub_id}/survey", json={
            "trees": {"云南松": {"6": {"height": 8, "count": 3}},
                      "其他阔叶": {"6": {"height": 8, "count": 2}}},
            "cut": {},
        })
        # 把云南松换成空槽
        response = self.client.put(f"/api/subcompartments/{sub_id}/slots",
                                   json={"slots": [None, "其他阔叶", None]})
        self.assertEqual(response.status_code, 200, response.get_json())
        data = response.get_json()
        self.assertEqual([item["name"] for item in data["species"]], ["其他阔叶"])
        self.assertEqual(data["plots"][0]["summary"]["plot_count"], 2)   # 只算槽位树种
        self.assertEqual(data["plots"][0]["survey"]["trees"]["云南松"]["6"]["count"], 3)

        # 换回云南松 → 数据仍在
        response = self.client.put(f"/api/subcompartments/{sub_id}/slots",
                                   json={"slots": ["云南松", "其他阔叶", None]})
        data = response.get_json()
        self.assertEqual(data["plots"][0]["summary"]["plot_count"], 5)

    def test_survey_autosave_calculates_and_rejects_invalid_counts(self):
        sub_id = self.first_sub()
        payload = {
            "trees": {
                "云南松": {"6": {"height": 8, "count": 2}},
                "其他阔叶": {"6": {"height": 8, "count": 2}},
            },
            "cut": {"6": 2},
        }
        response = self.client.put(f"/api/subcompartments/{sub_id}/survey", json=payload)
        self.assertEqual(response.status_code, 200)
        # v1.8.6：样地蓄积是伐前（活立木 0.05 + 采样地材积口径的采伐蓄积）
        self.assertEqual(response.get_json()["summary"]["total_volume"], 0.075)
        saved = self.client.get(f"/api/subcompartments/{sub_id}").get_json()
        self.assertEqual(len(saved["plots"]), 1)                 # 上传即自带一块样地
        self.assertEqual(saved["plots"][0]["plot_no"], "1")      # 默认样地号 1
        self.assertEqual(saved["plots"][0]["summary"]["plot_count"], 6)
        self.assertTrue(saved["plots"][0]["has_survey"])
        payload["trees"]["云南松"]["6"]["count"] = 1.5
        response = self.client.put(f"/api/subcompartments/{sub_id}/survey", json=payload)
        self.assertEqual(response.status_code, 400)
        self.assertIn("必须是整数", response.get_json()["error"])

    def test_track_save_and_gpx_export(self):
        # 轨迹是可选功能：显式在参数 sheet 里打开，才允许记录与导出
        project = self.upload("含轨迹.xlsx", workbook_with_params([
            ["功能", "拍照;轨迹", "列表", "拍照", "打开轨迹", ""],
        ]))
        detail = self.client.get(f"/api/projects/{project['id']}").get_json()
        self.assertTrue(detail["params"]["has_track"])
        sub_id = detail["subcompartments"][0]["id"]
        points = [
            {"lat": 24.1, "lng": 102.1, "timestamp": 1700000000000, "accuracy": 5},
            {"lat": 24.1001, "lng": 102.1001, "timestamp": 1700000001000, "accuracy": 4},
        ]
        response = self.client.put(f"/api/subcompartments/{sub_id}/track", json={"points": points})
        self.assertEqual(response.status_code, 200)
        self.assertGreater(response.get_json()["distance"], 10)
        gpx = self.client.get(f"/api/subcompartments/{sub_id}/track.gpx")
        self.assertEqual(gpx.status_code, 200)
        self.assertIn(b'<name>', gpx.data)
        self.assertIn(b'XP-01', gpx.data)

    def test_track_is_rejected_when_param_disables_it(self):
        response = self.client.put(f"/api/subcompartments/{self.first_sub()}/track",
                                   json={"points": []})
        self.assertEqual(response.status_code, 400)
        self.assertIn("轨迹", response.get_json()["error"])

    def test_rejects_unknown_species(self):
        sub_id = self.first_sub()
        response = self.client.put(f"/api/subcompartments/{sub_id}/survey", json={
            "trees": {"不存在树种": {}}, "cut": {},
        })
        self.assertEqual(response.status_code, 400)

    def test_height_allows_at_most_one_decimal(self):
        """v1.9.3：调查页树高最多 1 位小数——3.5 可存，3.55 服务端拒收（不静默改值）。"""
        sub_id = self.first_sub()
        plot_id = self.client.get(f"/api/subcompartments/{sub_id}").get_json()["plots"][0]["id"]
        url = f"/api/subcompartments/{sub_id}/plots/{plot_id}/survey"
        bad = self.client.put(url, json={
            "trees": {"云南松": {"6": {"height": 3.55, "count": 1}}}, "cut": {},
        })
        self.assertEqual(bad.status_code, 400)
        self.assertIn("1 位小数", bad.get_json()["error"])
        good = self.client.put(url, json={
            "trees": {"云南松": {"6": {"height": 3.5, "count": 1}}}, "cut": {},
        })
        self.assertEqual(good.status_code, 200)
        self.assertEqual(good.get_json()["survey"]["trees"]["云南松"]["6"]["height"], 3.5)

    # ── 覆盖更新 ────────────────────────────────────────────
    def test_update_keeps_survey_and_requires_name_confirm(self):
        sub_id = self.first_sub()
        detail = self.client.get(f"/api/subcompartments/{sub_id}").get_json()
        plot_id = detail["plots"][0]["id"]
        # 样地号改成 7：v1.4 起号在样地行上，走 PATCH，不再塞在调查数据里
        renamed = self.client.patch(f"/api/subcompartments/{sub_id}/plots/{plot_id}",
                                    json={"plot_no": "7"})
        self.assertEqual(renamed.status_code, 200)
        self.assertEqual(renamed.get_json()["plot"]["plot_no"], "7")
        payload = {
            "trees": {"云南松": {"6": {"height": 9, "count": 3}}, "其他阔叶": {}},
            "cut": {"6": 1},
        }
        self.assertEqual(self.client.put(
            f"/api/subcompartments/{sub_id}/survey", json=payload).status_code, 200)

        preview = self.client.post(
            f"/admin/api/projects/{self.project['id']}/update?dry=1",
            data={"file": (io.BytesIO(SAMPLE.read_bytes()), SAMPLE.name)},
            content_type="multipart/form-data",
        ).get_json()["preview"]
        self.assertEqual(preview["matched"], 684)
        self.assertEqual(preview["added"], 0)

        wrong = self.client.post(
            f"/admin/api/projects/{self.project['id']}/update",
            data={"file": (io.BytesIO(SAMPLE.read_bytes()), SAMPLE.name), "confirm": "错的.xlsx"},
            content_type="multipart/form-data",
        )
        self.assertEqual(wrong.status_code, 400)
        self.assertIn("确认名称不一致", wrong.get_json()["error"])

        done = self.client.post(
            f"/admin/api/projects/{self.project['id']}/update",
            data={"file": (io.BytesIO(SAMPLE.read_bytes()), SAMPLE.name), "confirm": SAMPLE.name},
            content_type="multipart/form-data",
        )
        self.assertEqual(done.status_code, 200)
        self.assertTrue(done.get_json()["backup"].endswith(".json"))
        after = self.client.get(f"/api/subcompartments/{sub_id}").get_json()
        self.assertEqual(after["plots"][0]["plot_no"], "7")   # 覆盖前改的样地号被保住
        self.assertEqual(after["plots"][0]["survey"]["trees"]["云南松"]["6"]["count"], 3)

    def test_update_merges_by_configured_unique_column(self):
        """v1.8.8：小班号重名的总表按「唯一ID列」=调查编号对齐，仍能匹配到 684 个小班。"""
        blob = workbook_with_unique_column(
            param_rows=[["唯一ID列", "调查编号", "列名", "小班号", "", ""]],
            duplicate_numbers=True, name="唯一列.xlsx",
        )
        project = self.upload("唯一列.xlsx", blob)
        self.assertEqual(project["params"]["唯一ID列"], "调查编号")
        preview = self.client.post(
            f"/admin/api/projects/{project['id']}/update?dry=1",
            data={"file": (io.BytesIO(blob), "唯一列.xlsx")},
            content_type="multipart/form-data",
        ).get_json()["preview"]
        self.assertEqual(preview["id_column"], "调查编号")
        self.assertEqual(preview["matched"], 684)
        self.assertEqual(preview["added"], 0)
        # 换列不留痕就会让人以为「匹配 0」，所以新增示例要用唯一列的值
        self.assertEqual(preview["kept_numbers"], [])

    def test_uid_is_exposed_for_list_and_detail(self):
        """v1.8.9：列表行带 uid（=「唯一ID列」原文），详情页标题也用它；小班号本身不动。

        列表首列由前端按 uid 排在最前，后端只保证「取谁、取不到退什么」这两个口径。
        """
        blob = workbook_with_unique_column(
            param_rows=[["唯一ID列", "调查编号", "列名", "小班号", "", ""]],
            duplicate_numbers=True, name="唯一列.xlsx",
        )
        project = self.upload("唯一列.xlsx", blob)
        rows = self.client.get(f"/api/projects/{project['id']}").get_json()["subcompartments"]
        self.assertEqual(rows[0]["uid"], "U0001")
        self.assertEqual(rows[1]["uid"], "U0002")
        # 小班号是真重名的那一对，uid 仍然各不相同 —— 这就是列表首列要显示 uid 的原因
        self.assertEqual(rows[0]["fields"]["number"], rows[1]["fields"]["number"])
        self.assertNotEqual(rows[0]["uid"], rows[1]["uid"])

        detail = self.client.get(f"/api/subcompartments/{rows[0]['id']}").get_json()
        self.assertEqual(detail["uid"], "U0001")
        self.assertEqual(detail["data"]["调查编号"], "U0001")
        self.assertEqual(detail["fields"]["number"], rows[0]["fields"]["number"])

        # 没配「唯一ID列」的老项目：uid 退到小班号，界面与 v1.8.8 一致
        old = self.client.get(f"/api/projects/{self.project['id']}").get_json()["subcompartments"]
        self.assertEqual(old[0]["uid"], str(old[0]["fields"]["number"]))

    def test_weixin_template_uploads_and_exposes_forest_compartment(self):
        """v1.8.10：威信上线版模板（142 小班 / FID 主键 / {{林班号}} / 水印林班）可上传。"""
        project = self.upload(WEIXIN.name, WEIXIN.read_bytes())
        rows = self.client.get(f"/api/projects/{project['id']}").get_json()["subcompartments"]
        self.assertEqual(len(rows), 142)
        self.assertEqual(rows[0]["uid"], "1")
        detail = self.client.get(f"/api/subcompartments/{rows[0]['id']}").get_json()
        self.assertEqual(detail["fields"]["compartment"], 22)
        self.assertEqual(detail["params"]["水印内容"], ["项目名称", "林班", "小班", "时间", "坐标"])
        self.assertEqual(detail["params"]["目录"], "{{项目名称}}/{{乡镇}}-{{村}}-{{林班号}}-{{小班号}}")
        self.assertEqual(detail["params"]["相片文件名"],
                         "{{乡镇}}-{{村}}-{{林班号}}-{{小班号}}_样地{{样地号}}_{{时间}}")
        exported = self.client.get(f"/api/projects/{project['id']}/export.xlsx")
        self.assertEqual(exported.status_code, 200)
        self.assertEqual(load_workbook(io.BytesIO(exported.data)).sheetnames[0],
                         "高田乡-高田村-22-1-1")   # v1.8.11 导出命名：乡镇-村-林班号-小班号-样地号
        exported.close()

    # ── 多块样地（v1.4）────────────────────────────────────
    def test_multiple_plots_are_independent(self):
        """一个小班多块样地：新增 → 各填各的 → 互不影响 → 改名 → 删除。"""
        sub_id = self.first_sub()
        first = self.client.get(f"/api/subcompartments/{sub_id}").get_json()["plots"][0]
        self.assertEqual(first["plot_no"], "1")

        added = self.client.post(f"/api/subcompartments/{sub_id}/plots", json={})
        self.assertEqual(added.status_code, 201)
        second = added.get_json()["plot"]
        self.assertEqual(second["plot_no"], "2")           # 自动递增

        self.client.put(f"/api/subcompartments/{sub_id}/plots/{first['id']}/survey", json={
            "trees": {"云南松": {"6": {"height": 8, "count": 2}}}, "cut": {},
        })
        self.client.put(f"/api/subcompartments/{sub_id}/plots/{second['id']}/survey", json={
            "trees": {"云南松": {"6": {"height": 9, "count": 3}}}, "cut": {"6": 1},
        })

        plots = self.client.get(f"/api/subcompartments/{sub_id}").get_json()["plots"]
        self.assertEqual([plot["plot_no"] for plot in plots], ["1", "2"])
        self.assertEqual(plots[0]["summary"]["plot_count"], 2)
        self.assertEqual(plots[1]["summary"]["plot_count"], 4)   # 伐前 = 活立木 3 + 采伐 1
        self.assertEqual(plots[1]["summary"]["cut_count"], 1)
        self.assertTrue(all(plot["has_survey"] for plot in plots))

        # 列表页要能直接看到每块样地号，才知道点哪个进
        project = self.client.get(f"/api/projects/{self.project['id']}").get_json()
        row = next(item for item in project["subcompartments"] if item["id"] == sub_id)
        self.assertEqual([plot["plot_no"] for plot in row["plots"]], ["1", "2"])
        self.assertTrue(row["has_survey"])

        renamed = self.client.patch(f"/api/subcompartments/{sub_id}/plots/{second['id']}",
                                    json={"plot_no": "2-1"})
        self.assertEqual(renamed.status_code, 200)
        self.assertEqual(renamed.get_json()["plot"]["plot_no"], "2-1")

        removed = self.client.delete(f"/api/subcompartments/{sub_id}/plots/{second['id']}")
        self.assertEqual(removed.status_code, 200)
        self.assertEqual([plot["plot_no"] for plot in removed.get_json()["plots"]], ["1"])

    def test_plot_number_is_unique_and_last_plot_is_protected(self):
        sub_id = self.first_sub()
        plot_id = self.client.get(f"/api/subcompartments/{sub_id}").get_json()["plots"][0]["id"]
        self.client.post(f"/api/subcompartments/{sub_id}/plots", json={})

        duplicate = self.client.patch(f"/api/subcompartments/{sub_id}/plots/{plot_id}",
                                      json={"plot_no": "2"})
        self.assertEqual(duplicate.status_code, 400)
        self.assertIn("已有样地号", duplicate.get_json()["error"])

        empty = self.client.patch(f"/api/subcompartments/{sub_id}/plots/{plot_id}",
                                  json={"plot_no": "   "})
        self.assertEqual(empty.status_code, 400)
        self.assertIn("不能为空", empty.get_json()["error"])

        second = self.client.post(f"/api/subcompartments/{sub_id}/plots", json={}).get_json()["plot"]
        self.assertEqual(second["plot_no"], "3")           # 中间插号也不撞
        self.client.delete(f"/api/subcompartments/{sub_id}/plots/{second['id']}")

        first_gone = self.client.delete(f"/api/subcompartments/{sub_id}/plots/{plot_id}")
        self.assertEqual(first_gone.status_code, 200)
        self.assertEqual([plot["plot_no"] for plot in first_gone.get_json()["plots"]], ["2"])
        kept_id = first_gone.get_json()["plots"][0]["id"]

        last = self.client.delete(f"/api/subcompartments/{sub_id}/plots/{kept_id}")
        self.assertEqual(last.status_code, 400)
        self.assertIn("至少要保留一个样地", last.get_json()["error"])

    def test_plot_track_and_photos_are_per_plot(self):
        project = self.upload("含轨迹.xlsx", workbook_with_params([
            ["功能", "拍照;轨迹", "列表", "拍照", "打开轨迹", ""],
        ]))
        sub_id = self.client.get(f"/api/projects/{project['id']}").get_json()["subcompartments"][0]["id"]
        detail = self.client.get(f"/api/subcompartments/{sub_id}").get_json()
        first = detail["plots"][0]
        second = self.client.post(f"/api/subcompartments/{sub_id}/plots", json={}).get_json()["plot"]

        points = [
            {"lat": 24.1, "lng": 102.1, "timestamp": 1700000000000, "accuracy": 5},
            {"lat": 24.1001, "lng": 102.1001, "timestamp": 1700000001000, "accuracy": 4},
        ]
        saved = self.client.put(f"/api/subcompartments/{sub_id}/plots/{second['id']}/track",
                                json={"points": points})
        self.assertEqual(saved.status_code, 200)

        plots = {plot["id"]: plot for plot in
                 self.client.get(f"/api/subcompartments/{sub_id}").get_json()["plots"]}
        self.assertEqual(plots[first["id"]]["track"], [])
        self.assertEqual(len(plots[second["id"]]["track"]), 2)
        self.assertGreater(plots[second["id"]]["track_distance"], 10)
        self.assertEqual(
            self.client.get(f"/api/subcompartments/{sub_id}/plots/{first['id']}/track.gpx").status_code,
            400)   # 第一块没轨迹
        gpx = self.client.get(f"/api/subcompartments/{sub_id}/plots/{second['id']}/track.gpx")
        self.assertEqual(gpx.status_code, 200)
        self.assertIn(b"XP-01-2", gpx.data)

    def test_param_sheet_upload_hides_track(self):
        project = self.upload("关闭轨迹.xlsx", workbook_with_params([
            ["功能", "拍照", "列表", "拍照;轨迹", "", ""],
            ["压缩最长边", "1024", "数值", "1440", "", ""],
        ]))
        detail = self.client.get(
            f"/api/projects/{project['id']}"
        ).get_json()
        self.assertFalse(detail["params"]["has_track"])
        self.assertEqual(detail["params"]["压缩最长边"], 1024)
        sub_id = detail["subcompartments"][0]["id"]
        response = self.client.put(f"/api/subcompartments/{sub_id}/track", json={"points": []})
        self.assertEqual(response.status_code, 400)
        self.assertIn("关闭轨迹", response.get_json()["error"])

    # ── 健壮性（v1.8）：坏库定位 / 并发写模式 / 孤儿文件 ──────────
    def test_database_uses_wal_for_concurrent_writers(self):
        """多人同时保存时读写不互斥；journal_mode 是库级持久属性，建库时就该生效。"""
        db = sqlite3.connect(self.app.config["DATABASE"])
        mode = db.execute("PRAGMA journal_mode").fetchone()[0]
        db.close()
        self.assertEqual(str(mode).lower(), "wal")

    def test_broken_survey_json_names_the_plot(self):
        """库里 JSON 坏了要指出哪块样地，而不是 500 白屏（C05 同族）。"""
        sub_id = self.first_sub()
        detail = self.client.get(f"/api/subcompartments/{sub_id}").get_json()
        plot_id = detail["plots"][0]["id"]
        db = sqlite3.connect(self.app.config["DATABASE"])
        with db:
            db.execute("UPDATE plots SET survey_json = '{坏' WHERE id = ?", (plot_id,))
        db.close()

        response = self.client.get(f"/api/subcompartments/{sub_id}")
        self.assertEqual(response.status_code, 400)
        message = response.get_json()["error"]
        self.assertIn("已损坏", message)
        self.assertIn(f"样地 id={plot_id}", message)

    def test_broken_fields_json_names_the_subcompartment(self):
        """小班基础数据坏了，列表页要报出是哪一条，不能整页 500。"""
        sub_id = self.first_sub()
        db = sqlite3.connect(self.app.config["DATABASE"])
        with db:
            db.execute("UPDATE subcompartments SET fields_json = '{坏' WHERE id = ?", (sub_id,))
        db.close()

        response = self.client.get(f"/api/projects/{self.project['id']}")
        self.assertEqual(response.status_code, 400)
        message = response.get_json()["error"]
        self.assertIn("已损坏", message)
        self.assertIn(f"小班 id={sub_id}", message)


class OrphanFileTests(unittest.TestCase):
    """v1.8：照片/源文件先落盘再写库，写库失败不能留下没有记录的孤儿文件。"""

    def test_file_is_removed_when_action_fails(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "photo.jpg"
            path.write_bytes(b"\xff\xd8\xfforphan")

            def boom():
                raise RuntimeError("db locked")

            with self.assertRaises(RuntimeError):
                discard_on_error(path, boom)
            self.assertFalse(path.exists(), "写库失败后孤儿文件必须被删掉")

    def test_file_is_kept_on_success(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "photo.jpg"
            path.write_bytes(b"\xff\xd8\xffkeep")
            self.assertEqual(discard_on_error(path, lambda: "ok"), "ok")
            self.assertTrue(path.exists(), "正常路径不能误删文件")

    def test_missing_file_is_not_an_error(self):
        """清理本身就失败（文件已不存在）时，不能掩盖原始异常。"""
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "gone.jpg"

            def boom():
                raise ValueError("原始错误")

            with self.assertRaises(ValueError):
                discard_on_error(path, boom)


class GatewayMountTests(unittest.TestCase):
    """网关前缀挂载的回归：H9（cookie 路径）与"跳转丢前缀"两条都只会在线上炸。"""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        forest_db = root / "forest_web.db"
        make_forest_db(forest_db, [(1, "admin", "管理员甲", 1, 1, None)])
        self.root = root
        self.forest_db = forest_db
        self.app = create_app(prefix="/exp-survey", test_config={
            "TESTING": True,
            "DATABASE": str(root / "test.sqlite3"),
            "UPLOAD_DIR": str(root / "uploads"),
            "PHOTO_DIR": str(root / "photos"),
            "BACKUP_DIR": str(root / "backups"),
            "SECRET_KEY": "test-secret",
            "FOREST_DB": str(forest_db),
            "LOCAL_DEV_USER": "",
        })
        self.client = self.app.test_client()

    def tearDown(self):
        self.temp.cleanup()

    def test_session_cookie_is_never_scoped_to_prefix(self):
        self.assertEqual(self.app.config["SESSION_COOKIE_PATH"], "/")
        response = self.client.get("/api/me")
        for cookie in response.headers.getlist("Set-Cookie"):
            # 只允许删除历史残留，不允许写一条带值的 /exp-survey cookie
            if "Path=/exp-survey" in cookie:
                self.assertIn("Expires=Thu, 01 Jan 1970", cookie)

    def test_login_redirect_keeps_gateway_prefix(self):
        response = self.client.get("/", environ_overrides={"SCRIPT_NAME": "/exp-survey"})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"],
                         "/forest/login?next=/exp-survey/")

    def test_login_user_is_read_from_forest_db(self):
        with self.client.session_transaction() as session:
            session["user_id"] = 1
        me = self.client.get("/api/me", environ_overrides={"SCRIPT_NAME": "/exp-survey"}).get_json()
        self.assertEqual(me["user"], "admin")
        self.assertEqual(me["login_url"], "/forest/login?next=/exp-survey/")

    def test_assets_are_versioned_for_webview_cache(self):
        with self.client.session_transaction() as session:
            session["user_id"] = 1
        html = self.client.get("/", environ_overrides={"SCRIPT_NAME": "/exp-survey"}).get_data(as_text=True)
        self.assertIn("/exp-survey/static/app.js?v=", html)
        self.assertNotIn('app.js"', html)   # 不能再有无版本号的引用
        js = self.client.get(f"/static/app.js?v={ASSET_VERSION}")
        self.assertEqual(js.headers["Cache-Control"], "public, max-age=604800")
        js.close()   # 释放静态文件句柄，避免 ResourceWarning 噪音

    def test_admin_links_keep_prefix_without_trailing_slash(self):
        """从 /exp-survey（无尾斜杠）进入时，相对路径 admin/ 会被浏览器解析成 /admin/（门户后台），必须带前缀。"""
        with self.client.session_transaction() as session:
            session["user_id"] = 1
        html = self.client.get("/", environ_overrides={"SCRIPT_NAME": "/exp-survey"}).get_data(as_text=True)
        self.assertIn('href="/exp-survey/admin/"', html)
        self.assertNotIn('href="admin/"', html)
        admin = self.client.get("/admin/", environ_overrides={"SCRIPT_NAME": "/exp-survey"}).get_data(as_text=True)
        self.assertIn('href="/exp-survey/"', admin)
        self.assertIn('href="/forest/admin/"', admin)

    def test_service_worker_is_public_versioned_and_uncached(self):
        # 离线外壳：未登录也要能装上（否则断网连页面都打不开），版本号随发版变
        response = self.client.get("/sw.js", environ_overrides={"SCRIPT_NAME": "/exp-survey"})
        self.assertEqual(response.status_code, 200)
        self.assertIn("javascript", response.headers["Content-Type"])
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        body = response.get_data(as_text=True)
        self.assertIn(f"const VERSION = '{ASSET_VERSION}'", body)
        self.assertNotIn("__ASSET_VERSION__", body)


class ExportTests(unittest.TestCase):
    """全量导出：一个项目一个 xlsx，每个小班一张 sheet（C18）。"""

    def setUp(self):
        parsed = parse_workbook(SAMPLE)
        self.schema = parsed["schema"]
        self.subs = [{
            "source_row": 1,
            "fields": {"township": "平甸乡", "village": "弥勒村", "compartment": "5",
                       "number": "XP-01", "area": 220.72,
                       "composition": "9云南松1其他阔叶", "canopy": 0.8,
                       "avg_dbh": 17.2, "avg_height": 10, "cut_method": "生长伐"},
            "species": [{"name": "云南松", "coefficient": 9.0},
                        {"name": "其他阔叶", "coefficient": 1.0}],
            "plot_no": "1",
            "survey": {"trees": {"云南松": {"6": {"height": 8, "count": 2}},
                                 "其他阔叶": {"6": {"height": 8, "count": 2}}},
                       "cut": {"6": 2}},
            "track": [{"lat": 24.1, "lng": 102.1}, {"lat": 24.2, "lng": 102.2}],
            "photo_count": 3,
        }, {
            "source_row": 2,
            "fields": {"township": "平甸乡", "village": "弥勒村", "compartment": "5",
                       "number": "XP-01"},      # 四段全同 + 同样地号 → sheet 名必须去重
            "species": [{"name": "云南松", "coefficient": 10.0}],
            "plot_no": "1",
            "survey": {}, "track": [], "photo_count": 0,
        }]

    def test_one_sheet_per_plot_with_readable_numbers(self):
        buffer, count = build_project_workbook("设计总表.xlsx", self.schema, self.subs)
        self.assertEqual(count, 2)
        wb = load_workbook(buffer)
        self.assertEqual(wb.sheetnames, ["平甸乡-弥勒村-5-XP-01-1", "平甸乡-弥勒村-5-XP-01-1(2)"])
        ws = wb["平甸乡-弥勒村-5-XP-01-1"]
        values = [cell for row in ws.iter_rows(values_only=True) for cell in row if cell is not None]
        self.assertIn("小班号", values)
        self.assertIn("弥勒村", values)
        # 明细行：6 径阶 2 株 × 2 树种
        self.assertEqual(values.count("云南松"), 1)
        # 汇总：样地（伐前）6 株、蓄积 0.075（活立木 4 株/0.05 + 采伐 2 株/0.025，与 App 同一套口径）
        self.assertIn(6, values)
        self.assertIn(0.075, values)
        self.assertIn(3, values)          # 照片数
        self.assertIn(2, values)          # 轨迹点数

    def test_plots_are_sorted_by_natural_order(self):
        """sheet 顺序按已填的小班号 → 样地号自然序：XP-2 在 XP-10 前，样地 2 在样地 10 前。"""
        subs = []
        for number, plot_no in (("XP-10", "1"), ("XP-2", "10"), ("XP-2", "2")):
            subs.append({
                "source_row": len(subs) + 1,
                "fields": {"number": number},
                "species": [{"name": "云南松", "coefficient": 10.0}],
                "plot_no": plot_no,
                "survey": {}, "track": [], "photo_count": 0,
            })
        buffer, count = build_project_workbook("设计总表.xlsx", self.schema, subs)
        self.assertEqual(count, 3)
        self.assertEqual(load_workbook(buffer).sheetnames, ["XP-2-2", "XP-2-10", "XP-10-1"])

    def test_two_plots_of_one_subcompartment_get_two_sheets(self):
        """同一个小班两块样地 = 两张 sheet，各写各的样地号与数据。"""
        base = dict(self.subs[0])
        second = dict(base)
        second["plot_no"] = "2"
        second["survey"] = {"trees": {"云南松": {"6": {"height": 9, "count": 5}}}, "cut": {}}
        second["track"] = []
        buffer, count = build_project_workbook("设计总表.xlsx", self.schema, [base, second])
        self.assertEqual(count, 2)
        wb = load_workbook(buffer)
        self.assertEqual(wb.sheetnames, ["平甸乡-弥勒村-5-XP-01-1", "平甸乡-弥勒村-5-XP-01-2"])
        values = [cell for row in wb["平甸乡-弥勒村-5-XP-01-2"].iter_rows(values_only=True)
                  for cell in row if cell is not None]
        self.assertIn("2", values)
        self.assertIn(5, values)        # 第二块样地 5 株，不串第一块的 4 株

    def test_unsurveyed_plot_is_explicit(self):
        buffer, _ = build_project_workbook("设计总表.xlsx", self.schema, self.subs)
        ws = load_workbook(buffer)["平甸乡-弥勒村-5-XP-01-1(2)"]
        texts = [cell for row in ws.iter_rows(values_only=True) for cell in row if isinstance(cell, str)]
        self.assertIn("本样地尚未录入调查数据", texts)


class ExifTests(unittest.TestCase):
    """前端 EXIF 纯逻辑（static/photo_exif.js）用 node 直跑，Python 侧只做看门。"""

    @unittest.skipUnless(shutil.which("node"), "需要 node 才能跑 EXIF 用例")
    def test_photo_exif_roundtrip(self):
        script = ROOT / "tests" / "test_exif.js"
        result = subprocess.run(["node", str(script)], capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0,
                         (result.stdout or "")[-1000:] + (result.stderr or "")[-500:])


if __name__ == "__main__":
    unittest.main()


class OfflineSyncTests(unittest.TestCase):
    """v1.9 离线同步：revision / 幂等 / 409 冲突 / snapshot / 操作日志。"""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        forest_db = root / "forest_web.db"
        make_forest_db(forest_db, [
            (1, "admin", "管理员甲", 1, 1, None),
            (2, "worker", "调查员", 0, 1, None),
            (3, "admin2", "管理员乙", 1, 1, None),
        ])
        self.app = create_app(test_config={
            "TESTING": True,
            "DATABASE": str(root / "test.sqlite3"),
            "UPLOAD_DIR": str(root / "uploads"),
            "PHOTO_DIR": str(root / "photos"),
            "BACKUP_DIR": str(root / "backups"),
            "SECRET_KEY": "test-secret",
            "FOREST_DB": str(forest_db),
            "LOCAL_DEV_USER": "",
        })
        self.client = self.app.test_client()
        self.login(1)
        response = self.client.post("/admin/api/projects", data={
            "file": (io.BytesIO(SAMPLE.read_bytes()), SAMPLE.name),
        }, content_type="multipart/form-data")
        self.assertEqual(response.status_code, 201, response.get_json())
        self.project = response.get_json()["project"]

    def tearDown(self):
        self.temp.cleanup()

    def login(self, user_id):
        with self.client.session_transaction() as session:
            session["user_id"] = user_id

    def logout(self):
        with self.client.session_transaction() as session:
            session.clear()

    def detail(self):
        project = self.client.get(f"/api/projects/{self.project['id']}").get_json()
        sub_id = project["subcompartments"][0]["id"]
        return self.client.get(f"/api/subcompartments/{sub_id}").get_json()

    def payload(self):
        return {
            "trees": {"云南松": {"6": {"height": 8, "count": 2}},
                      "其他阔叶": {"6": {"height": 8, "count": 2}}},
            "cut": {"6": 2},
        }

    def test_revision_increases_and_detail_carries_it(self):
        detail = self.detail()
        sub_id, plot = detail["id"], detail["plots"][0]
        self.assertGreaterEqual(detail["revision"], 1)
        self.assertEqual(plot["revision"], 1)
        self.assertEqual(detail["slot_species"][0]["name"], "云南松")
        response = self.client.put(f"/api/subcompartments/{sub_id}/plots/{plot['id']}/survey",
                                   json=self.payload())
        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertEqual(body["revision"], 2)
        again = self.client.get(f"/api/subcompartments/{sub_id}").get_json()
        self.assertGreater(again["revision"], detail["revision"])
        self.assertEqual(again["plots"][0]["revision"], 2)
        snap = self.client.get(f"/api/projects/{self.project['id']}/snapshot").get_json()
        self.assertGreaterEqual(snap["revision"], 1)
        self.assertEqual(snap["schema"]["area_factor"], 15)
        self.assertEqual(len(snap["details"]), self.project["subcompartment_count"])
        self.assertNotIn("schema", snap["details"][0])
        self.assertNotIn("params", snap["details"][0])
        self.assertIn("slot_species", snap["details"][0])
        # 旧页面兼容字段与 plots[0] 重复，离线端不读，整包里去掉（实测 19MB → 7MB）
        for key in ("plot", "survey", "summary", "track", "track_distance", "photos"):
            self.assertNotIn(key, snap["details"][0])
        self.assertTrue(snap["details"][0]["plots"][0]["survey"]["trees"])

    def test_content_write_keeps_project_revision_and_admin_actions_bump_it(self):
        detail = self.detail()
        sub_id, plot = detail["id"], detail["plots"][0]
        self.client.put(f"/api/subcompartments/{sub_id}/plots/{plot['id']}/survey",
                        json=self.payload())
        self.client.put(f"/api/subcompartments/{sub_id}/slots",
                        json={"slots": ["云南松", "其他阔叶", None]})
        self.client.post(f"/api/subcompartments/{sub_id}/plots",
                         json={"plot_no": "9", "client_uuid": "plot-uuid-rev"})
        manifest = self.client.get("/api/sync/manifest").get_json()["projects"][0]
        self.assertEqual(manifest["revision"], 1)
        self.client.post(f"/admin/api/projects/{self.project['id']}/archive",
                         data={"confirm": self.project["filename"]})
        self.client.post(f"/admin/api/projects/{self.project['id']}/restore")
        manifest = self.client.get("/api/sync/manifest").get_json()["projects"][0]
        self.assertEqual(manifest["revision"], 3)

    def test_photo_upload_bumps_plot_revision_and_archived_project_hides_photos(self):
        detail = self.detail()
        sub_id, plot = detail["id"], detail["plots"][0]
        response = self.client.post(
            f"/api/subcompartments/{sub_id}/plots/{plot['id']}/photos",
            data={"file": (io.BytesIO(b"\xff\xd8\xff" + b"0" * 64), "a.jpg"),
                  "original_size": "1024"},
            content_type="multipart/form-data",
        )
        self.assertEqual(response.status_code, 201, response.get_json())
        photo_id = response.get_json()["photo"]["id"]
        after = self.client.get(f"/api/subcompartments/{sub_id}").get_json()
        self.assertEqual(after["plots"][0]["revision"], plot["revision"] + 1)
        self.assertEqual(self.client.get(f"/photos/{photo_id}").status_code, 200)
        self.client.post(f"/admin/api/projects/{self.project['id']}/archive",
                         data={"confirm": self.project["filename"]})
        hidden = self.client.get(f"/photos/{photo_id}")
        self.assertEqual(hidden.status_code, 400)
        self.assertIn("照片不存在", hidden.get_json()["error"])

    def test_replay_is_scoped_to_action_and_existing_resource(self):
        detail = self.detail()
        sub_id, plot = detail["id"], detail["plots"][0]
        headers = {"X-Client-Mutation-Id": "mut-scope-1"}
        first = self.client.put(f"/api/subcompartments/{sub_id}/plots/{plot['id']}/survey",
                                json=self.payload(), headers=headers)
        self.assertEqual(first.status_code, 200)
        # 同一个 mutation_id 换接口：不能拿上一次的响应当结果，这次必须真的执行
        slots = self.client.put(f"/api/subcompartments/{sub_id}/slots",
                                json={"slots": ["其他阔叶", "云南松", None]}, headers=headers)
        self.assertEqual(slots.status_code, 200, slots.get_json())
        self.assertEqual(slots.get_json()["slots"], ["其他阔叶", "云南松", None])
        self.assertGreater(slots.get_json()["sub_revision"], detail["revision"])
        # 同一个 mutation_id 换资源：目标不存在就是报错，不能回放别的样地的结果
        missing = self.client.put(
            f"/api/subcompartments/{sub_id}/plots/{plot['id'] + 999}/survey",
            json=self.payload(), headers=headers,
        )
        self.assertEqual(missing.status_code, 400)
        self.assertIn("样地不存在", missing.get_json()["error"])

    def test_mutation_cache_drops_big_payload_and_expires_old_rows(self):
        blob = workbook_with_params([["功能", "拍照;轨迹", "列表", "拍照", "打开轨迹", ""]])
        uploaded = self.client.post("/admin/api/projects", data={
            "file": (io.BytesIO(blob), "含轨迹.xlsx"),
        }, content_type="multipart/form-data")
        self.assertEqual(uploaded.status_code, 201, uploaded.get_json())
        project = self.client.get(
            f"/api/projects/{uploaded.get_json()['project']['id']}").get_json()
        sub_id = project["subcompartments"][0]["id"]
        plot = self.client.get(f"/api/subcompartments/{sub_id}").get_json()["plots"][0]
        points = [{"lat": 27.1 + index * 0.0001, "lng": 105.1, "timestamp": 1000 + index}
                  for index in range(400)]
        response = self.client.put(f"/api/subcompartments/{sub_id}/plots/{plot['id']}/track",
                                   json={"points": points},
                                   headers={"X-Client-Mutation-Id": "mut-track-big"})
        self.assertEqual(response.status_code, 200, response.get_json())
        self.assertEqual(len(response.get_json()["points"]), 400)
        db = sqlite3.connect(self.app.config["DATABASE"])
        db.row_factory = sqlite3.Row
        try:
            row = db.execute(
                "SELECT response_json FROM client_mutations WHERE mutation_id = ?",
                ("mut-track-big",),
            ).fetchone()
            cached = json.loads(row["response_json"])
            self.assertNotIn("points", cached)
            self.assertTrue(cached["truncated"])
            self.assertEqual(cached["revision"], plot["revision"] + 1)
            db.execute(
                "INSERT INTO client_mutations (mutation_id, actor, action, status,"
                " response_json, created_at) VALUES (?,?,?,?,?,?)",
                ("mut-old", "admin", "survey.save", 200, "{}", "2020-01-01T00:00:00+00:00"),
            )
            db.commit()
        finally:
            db.close()
        create_app(test_config={
            "TESTING": True,
            "DATABASE": self.app.config["DATABASE"],
            "UPLOAD_DIR": self.app.config["UPLOAD_DIR"],
            "PHOTO_DIR": self.app.config["PHOTO_DIR"],
            "BACKUP_DIR": self.app.config["BACKUP_DIR"],
            "SECRET_KEY": "test-secret",
            "FOREST_DB": self.app.config["FOREST_DB"],
            "LOCAL_DEV_USER": "",
        })
        db = sqlite3.connect(self.app.config["DATABASE"])
        try:
            self.assertIsNone(db.execute(
                "SELECT 1 FROM client_mutations WHERE mutation_id = 'mut-old'").fetchone())
            self.assertIsNotNone(db.execute(
                "SELECT 1 FROM client_mutations WHERE mutation_id = 'mut-track-big'").fetchone())
        finally:
            db.close()

    def test_conflict_409_keeps_server_data_and_returns_it(self):
        detail = self.detail()
        sub_id, plot = detail["id"], detail["plots"][0]
        base = plot["revision"]
        first = self.client.put(
            f"/api/subcompartments/{sub_id}/plots/{plot['id']}/survey", json=self.payload(),
            headers={"X-Base-Revision": str(base), "X-Client-Mutation-Id": "m-first"},
        )
        self.assertEqual(first.status_code, 200, first.get_json())
        newer = self.payload()
        newer["trees"]["云南松"]["6"]["count"] = 5
        stale = self.client.put(
            f"/api/subcompartments/{sub_id}/plots/{plot['id']}/survey", json=newer,
            headers={"X-Base-Revision": str(base), "X-Client-Mutation-Id": "m-stale"},
        )
        self.assertEqual(stale.status_code, 409)
        body = stale.get_json()
        self.assertTrue(body["conflict"])
        self.assertEqual(body["revision"], base + 1)
        self.assertEqual(body["sub_revision"], detail["revision"] + 1)
        # 内容写入不抬项目结构版本：项目版本只在管理员改结构时 +1，
        # 否则任何人的一次保存都会让所有设备下次打开项目时重下整包
        self.assertEqual(body["project_revision"], 1)
        self.assertEqual(body["server"]["survey"]["trees"]["云南松"]["6"]["count"], 2)
        # 409 不改库：仍是第一次保存的值
        saved = self.client.get(f"/api/subcompartments/{sub_id}").get_json()
        self.assertEqual(saved["plots"][0]["survey"]["trees"]["云南松"]["6"]["count"], 2)

    def test_slots_conflict_returns_current_detail(self):
        detail = self.detail()
        sub_id = detail["id"]
        base = detail["revision"]
        slots = ["云南松", "其他阔叶", None]
        first = self.client.put(f"/api/subcompartments/{sub_id}/slots", json={"slots": slots},
                                headers={"X-Base-Revision": str(base)})
        self.assertEqual(first.status_code, 200, first.get_json())
        stale = self.client.put(f"/api/subcompartments/{sub_id}/slots",
                                json={"slots": [None, "其他阔叶", None]},
                                headers={"X-Base-Revision": str(base)})
        self.assertEqual(stale.status_code, 409)
        body = stale.get_json()
        self.assertEqual(body["server"]["slots"], slots)
        self.assertEqual(body["revision"], base + 1)

    def test_same_mutation_id_replays_without_bumping_or_duplicate_audit(self):
        detail = self.detail()
        sub_id, plot = detail["id"], detail["plots"][0]
        headers = {
            "X-Base-Revision": str(plot["revision"]),
            "X-Client-Mutation-Id": "mut-survey-1",
            "X-Client-At": "2026-12-15T02:00:00.000Z",
            "X-Client-Offline": "1",
            "X-Device-Id": "dev-test-1",
        }
        first = self.client.put(f"/api/subcompartments/{sub_id}/plots/{plot['id']}/survey",
                                json=self.payload(), headers=headers)
        self.assertEqual(first.status_code, 200)
        replay = self.client.put(f"/api/subcompartments/{sub_id}/plots/{plot['id']}/survey",
                                 json=self.payload(), headers=headers)
        self.assertEqual(replay.status_code, 200)
        self.assertEqual(replay.get_json(), first.get_json())
        saved = self.client.get(f"/api/subcompartments/{sub_id}").get_json()
        self.assertEqual(saved["plots"][0]["revision"], plot["revision"] + 1)
        logs = self.client.get("/admin/api/audit-logs?action=survey.save").get_json()["logs"]
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0]["actor"], "admin")
        self.assertEqual(logs[0]["source"], "offline-replay")
        self.assertEqual(logs[0]["client_at"], "2026-12-15T02:00:00.000Z")
        self.assertEqual(logs[0]["device_id"], "dev-test-1")
        self.assertEqual(logs[0]["client_mutation_id"], "mut-survey-1")

    def test_plot_add_is_idempotent_by_mutation_and_client_uuid(self):
        detail = self.detail()
        sub_id = detail["id"]
        body = {"plot_no": "2", "client_uuid": "plot-uuid-0001"}
        headers = {"X-Client-Mutation-Id": "mut-add-1", "X-Client-At": "2026-12-15T02:01:00Z"}
        first = self.client.post(f"/api/subcompartments/{sub_id}/plots", json=body, headers=headers)
        self.assertEqual(first.status_code, 201, first.get_json())
        plot_id = first.get_json()["plot"]["id"]
        replay = self.client.post(f"/api/subcompartments/{sub_id}/plots", json=body, headers=headers)
        self.assertEqual(replay.status_code, 201)
        self.assertEqual(replay.get_json(), first.get_json())
        # 不同 mutation_id 但同一 client_uuid 也返回同一块样地（200 幂等）
        again = self.client.post(f"/api/subcompartments/{sub_id}/plots", json=body,
                                 headers={"X-Client-Mutation-Id": "mut-add-2"})
        self.assertEqual(again.status_code, 200)
        self.assertEqual(again.get_json()["plot"]["id"], plot_id)
        current = self.client.get(f"/api/subcompartments/{sub_id}").get_json()
        self.assertEqual(len(current["plots"]), 2)
        self.assertEqual(current["plots"][-1]["client_uuid"], "plot-uuid-0001")

    def test_snapshot_hides_archived_project(self):
        self.assertEqual(self.client.get(
            f"/api/projects/{self.project['id']}/snapshot").status_code, 200)
        archived = self.client.post(
            f"/admin/api/projects/{self.project['id']}/archive",
            data={"confirm": self.project["filename"]},
        )
        self.assertEqual(archived.status_code, 200)
        response = self.client.get(f"/api/projects/{self.project['id']}/snapshot")
        self.assertEqual(response.status_code, 400)
        self.assertIn("项目不存在", response.get_json()["error"])

    def test_audit_logs_admin_only_and_cover_admin_actions(self):
        self.client.post(
            f"/admin/api/projects/{self.project['id']}/archive",
            data={"confirm": self.project["filename"]},
        )
        self.client.post(f"/admin/api/projects/{self.project['id']}/restore")
        self.login(2)
        detail = self.detail()
        sub_id = detail["id"]
        self.client.put(f"/api/subcompartments/{sub_id}/plots/{detail['plots'][0]['id']}/survey",
                        json=self.payload())
        self.client.put(f"/api/subcompartments/{sub_id}/slots",
                        json={"slots": ["云南松", "其他阔叶", None]})
        self.login(1)
        all_logs = self.client.get("/admin/api/audit-logs?limit=100").get_json()["logs"]
        actions = {(log["actor"], log["action"]) for log in all_logs}
        self.assertIn(("admin", "project.upload"), actions)
        self.assertIn(("admin", "project.archive"), actions)
        self.assertIn(("admin", "project.restore"), actions)
        self.assertIn(("worker", "survey.save"), actions)
        self.assertIn(("worker", "slots.save"), actions)
        worker_logs = self.client.get("/admin/api/audit-logs?actor=worker").get_json()["logs"]
        self.assertTrue(all(log["actor"] == "worker" for log in worker_logs))
        self.login(2)
        forbidden = self.client.get("/admin/api/audit-logs")
        self.assertEqual(forbidden.status_code, 403)

    def test_mutation_id_with_bad_header_is_rejected(self):
        detail = self.detail()
        response = self.client.put(
            f"/api/subcompartments/{detail['id']}/plots/{detail['plots'][0]['id']}/survey",
            json=self.payload(), headers={"X-Client-Mutation-Id": "bad id with space!"},
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("X-Client-Mutation-Id", response.get_json()["error"])
