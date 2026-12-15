import re
from datetime import date, datetime
from pathlib import Path

from openpyxl import load_workbook
from openpyxl.utils import get_column_letter

# gateway 共存：避免裸 import 污染公共 sys.modules["param_parser"]
# （supervision 等同族 app 也用同名模块，谁先占位会让对方 ImportError）
import sys as _sys
_param_parser = _sys.modules.get("expsurvey_param_parser")
if _param_parser is None:
    from param_parser import (ParamError, find_param_sheet, parse_program_params,
                              peek_param_value)
else:
    ParamError = _param_parser.ParamError
    find_param_sheet = _param_parser.find_param_sheet
    parse_program_params = _param_parser.parse_program_params
    peek_param_value = _param_parser.peek_param_value


class WorkbookError(ValueError):
    pass


ALIASES = {
    "section": ["标段"],
    "township": ["乡镇（林场）", "乡镇(林场)", "乡镇", "林场"],
    "village": ["村委会", "村"],
    # 林班号（v1.8.10）：照片目录/文件名占位符 {{林班号}} 与水印「林班」行取值
    "compartment": ["林班号", "林班"],
    "number": ["小班号"],
    "area": ["小班面积"],
    "composition": ["树种组成"],
    "canopy": ["郁闭度"],
    "avg_dbh": ["平均胸径"],
    "avg_height": ["平均树高"],
    "tree_count": ["小班株数"],
    "volume": ["小班蓄积"],
    "cut_method": ["采伐方式"],
    "count_intensity": ["株数强度"],
    "volume_intensity": ["蓄积强度"],
    "cut_count": ["采伐株数"],
    "cut_volume": ["采伐蓄积"],
}


def normalize(value):
    if value is None:
        return ""
    return re.sub(r"\s+", "", str(value)).strip()


def json_value(value):
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def merged_value(ws, row, column):
    cell = ws.cell(row, column)
    if cell.value is not None:
        return cell.value
    for merged in ws.merged_cells.ranges:
        if merged.min_row <= row <= merged.max_row and merged.min_col <= column <= merged.max_col:
            return ws.cell(merged.min_row, merged.min_col).value
    return None


def uid_text(value):
    """唯一ID列的取值 → 文本。12 与 12.0 视为同一个小班（Excel 里的数字号很常见）。

    覆盖更新靠这个字符串对齐，写库和读库两边必须用同一套换算，否则「匹配 0」的
    假象会让人反复重传文件。
    """
    if value is None or value == "":
        return ""
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, float):
        return str(int(value)) if value.is_integer() else str(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return str(value).strip()


def _locate_header_row(ws, name):
    for row in range(1, min(ws.max_row, 15) + 1):
        for column in range(1, ws.max_column + 1):
            if normalize(merged_value(ws, row, column)) == name:
                return row
    return None


def find_base_headers(ws, id_column=None):
    """定位第一个 sheet 的表头行。

    id_column：参数「唯一ID列」（v1.8.8）。先按「小班号」找表头，找不到才退到配置的
    唯一ID列——默认工作簿完全走老路径；只有显式换了列名（表里没有小班号列）时才走新路径。
    """
    id_column = normalize(id_column) if id_column else ""
    header_row = _locate_header_row(ws, "小班号")
    if not header_row and id_column and id_column != "小班号":
        header_row = _locate_header_row(ws, id_column)
    if not header_row:
        wanted = []
        for name in ("小班号", id_column):
            if name and name not in wanted:
                wanted.append(name)
        raise WorkbookError(f"第一个 sheet 未找到“{'”或“'.join(wanted)}”表头")

    data_start = header_row + 1
    for merged in ws.merged_cells.ranges:
        if merged.min_row <= header_row <= merged.max_row:
            data_start = max(data_start, merged.max_row + 1)

    headers = []
    for column in range(1, ws.max_column + 1):
        value = normalize(merged_value(ws, header_row, column))
        if value:
            headers.append((column, value))
    names = [name for _, name in headers]
    duplicates = sorted({name for name in names if names.count(name) > 1})
    if duplicates:
        raise WorkbookError(f"第一个 sheet 表头重复：{', '.join(duplicates)}")

    fields = {}
    for key, aliases in ALIASES.items():
        for alias in aliases:
            normalized = normalize(alias)
            if normalized in names:
                fields[key] = normalized
                break
    for required in ("number", "composition"):
        if required not in fields:
            # 表里没有「小班号」但参数指了唯一ID列：用它顶替显示/导出用的班号，
            # 否则这类表连表头都过不了（v1.8.8）
            if required == "number" and id_column and id_column in names:
                fields["number"] = id_column
                continue
            raise WorkbookError(f"第一个 sheet 缺少必需字段：{required}")
    return header_row, data_start, headers, fields


def parse_composition(value, row_number):
    text = normalize(value)
    if not text:
        raise WorkbookError(f"第 {row_number} 行：树种组成为空")
    result = []
    position = 0
    pattern = re.compile(r"(\d+(?:\.\d+)?)([^\d]+)")
    for match in pattern.finditer(text):
        if text[position:match.start()]:
            raise WorkbookError(f"第 {row_number} 行：无法解析树种组成 {text!r}")
        name = match.group(2).strip()
        if not name:
            raise WorkbookError(f"第 {row_number} 行：树种组成为空名称")
        result.append({"name": name, "coefficient": float(match.group(1))})
        position = match.end()
    if not result or text[position:]:
        raise WorkbookError(f"第 {row_number} 行：无法解析树种组成 {text!r}")
    return result


def parse_base_rows(ws, header_row=None, data_start=None, headers=None, fields=None,
                    id_column=None):
    """读基础数据行，并按「唯一ID列」做上传检查（v1.8.8）。

    两条硬检查都在这里炸掉、都带 Excel 行号：
    - 唯一ID为空 —— 这一行永远对不上覆盖更新，只能当新增；
    - 唯一ID重复 —— 覆盖时两条不同的班会被并成一条，调查数据/照片跟着串，宁可拒收。

    id_column 为空（无参数表）时就是「小班号」，与 v1.8.7 同义。
    """
    if headers is None:
        header_row, data_start, headers, fields = find_base_headers(ws, id_column)
    names = [name for _, name in headers]
    id_name = normalize(id_column) if id_column else ""
    if id_name not in names:
        id_name = fields["number"]

    raws = []
    seen = {}
    for row_number in range(data_start, ws.max_row + 1):
        values = [ws.cell(row_number, column).value for column, _ in headers]
        if all(value is None or str(value).strip() == "" for value in values):
            continue
        data = {name: json_value(value) for (_, name), value in zip(headers, values)}
        uid = uid_text(data.get(id_name))
        if not uid:
            raise WorkbookError(f"第 {row_number} 行：「{id_name}」为空")
        seen.setdefault(uid, []).append(row_number)
        raws.append((row_number, data, uid))

    repeated = [(uid, rows) for uid, rows in seen.items() if len(rows) > 1]
    if repeated:
        detail = "；".join(
            f"{uid}（第{'、'.join(str(row) for row in rows[:5])}行）"
            for uid, rows in repeated[:5]
        )
        raise WorkbookError(
            f"唯一ID列「{id_name}」在表内重复：{detail}；"
            f"覆盖更新会把重复的两条并成一条。"
            f"请在「程序参数」里把「唯一ID列」设为真正唯一的列（如调查编号）"
        )

    records = []
    for row_number, data, uid in raws:
        species = parse_composition(data.get(fields["composition"]), row_number)
        field_values = {key: data.get(column) for key, column in fields.items()}
        records.append({
            "source_row": row_number,
            "data": data,
            "fields": field_values,
            "species": species,
            # 覆盖更新的主键：由参数「唯一ID列」定，默认小班号（v1.8.8）
            "uid": uid,
        })
    if not records:
        raise WorkbookError("第一个 sheet 没有调查基础数据")
    return records, fields, names


NUMBER = r"(?:\d+(?:\.\d+)?(?:[Ee][+-]?\d+)?|\.\d+)"


def formula_parameters(formula, dbh_coord, height_coord):
    pattern = re.compile(
        rf"^=ROUND\((?P<a>{NUMBER})\*{re.escape(dbh_coord)}\^(?P<b>{NUMBER})\*"
        rf"{re.escape(height_coord)}\^(?P<c>{NUMBER})\*1,(?P<digits>\d+)\)$",
        re.IGNORECASE,
    )
    match = pattern.match(formula.replace(" ", ""))
    if not match:
        return None
    return {
        "a": float(match.group("a")),
        "b": float(match.group("b")),
        "c": float(match.group("c")),
        "digits": int(match.group("digits")),
        "formula": formula,
    }


def parse_plot_schema(wb):
    ws = next((sheet for sheet in wb.worksheets if normalize(sheet.title) == "样地表"), None)
    if ws is None:
        raise WorkbookError("工作簿缺少“样地表”sheet")

    header_row = None
    dbh_column = None
    for row in range(1, min(ws.max_row, 12) + 1):
        for column in range(1, ws.max_column + 1):
            if normalize(ws.cell(row, column).value) == "胸径":
                header_row, dbh_column = row, column
                break
        if header_row:
            break
    if not header_row:
        raise WorkbookError("样地表未找到“胸径”表头")

    diameters = []
    diameter_rows = []
    for row in range(header_row + 1, ws.max_row + 1):
        value = ws.cell(row, dbh_column).value
        if normalize(value) == "小计":
            break
        if isinstance(value, (int, float)) and value > 0:
            diameters.append(int(value) if float(value).is_integer() else float(value))
            diameter_rows.append(row)
    if not diameters:
        raise WorkbookError("样地表未找到固定胸径数值")

    species = {}
    first_row = diameter_rows[0]
    for column in range(1, ws.max_column):
        if normalize(ws.cell(header_row, column).value) != "树高":
            continue
        if normalize(ws.cell(header_row, column + 1).value) != "株数":
            continue
        name = normalize(merged_value(ws, header_row - 1, column))
        height_coord = ws.cell(first_row, column).coordinate
        dbh_coord = ws.cell(first_row, dbh_column).coordinate
        params = None
        for formula_cell in ws[first_row]:
            if isinstance(formula_cell.value, str) and formula_cell.value.startswith("="):
                params = formula_parameters(formula_cell.value, dbh_coord, height_coord)
                if params:
                    break
        if not name or not params:
            raise WorkbookError(f"样地表树种 {name or get_column_letter(column)} 缺少可识别的材积公式")
        species[name] = params

    cut = None
    for column in range(1, ws.max_column):
        if normalize(merged_value(ws, header_row - 1, column)) != "采伐":
            continue
        if normalize(ws.cell(header_row, column).value) != "株数":
            continue
        count_letter = get_column_letter(column)
        for row in diameter_rows:
            formula = ws.cell(row, column + 1).value
            if not isinstance(formula, str):
                continue
            match = re.match(
                rf"^=(?P<a>{NUMBER})\*{count_letter}{row}\^(?P<exponent>{NUMBER})$",
                formula.replace(" ", ""), re.IGNORECASE,
            )
            if match:
                cut = {
                    "a": float(match.group("a")),
                    "exponent": float(match.group("exponent")),
                    "formula": formula,
                }
                break
        if cut:
            break
    if not cut:
        raise WorkbookError("样地表未找到采伐蓄积公式")

    area_factor = 15.0
    for row in ws.iter_rows():
        if any(normalize(cell.value) == "保留公顷蓄积" for cell in row):
            for cell in row:
                if isinstance(cell.value, str) and cell.value.startswith("="):
                    factors = re.findall(rf"\*({NUMBER})(?:$|[^0-9.])", cell.value)
                    if factors:
                        area_factor = float(factors[-1])
    return {
        "diameters": diameters,
        "species": species,
        "cut": cut,
        "area_factor": area_factor,
        "source_sheet": ws.title,
    }


def survey_species(record_species, params):
    """调查页要显示的树种：参数「调查树种」非空就固定用它，否则按树种组成拆分。

    「不按树种组成拆分」的场景（同一小班混交、组成写不准、外业只按四大类点数）由参数兜底，
    而不是改数据：组成原文仍留在 fields.composition，导出/列表照旧可追溯。
    固定树种没有组成系数，coefficient 置 None —— 界面只显示树种名，不给外业看「9云南松」。
    """
    fixed = (params or {}).get("调查树种") or []
    if not fixed:
        return record_species
    return [{"name": name, "coefficient": None} for name in fixed]


def apply_species_aliases(schema, aliases):
    """把参数「树种公式代用」落进 schema：树种名保留，a/b/c 借目标树种，并记 borrowed_from。

    C13 禁的是「静默套用」：木荷（山茶科）不在省级 39 个材积式代码里，给不出自己的 a/b/c，
    现场只能借阔叶类通用式。借可以，但必须由人写在参数表里，且导出时能说明白借的是谁——
    `borrowed_from` 就是那条可追溯的线，导出表按它打印「木荷→其他阔叶」。

    代用只复制 a/b/c 与取整位数，不复制公式原文：公式里的单元格坐标属于目标树种那一列，
    抄过来是错的；单株材积一律按 a×D^b×H^c 现算（calculations.unit_volume）。
    """
    for name, target in (aliases or {}).items():
        source = schema["species"].get(target)
        if source is None:
            raise WorkbookError(
                f"树种公式代用 {name}={target}：代用目标在样地表里没有材积公式"
            )
        if name in schema["species"]:
            raise WorkbookError(
                f"树种公式代用 {name}={target}：{name} 在样地表已有材积公式，不需要代用"
            )
        schema["species"][name] = {
            "a": source["a"],
            "b": source["b"],
            "c": source["c"],
            "digits": source["digits"],
            "formula": "",
            "borrowed_from": target,
        }
    return schema


def parse_workbook(path):
    path = Path(path)
    try:
        wb = load_workbook(path, data_only=False)
    except Exception as exc:
        raise WorkbookError(f"无法读取 Excel：{exc}") from exc
    if not wb.worksheets:
        raise WorkbookError("工作簿没有 sheet")
    first = wb.worksheets[0]
    if find_param_sheet(wb) is first:
        raise WorkbookError(
            "第一个 sheet 是「程序参数」；第一个 sheet 必须是调查基础数据（C12），"
            "请把程序参数放到后面的 sheet"
        )
    # 唯一ID列可能不是「小班号」：先只读取列名，才能定位表头；校验仍只发生在下面
    # parse_program_params（一条配置只报一次，且带 Excel 行号）（v1.8.8）
    try:
        id_hint = peek_param_value(wb, "唯一ID列")
    except ParamError as exc:
        raise WorkbookError(str(exc)) from exc
    records, fields, headers = parse_base_rows(first, id_column=id_hint)
    schema = parse_plot_schema(wb)
    try:
        params = parse_program_params(wb, headers, species_choices=list(schema["species"]))
    except ParamError as exc:
        raise WorkbookError(str(exc)) from exc
    # 代用必须在 missing 校验之前落地：data 里出现木荷时，它靠这条映射才算「有公式」
    apply_species_aliases(schema, params.get("树种公式代用"))
    available = set(schema["species"])
    missing = sorted({item["name"] for row in records for item in row["species"]} - available)
    if missing:
        raise WorkbookError(f"样地表缺少树种公式：{', '.join(missing)}")
    return {"records": records, "fields": fields, "schema": schema, "params": params,
            # 覆盖更新用它的值对齐；默认小班号（v1.8.8）
            "id_column": params.get("唯一ID列") or "小班号"}
