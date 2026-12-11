import math
from decimal import Decimal, ROUND_HALF_UP


def round_half_up(value, digits=3):
    quantum = Decimal("1").scaleb(-digits)
    return float(Decimal(str(value)).quantize(quantum, rounding=ROUND_HALF_UP))


def unit_volume(params, dbh, height):
    if height is None or height <= 0:
        return 0.0
    value = params["a"] * (dbh ** params["b"]) * (height ** params["c"])
    return round_half_up(value, params.get("digits", 3))


def diameter_volume(params, dbh, height, count):
    if not count:
        return 0.0
    return round_half_up(unit_volume(params, dbh, height) * count, 3)


def cutting_volume(params, count):
    if not count:
        return 0.0
    return params["a"] * (count ** params["exponent"])


def allocate_cut_by_diameter(trees, cut, schema, visible_species):
    """采伐只按径阶记株数（没有树种维度），这里把每个径阶的采伐株数按该径阶内
    各树种的株数比例分摊到树种，供「抚育后树种组成」使用。

    同径阶只有一个树种时精确；混交径阶按株数近似（与作业设计按株数控制强度的做法一致）。
    该径阶调查株数为 0 却有采伐株数时无法分摊，直接跳过（不凭猜测归户）。
    """
    allocation = {}
    for dbh in schema["diameters"]:
        key = str(dbh)
        counts = {}
        total = 0
        for name in visible_species:
            value = int(((trees.get(name) or {}).get(key) or {}).get("count") or 0)
            counts[name] = value
            total += value
        cut_count = int(cut.get(key) or 0)
        if not cut_count or total <= 0:
            continue
        for name, value in counts.items():
            if not value:
                continue
            allocation.setdefault(name, {})[key] = cut_count * value / total
    return allocation


def composition_ten(species_volume):
    """蓄积凑十法：各树种蓄积占比 ×10 → 四舍五入到整数 → 合计修正为 10，
    按蓄积降序拼成「9云南松1其他阔叶」。占比被舍成 0 的树种不出现。
    """
    positive = {name: value for name, value in species_volume.items() if value and value > 0}
    total = sum(positive.values())
    if total <= 0:
        return ""
    parts = {
        name: int(round_half_up(value / total * 10, 0))
        for name, value in positive.items()
    }
    ordered = sorted(parts, key=lambda name: (-positive[name], name))
    diff = 10 - sum(parts.values())
    if diff > 0:
        parts[ordered[0]] += diff
    elif diff < 0:
        remaining = -diff
        for name in ordered:
            while remaining and parts[name] > 1:
                parts[name] -= 1
                remaining -= 1
            if not remaining:
                break
    return "".join(f"{parts[name]}{name}" for name in ordered if parts[name] > 0)


def order_species_by_after(species, after_volumes):
    """调查页列顺序 = 作业后蓄积降序（与「抚育后树种组成」同一依据）。

    只按**已保存**数据在 GET 详情时排一次，录入/保存过程中绝不重排——列顺序随打随变
    会让外业找不到刚才那一列，是比「顺序不够漂亮」严重得多的体验事故（C23）。
    蓄积全为 0（新样地、没填树高）时回退到树种组成系数降序（设计表 9云南松1其他阔叶
    就是权威顺序），再回退到参数字面顺序。
    """
    totals = {name: float((after_volumes or {}).get(name) or 0.0) for name in after_volumes or {}}
    if any(value > 0 for value in totals.values()):
        # 蓄积并列（含都为 0 的树种）时保持参数字面顺序，避免「没填的树种被按名字重排」
        index = {item["name"]: position for position, item in enumerate(species)}
        return sorted(
            species,
            key=lambda item: (-totals.get(item["name"], 0.0), index[item["name"]]),
        )
    if any(item.get("coefficient") is not None for item in species):
        index = {item["name"]: position for position, item in enumerate(species)}
        return sorted(
            species,
            key=lambda item: (-(item.get("coefficient") or 0), index[item["name"]]),
        )
    return list(species)


SLOT_COUNT = 3


def normalize_slots(stored, default_order, candidates, required=(), min_size=SLOT_COUNT):
    """调查页的树种槽位（v1.7 / v1.7.1）。

    槽位数不是死 3：**首次固化时**若该班已有 N 个树种填过数据，槽位就扩到 N
    （老样地在 v1.6 时代可能填了 4 个树种，硬砍成 3 列会让第 4 个树种的株数/蓄积
    从汇总里凭空消失）。用户手动设过槽位之后一律尊重用户选择，不再强行拉回。

    required 按 default_order 过滤，保证列序稳定（set 迭代无序会让列随机跳）。
    """
    allowed = set(candidates)
    needed = [name for name in default_order
              if name in set(required) and name in allowed]
    size = max(SLOT_COUNT, min_size)
    configured = isinstance(stored, list) and len(stored) >= SLOT_COUNT
    slots = []
    seen = set()
    for name in (stored or []):
        if isinstance(name, str) and name in allowed and name not in seen:
            slots.append(name)
            seen.add(name)
        else:
            slots.append(None)
    if not configured:
        # 首次固化：有数据的树种全部进来，槽位数随之下限抬高
        size = max(size, len(needed))
        for name in needed:
            if name in seen:
                continue
            if None in slots:
                slots[slots.index(None)] = name
            else:
                slots.append(name)
            seen.add(name)
    for name in default_order:
        if len(slots) >= size:
            break
        if name in allowed and name not in seen:
            slots.append(name)
            seen.add(name)
    while len(slots) < size:
        slots.append(None)
    return slots


def calculate_summary(survey, schema, visible_species, area=None):
    """统计区口径（v1.8.6 起，以「活立木 + 采伐 = 伐前」为基准）。

    外业每木检尺记的是**保留下来的活立木**，采伐木另在「采伐」栏按径阶记株数；
    因此样地株数（伐前）= 活立木株数 + 采伐株数，保留株数就是活立木株数。
    不能用「样地株数 = 活立木」再减采伐（那会把保留株数算小一截，株数强度也偏高：
    实测 YJ-1720 样地 2 活立木 98 / 采伐 23，正确强度 23÷121=19.01%，与小班设计 19% 一致，
    旧口径 23÷98=23.47% 与小班对不上）。
    """
    trees = survey.get("trees", {})
    cut = survey.get("cut", {})
    species_totals = {}
    standing_count = 0        # 活立木（= 保留）株数
    weighted_dbh_squares = 0.0
    standing_volume = 0.0

    for name in visible_species:
        params = schema["species"][name]
        rows = trees.get(name, {})
        count = 0
        volume = 0.0
        for dbh in schema["diameters"]:
            key = str(dbh)
            values = rows.get(key, {})
            row_count = int(values.get("count") or 0)
            height = values.get("height")
            row_volume = diameter_volume(params, dbh, height, row_count)
            count += row_count
            volume += row_volume
            standing_count += row_count
            weighted_dbh_squares += row_count * dbh * dbh
        volume = round_half_up(volume, 3)
        standing_volume += volume
        species_totals[name] = {"count": count, "volume": volume}

    cut_count = 0
    cut_volume = 0.0
    for dbh in schema["diameters"]:
        count = int(cut.get(str(dbh)) or 0)
        cut_count += count
        cut_volume += cutting_volume(schema["cut"], count)
        # 采伐木也是伐前样地里的树，平均胸径按伐前总体算，采伐径阶的株数同样进加权
        weighted_dbh_squares += count * dbh * dbh

    # 抚育后 = 伐前 − 按径阶株数比例分摊到树种的采伐量。
    # 采伐蓄积的分母口径仍是工作簿的采伐公式（cut_volume），与树种组成分摊口径分开，
    # 两条强度的分子因此可对上设计表；组成只用于展示「作业后各树种占比」。
    allocation = allocate_cut_by_diameter(trees, cut, schema, visible_species)
    species_after = {}
    allocated_cut_volume = 0.0
    for name in visible_species:
        params = schema["species"][name]
        rows = trees.get(name, {}) or {}
        after_count = species_totals[name]["count"]
        after_volume = species_totals[name]["volume"]
        allocated_count = 0.0
        species_cut_volume = 0.0
        for key, share in (allocation.get(name) or {}).items():
            height = (rows.get(key) or {}).get("height")
            unit = unit_volume(params, float(key), height)
            allocated_count += share
            species_cut_volume += unit * share
            after_count -= share
            after_volume -= unit * share
        allocated_cut_volume += species_cut_volume
        species_after[name] = {
            "count": round_half_up(after_count, 2),
            "volume": round_half_up(after_volume, 3),
            "cut_count": round_half_up(allocated_count, 2),
            "cut_volume": round_half_up(species_cut_volume, 3),
        }

    factor = schema.get("area_factor", 15.0)
    cut_volume = round_half_up(cut_volume, 3)
    allocated_cut_volume = round_half_up(allocated_cut_volume, 3)
    # 伐前 = 活立木（保留）+ 采伐。统计区「样地株数」「每公顷株数/蓄积」「平均胸径」
    # 与两项强度全部按伐前口径，才能和设计总表的「小班株数/株数强度」对得上。
    pre_cut_count = standing_count + cut_count
    pre_cut_volume = round_half_up(standing_volume + allocated_cut_volume, 3)
    return {
        "species": species_totals,
        # 活立木 = 外业每木检尺录入的株数，也就是采伐后保留的株数
        "standing_count": standing_count,
        "standing_volume": round_half_up(standing_volume, 3),
        # 「样地株数」「样地蓄积」= 伐前（活立木 + 采伐）
        "pre_cut_count": pre_cut_count,
        "pre_cut_volume": pre_cut_volume,
        "plot_count": pre_cut_count,
        "total_volume": pre_cut_volume,
        "average_dbh": math.sqrt(weighted_dbh_squares / pre_cut_count) if pre_cut_count else 0.0,
        "per_hectare_count": round_half_up(pre_cut_count * factor, 3),
        "per_hectare_volume": round_half_up(pre_cut_volume * factor, 3),
        "cut_count": cut_count,
        "cut_volume": cut_volume,
        # 样地口径采伐蓄积：Σ(采伐株数 × 该径阶单株材积)，与伐前蓄积同源、可勾稽。
        # 工作簿的采伐公式 a·n^exponent 是按「小班采伐株数」标定的幂函数，样地只采几株时
        # 会严重低估（实测 5 株只剩 0.005 m³，蓄积强度 0.2%），故强度不能用它。
        "plot_cut_volume": allocated_cut_volume,
        # 作业后（采伐后保留）每亩株数 = 活立木株数折算，1 公顷 = 15 亩
        "remaining_count": standing_count,
        "per_mu_count_after": round_half_up(standing_count * factor / 15, 1),
        # 强度保留 2 位，分母一律是伐前（v1.8.6）：
        #   株数强度 = 采伐株数 ÷ (活立木 + 采伐株数)；蓄积强度 = 采伐蓄积 ÷ (活立木 + 采伐蓄积)
        "count_intensity": round_half_up(cut_count / pre_cut_count * 100, 2) if pre_cut_count else 0.0,
        "volume_intensity": round_half_up(allocated_cut_volume / pre_cut_volume * 100, 2) if pre_cut_volume else 0.0,
        # 小班采伐株数 = 每亩采伐株数 × 小班面积（亩）；样地面积 = 15/area_factor 亩，缺面积时为 None
        "small_class_cut_count": (
            round_half_up(cut_count * factor / 15 * float(area), 0) if area else None
        ),
        "species_after": species_after,
        "allocated_cut_volume": allocated_cut_volume,
        "composition_after": composition_ten({name: item["volume"] for name, item in species_after.items()}),
    }


def survey_view(survey, schema, visible_species):
    """把已存调查数据投影成「当前树种 × 固定胸径」的完整骨架（缺失补 0，DB 原文不动）。

    为什么在读取时补：v1.6 参数「调查树种」把调查列固定成 4 种后，老样地存下来的 trees 只有
    原树种组成里的树种，前端按新列读 `trees['油杉']['6']` 就会 undefined 崩页
    （线上表现「Cannot read properties of undefined (reading '6')」）。
    这里统一补齐，连缓存了旧版 JS 的 WebView 也不会再撞空指针；保存时前端回传的就是完整结构。
    只投影不落库：参数改回去，原数据仍原样可读。
    """
    trees = (survey or {}).get("trees") or {}
    cut_source = (survey or {}).get("cut") or {}
    view = {"trees": {}, "cut": {}}
    for name in visible_species:
        rows = trees.get(name) or {}
        view["trees"][name] = {}
        for dbh in schema["diameters"]:
            values = rows.get(str(dbh)) or {}
            view["trees"][name][str(dbh)] = {
                "height": values.get("height"),
                "count": int(values.get("count") or 0),
            }
    for dbh in schema["diameters"]:
        view["cut"][str(dbh)] = int(cut_source.get(str(dbh)) or 0)
    return view


def haversine_distance(points):
    distance = 0.0
    for previous, current in zip(points, points[1:]):
        lat1, lon1 = math.radians(previous["lat"]), math.radians(previous["lng"])
        lat2, lon2 = math.radians(current["lat"]), math.radians(current["lng"])
        dlat, dlon = lat2 - lat1, lon2 - lon1
        value = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
        # 对跖点附近浮点会算出 1+1e-16，sqrt(负数) 直接 ValueError（保存轨迹 500）。
        # 公式本身取值域是 [0,1]，这里夹到域内，不改变正常点位的距离。
        value = min(1.0, max(0.0, value))
        distance += 6371000 * 2 * math.atan2(math.sqrt(value), math.sqrt(1 - value))
    return distance
