#!/usr/bin/env python3
"""
从关键帧中 OCR 识别原神角色+武器信息。

策略:
  - 左上角 "元素/名字" → 只用来判断"这是角色面板"（宽松匹配）
  - 右侧大字独立角色名 → 用来确定是哪个角色（高精度匹配）
  - 右侧武器名 → 模糊匹配查表
  - 按角色首次出现的帧切分段，段内武器归当前角色

依赖: rapidocr-onnxruntime, python-Levenshtein, pillow
"""

import json
import logging
import re
from pathlib import Path
from typing import Optional

logger = logging.getLogger("frame_ocr")

# ============================================================
# 数据加载
# ============================================================

_DATA_PATH = Path(__file__).parent / "genshin_data.json"

_data: Optional[dict] = None
_char_map: dict[str, str] = {}
_weapon_map: dict[str, str] = {}
_artifact_map: dict[str, str] = {}
_constellation_map: dict[str, list] = {}
_traveler_entries: list = []
_char_info: dict[str, dict] = {}  # {中文名: {rank, weapon_type, element}}
# character.json 中的中文名 → genshin_data 的规范名（仅处理不一致的）
_CHAR_NAME_ALIAS: dict[str, str] = {"瓦雷莎": "瓦蕾莎", "达达利亚": "公子"}
_hue_candidates: dict = {}  # {(元素中文, 武器类型中文): [角色名列表]}
# character.json Weapon/Element 枚举 → 中文
_WEAPON_EN_TO_CN = {"WEAPON_SWORD_ONE_HAND": "单手剑", "WEAPON_CATALYST": "法器", "WEAPON_CLAYMORE": "双手剑", "WEAPON_BOW": "弓", "WEAPON_POLE": "长柄武器"}
_ELEMENT_EN_TO_CN = {"Pyro": "火", "Hydro": "水", "Electro": "雷", "Cryo": "冰", "Anemo": "风", "Geo": "岩", "Dendro": "草"}
# Hue → 元素: (min, max, 元素名)
_HUE_RANGES = [(0, 15, "火"), (16, 35, "岩"), (36, 65, "草"), (66, 92, "风"), (93, 101, "冰"), (102, 120, "水"), (121, 180, "雷")]
_elements = ["火", "水", "雷", "冰", "风", "岩", "草"]
# S1 噪声词：含这些词的是圣遗物属性描述，不是角色面板的"元素/名字"
_S1_NOISE = ["伤害加成", "抗性", "充能效率", "元素充能", "物理伤害"]

# 面板关键词（模块级，供 _check_panel_frame 使用）
PANEL_KEYWORDS = ["属性", "武器", "圣遗物", "命之座", "天赋", "资料"]

# 面板属性标签→数值映射（左半边标签，右边同行是数值）
_STAT_LABELS = {
    "生命值上限": "hp",
    "攻击力": "atk",
    "防御力": "def",
    "元素精通": "em",
    "暴击率": "crit_rate",
    "暴击伤害": "crit_dmg",
    "元素充能效率": "er",
}
_SPLIT_STATS = {"hp", "atk", "def"}  # 白值+绿值格式

# 属性标签中英文对照
STAT_LABELS_CN = {
    "hp": "生命值", "atk": "攻击力", "def": "防御力",
    "em": "元素精通", "crit_rate": "暴击率", "crit_dmg": "暴击伤害", "er": "元素充能效率",
}

def stats_to_labels(stats: dict, use_cn: bool = True) -> dict:
    """将 stats 的英文 key 转中文，use_cn=False 保持英文"""
    if not use_cn:
        return {k: v for k, v in stats.items() if k != "_ts"}
    return {STAT_LABELS_CN.get(k, k): v for k, v in stats.items() if k != "_ts"}
def _load():
    global _data, _char_map, _weapon_map, _artifact_map, _constellation_map, _traveler_entries, _char_info, _hue_candidates
    if _data is None:
        _data = json.loads(_DATA_PATH.read_text(encoding="utf-8"))
        for canonical, aliases in _data.get("characters", {}).items():
            # OCR 只用规范名，不要别名（"水神"之类不会出现在角色面板上）
            _char_map[canonical] = canonical
        # 补充已知的 OCR 误读纠正
        _char_map["伊湿英"] = "伊涅芙"
        _char_map["伊湿美"] = "伊涅芙"
        for canonical, aliases in _data.get("weapons", {}).items():
            for a in aliases:
                _weapon_map[a] = canonical

    # 加载 artifact.json
    if not _artifact_map:
        _ARTIFACT_PATH = Path(__file__).parent / "artifact.json"
        try:
            artifact_data = json.loads(_ARTIFACT_PATH.read_text(encoding="utf-8"))
            for entry in artifact_data.values():
                for set_entry in entry.get("Set", {}).values():
                    zh = set_entry.get("Name", {}).get("Zh", "")
                    if zh:
                        _artifact_map[zh] = zh
        except Exception:
            pass

    # 加载命座/技能名
    if not _constellation_map:
        _CONST_PATH = Path(__file__).parent / "avatar_constellation_skill_names.json"
        try:
            const_data = json.loads(_CONST_PATH.read_text(encoding="utf-8"))
            for entry in const_data:
                name = entry["name"]
                if name == "旅行者":
                    _traveler_entries.append({
                        "id": entry["id"],
                        "constellationNames": [_clean(cn) for cn in entry["constellationNames"]],
                    })
                else:
                    _constellation_map[name] = [_clean(cn) for cn in entry["constellationNames"]]
        except Exception:
            pass

    # 加载 character.json → _char_info（星级/武器类型/元素）
    if not _char_info:
        _CHAR_PATH = Path(__file__).parent / "character.json"
        try:
            char_data = json.loads(_CHAR_PATH.read_text(encoding="utf-8"))
            for entry in char_data.values():
                zh = entry.get("Zh", "")
                if not zh:
                    continue
                rank_raw = entry.get("Rank", "")
                rarity = 5 if "ORANGE" in rank_raw else (4 if "PURPLE" in rank_raw else 0)
                _char_info[zh] = {
                    "rarity": rarity,
                    "weapon_type": entry.get("Weapon", ""),
                    "element": entry.get("Element", ""),
                }
                # 构建底色兜底候选索引: (元素, 武器类型) → [角色名]
                elem_cn = _ELEMENT_EN_TO_CN.get(entry.get("Element", ""))
                wp_cn = _WEAPON_EN_TO_CN.get(entry.get("Weapon", ""))
                if elem_cn and wp_cn:
                    key = (elem_cn, wp_cn)
                    if key not in _hue_candidates:
                        _hue_candidates[key] = []
                    if zh not in _hue_candidates[key]:
                        _hue_candidates[key].append(zh)
        except Exception:
            pass


# ============================================================
# RapidOCR
# ============================================================

_ocr = None


def _get_ocr():
    global _ocr
    if _ocr is None:
        from rapidocr_onnxruntime import RapidOCR
        _ocr = RapidOCR(box_thresh=0.3, text_score_thresh=0.4)
        logger.info("RapidOCR 已加载")
    return _ocr


def ocr_frame(image_path: str) -> list[dict]:
    """全帧 OCR → [{text, bbox, confidence}]"""
    ocr = _get_ocr()
    try:
        results, _ = ocr(str(image_path))
    except Exception:
        logger.warning("OCR 失败: %s", Path(image_path).name)
        return []
    if not results:
        return []
    return [{"text": r[1], "bbox": r[0], "confidence": r[2]} for r in results]


# ============================================================
# 区域判断
# ============================================================

def _bbox_center(bbox) -> tuple[float, float]:
    xs = [p[0] for p in bbox]
    ys = [p[1] for p in bbox]
    return sum(xs) / 4, sum(ys) / 4


def _in_left(bbox, img_w, img_h) -> bool:
    return _bbox_center(bbox)[0] < img_w * 0.5


def _in_top_right(bbox, img_w, img_h) -> bool:
    cx, cy = _bbox_center(bbox)
    return cx >= img_w * 0.5 and cy < img_h * 0.5


def _in_weapon_area(bbox, img_w, img_h) -> bool:
    """武器名在右半区，y 在 40~h/4 之间（排除顶部播放器弹幕）"""
    cx, cy = _bbox_center(bbox)
    return cx >= img_w * 0.5 and 40 <= cy < img_h * 0.25


# ============================================================
# 模糊匹配
# ============================================================

def _lcs_score(a: str, b: str) -> float:
    """最长公共子序列相似度: lcs_len / max(len(a), len(b))"""
    if not a or not b:
        return 0.0
    n, m = len(a), len(b)
    # 滚动数组优化
    prev = [0] * (m + 1)
    for i in range(1, n + 1):
        curr = [0] * (m + 1)
        for j in range(1, m + 1):
            if a[i - 1] == b[j - 1]:
                curr[j] = prev[j - 1] + 1
            else:
                curr[j] = max(prev[j], curr[j - 1])
        prev = curr
    return prev[m] / max(n, m)


def lcs_match(text: str, candidates: dict[str, str], threshold: float = 0.5) -> tuple[Optional[str], float]:
    """LCS 模糊匹配（用于长命座名），返回 (标准名, 相似度)。"""
    text = text.strip()
    if not text:
        return None, 0.0
    best_match, best_score = None, 0.0
    for alias, canonical in candidates.items():
        score = _lcs_score(text, alias)
        if score > best_score:
            best_score = score
            best_match = canonical
    return (best_match, best_score) if best_score >= threshold else (None, best_score)


def fuzzy_match(text: str, candidates: dict[str, str], threshold: float = 0.75) -> tuple[Optional[str], float]:
    """Levenshtein 距离模糊匹配 → (标准名, 相似度)"""
    from Levenshtein import distance as lev_dist

    text = text.strip()
    if not text:
        return None, 0.0

    best_match = None
    best_score = 0.0

    for alias, canonical in candidates.items():
        a, b = text.lower(), alias.lower()
        if a == b:
            return canonical, 1.0
        if a in b or b in a:
            score = min(len(a), len(b)) / max(len(a), len(b))
            if score > best_score:
                best_score = score
                best_match = canonical
        max_len = max(len(a), len(b))
        dist = lev_dist(a, b)
        score = 1.0 - dist / max_len
        if score > best_score:
            best_score = score
            best_match = canonical

    return (best_match, best_score) if best_score >= threshold else (None, best_score)


# ============================================================
# 角色名识别 — 右侧大字独立匹配
# ============================================================

def _get_element_for_char(name: str) -> Optional[str]:
    """查角色元素，用于模糊匹配时的元素破开平局"""
    _load()
    if _data is None:
        return None
    return (_data.get("character_elements") or {}).get(name)


def _lookup_char_info(name: str) -> dict:
    """查 _char_info，处理名称差异（瓦蕾莎→瓦雷莎，公子→达达利亚）"""
    _load()
    if name in _char_info:
        return _char_info[name]
    for cjson_name, gdata_name in _CHAR_NAME_ALIAS.items():
        if name == gdata_name and cjson_name in _char_info:
            return _char_info[cjson_name]
    return {}


def _detect_hue_element(frame_path: str, img_w: int = 0, img_h: int = 0):
    """从面板底色 Hue 判断元素，返回 (元素名, H_raw, V_raw)。"""
    import cv2, numpy as np
    _ = cv2.imread(frame_path)
    if _ is None:
        return None, None, None
    h, w = _.shape[:2]
    roi = _[int(h * 0.25):int(h * 0.75), int(w * 0.55):int(w * 0.75)]
    mean_bgr = roi.mean(axis=(0, 1))
    hsv = cv2.cvtColor(np.uint8([[mean_bgr]]), cv2.COLOR_BGR2HSV)[0, 0]
    hue_raw, val_raw = hsv[0], hsv[2]
    for lo, hi, elem in _HUE_RANGES:
        if lo <= hue_raw <= hi:
            return elem, hue_raw, val_raw
    return None, hue_raw, val_raw


def extract_element_name(ocr_results: list[dict], img_w: int = 0, img_h: int = 0) -> Optional[str]:
    """
    仅从左上角 "元素/名字" 中提取角色名（策略 1 单独抽取）。
    用于武器帧交叉验证。利用 S1 中的元素信息破开平局。
    """
    _load()
    best = None
    best_score = 0.0

    for r in ocr_results:
        if img_w > 0 and not _in_left(r["bbox"], img_w, img_h):
            continue
        text = r["text"].strip()
        detected_elem = next((e for e in _elements if e in text), None)
        if not detected_elem:
            continue
        if any(kw in text for kw in _S1_NOISE):
            continue
        # 不要求分隔符，从文本中提取所有可能的角色名子串并匹配
        cleaned = _clean(text)
        for name_part, canonical, score in _scan_name_parts(cleaned, detected_elem):
            if not canonical:
                continue
            char_elem = _get_element_for_char(canonical)
            if char_elem and char_elem != detected_elem:
                score *= 0.5
            if score > best_score:
                best_score = score
                best = canonical

    if best_score < _MIN_NAME_SCORE:
        return None
    return best


def _scan_name_parts(text: str, detected_elem: Optional[str] = None) -> list[tuple[str, str, float]]:
    """从含噪音文本中提取角色名候选。尝试整体匹配、子串匹配、OCR纠错"""
    _load()
    results = []
    cn, sc = fuzzy_match(text, _char_map, threshold=0.0)
    if cn:
        results.append((text, cn, sc))
    alt = _normalize_name(text)
    if alt and alt != cn:
        results.append((text, alt, 0.25))
    # 子串匹配：去掉首字符可能消除 OCR 噪音
    for s in range(1, min(3, len(text))):
        sub = text[s:]
        cn2, sc2 = fuzzy_match(sub, _char_map, threshold=0.0)
        if cn2 and cn2 != cn:
            results.append((sub, cn2, sc2))
    # 仍无结果时尝试 OCR 纠错（元素+长度+公共字）
    if not results and detected_elem and len(text) >= 2:
        corrected = _ocr_correction(text, detected_elem)
        if corrected:
            results.append((text, corrected, 0.35))  # 低于常规匹配但高于阈值
    return results

def _clean(text: str) -> str:
    return re.sub(r"[\s\W_]", "", text)


def _normalize_name(raw_name: str) -> Optional[str]:
    """把 OCR 原始文本规范化到字典里的角色名。不在字典的找最接近的替代。"""
    _load()
    # 先检查精确匹配
    if raw_name in _char_map:
        return _char_map[raw_name]
    # 模糊匹配，低阈值
    return fuzzy_match(raw_name, _char_map, threshold=0.25)[0]


def _ocr_correction(raw_name: str, detected_elem: Optional[str] = None,
                    weapon_type: Optional[str] = None) -> Optional[str]:
    """
    OCR 纠错：读出来的名字不匹配角色表时，通过元素+武器类型反推。
    规则：同元素+同武器类型的角色中，找长度相同且至少有公共字的。
    例："伊湿英"(3字,第1字"伊") → 伊涅芙(3字,第1字"伊", 同元素同武器类型)
    """
    _load()
    if _data is None or not raw_name or not detected_elem:
        return None

    char_elems = _data.get("character_elements") or {}
    char_wts = _data.get("character_weapon_types") or {}
    name_len = len(raw_name)
    raw_chars = set(raw_name)

    candidates = []
    for name in _char_map.values():
        if name not in char_elems or name not in char_wts:
            continue
        if char_elems[name] != detected_elem:
            continue
        if weapon_type and char_wts[name] != weapon_type:
            continue
        if len(name) != name_len:
            continue
        # 至少有一个公共字
        if raw_chars & set(name):
            candidates.append(name)

    if len(candidates) == 1:
        logger.info("  🔧 OCR纠错: \"%s\"(%s/%s) → %s",
                     raw_name, detected_elem, weapon_type or "?", candidates[0])
        return candidates[0]
    elif len(candidates) > 1:
        # 多个候选取公共字最多的
        best = max(candidates, key=lambda n: len(raw_chars & set(n)))
        logger.info("  🔧 OCR纠错: \"%s\"(%s/%s) → %s (多候选:%s)",
                     raw_name, detected_elem, weapon_type or "?", best, candidates)
        return best
    return None


def extract_panel_stats(ocr_results: list[dict], img_w: int, img_h: int) -> dict:
    """
    属性提取：标签匹配选帧 + 固定位置取值
    HP, ATK, DEF, EM, gap, CR, CD, gap, gap, ER
    """
    import re
    result = {}
    _load()

    # ===== 标签匹配计数（用于选帧）=====
    LABEL_PATTERNS = [
        (["命值上限", "生命值上限", "生命值"], "hp"),
        (["攻击力", "击力"], "atk"),
        (["防御力", "防脚力", "脚力"], "def"),
        (["元素精通", "精通", "元素"], "em"),
        (["暴击率", "击率"], "crit_rate"),
        (["暴击伤害", "击伤害", "暴击伤", "伤图", "暴伤", "击伤图"], "crit_dmg"),
        (["元素充能效率", "充能效率", "充能"], "er"),
    ]
    label_hits = set()
    for r in ocr_results:
        cx = sum(p[0] for p in r["bbox"]) / 4
        if cx >= img_w * 0.45:
            continue
        text = r["text"].strip()
        for patterns, key in LABEL_PATTERNS:
            if key not in label_hits and any(p in text for p in patterns):
                label_hits.add(key)
                break
    # 标签命中数存作 _label_hits，不分门槛

    # ===== 右半区数值按行分组（固定位置取值）=====
    right_nums = []
    for r in ocr_results:
        cx = sum(p[0] for p in r["bbox"]) / 4
        if cx < img_w * 0.45:
            continue
        t = r["text"].strip()
        cleaned = re.sub(r'[^\d,.+%±]', '', t)
        if cleaned and re.search(r'\d', cleaned) and re.match(r'^[\d,.+%±]+$', cleaned):
            if r.get("confidence", 1.0) < 0.7:
                continue
            cy = sum(p[1] for p in r["bbox"]) / 4
            right_nums.append((cy, cx, cleaned))
    if not right_nums:
        return result
    right_nums.sort()
    rows, cur = [], [right_nums[0]]
    for n in right_nums[1:]:
        if n[0] - cur[-1][0] < 12:
            cur.append(n)
        else:
            rows.append(sorted(cur, key=lambda x: x[1]))
            cur = [n]
    if cur:
        rows.append(sorted(cur, key=lambda x: x[1]))

    rows = rows[:10]
    if len(rows) < 5:
        return result

    def _row_val(row):
        v = re.sub(r'[^0-9.%]', '', "".join(n[2] for n in row).replace(",", ""))
        v = v.replace('%', '')
        try:
            return float(v) if v else None
        except ValueError:
            return None

    def _row_has_pct(row):
        return any("%" in n[2] for n in row)

    # row1-3: HP, ATK, DEF
    for idx, key in enumerate(["hp", "atk", "def"]):
        if idx < len(rows):
            vals = [n[2] for n in rows[idx]]
            w, g = _parse_split_value(vals, key)
            if w is not None:
                result[key] = {"白值": w, "绿值": g or 0}

    # row4: EM, row5: 固定跳过(240)
    # row5带% → EM缺失默认0
    em_missing = (4 < len(rows) and _row_has_pct(rows[4]))
    if em_missing:
        result["em"] = 0.0
    elif 3 < len(rows) and not _row_has_pct(rows[3]):
        v = _row_val(rows[3])
        if v is not None:
            result["em"] = v

    # 带%的行: 前两个=CR/CD, 跳两行后=ER
    pct_start = 3 if em_missing else 4
    pct_rows = []
    for i in range(pct_start, len(rows)):
        if _row_has_pct(rows[i]):
            v = _row_val(rows[i])
            if v is not None:
                pct_rows.append((i, v))

    if len(pct_rows) >= 2:
        result["crit_rate"] = pct_rows[0][1]
        result["crit_dmg"] = pct_rows[1][1]
        cd_row = pct_rows[1][0]
        for i, val in pct_rows[2:]:
            if i >= cd_row + 3:
                result["er"] = val
                break

    # 用标签命中数作为结果质量标记（供Layer4选帧）
    result["_label_hits"] = len(label_hits)
    return result


def _parse_split_value(vals: list[str], key: str = "") -> tuple:
    """解析白值+绿值。按首位数拆白值位数，绿值在余下部分。"""
    import re
    white_val, green_val = None, None
    # 每个元素只取数字（处理中文乱码等）
    clean = [re.sub(r'[^0-9]', '', v) for v in vals]  # 数字以外全丢掉（含OCR误读的点）
    clean = [c for c in clean if c]
    if not clean:
        return None, None
    all_text = "".join(clean)
    if not all_text.isdigit():
        return None, None
    n = len(all_text)
    try:
        if len(clean) >= 2:
            white_val = int(clean[0])
            green_val = int(clean[1])
        else:
            first_digit = all_text[0]
            if key == "hp":
                w_len = 5 if first_digit in "12" else 4
            else:  # atk, def
                w_len = 4 if first_digit == "1" else 3
            white_val = int(all_text[:w_len])
            green_val = int(all_text[w_len:]) if all_text[w_len:] else 0
    except (ValueError, IndexError):
        pass
    return white_val, green_val


def extract_character_name(ocr_results: list[dict], img_w: int = 0, img_h: int = 0) -> Optional[str]:
    """
    从 OCR 结果中提取角色名。两个策略独立执行：
      策略 1 — 左上角 "元素/名字" 格式（小字，可能被水印遮挡）
      策略 2 — 右上角独立大字角色名（不受水印影响）
    两个策略的候选一起排序，取最高分。
    """
    _load()
    candidates = []  # [(raw_name, canonical_name, score)]

    # 策略 1: 左上角 "元素+角色名"（不要求特定分隔符）
    # 水印遮挡时此策略可能无结果，静默跳过
    for r in ocr_results:
        if img_w > 0 and not _in_left(r["bbox"], img_w, img_h):
            continue
        text = r["text"].strip()
        detected_elem = next((e for e in _elements if e in text), None)
        if not detected_elem:
            continue
        if any(kw in text for kw in _S1_NOISE):
            continue
        cleaned = _clean(text)
        for name_part, canonical, score in _scan_name_parts(cleaned, detected_elem):
            char_elem = _get_element_for_char(canonical)
            if char_elem and char_elem != detected_elem:
                score *= 0.5
            if canonical and score > 0:
                candidates.append((name_part, canonical, score))

    # 策略 2: 右上角独立角色名（大字，不受水印影响）
    # 阈值 0.55 — 低于此值的匹配来自战斗文字噪音
    # 要求至少含一个中文，过滤纯数字/字母（如"97.4%"→久岐忍）
    for r in ocr_results:
        if img_w > 0 and not _in_top_right(r["bbox"], img_w, img_h):
            continue
        text = _clean(r["text"])
        if len(text) < 1:
            continue
        if not any('一' <= c <= '鿿' for c in text):
            continue
        char_name, score = fuzzy_match(text, _char_map, threshold=0.55)
        if char_name:
            candidates.append((text, char_name, score))

    if not candidates:
        return None
    candidates.sort(key=lambda x: -x[2])
    best_name, best_score = candidates[0][1], candidates[0][2]
    if best_score < _MIN_NAME_SCORE:
        return None
    return best_name


def _has_s2_name(ocr_results: list[dict], img_w: int = 0, img_h: int = 0) -> bool:
    """检查帧上是否有策略2（右上大字角色名）命中——这些是角色概览帧，不展示武器/属性/命座"""
    _load()
    for r in ocr_results:
        if img_w > 0 and not _in_top_right(r["bbox"], img_w, img_h):
            continue
        text = _clean(r["text"])
        if len(text) < 1:
            continue
        if not any('一' <= c <= '鿿' for c in text):
            continue
        char_name, score = fuzzy_match(text, _char_map, threshold=0.55)
        if char_name:
            return True
    return False


def _extract_level_from_top_right(results: list[dict], img_w: int, img_h: int) -> Optional[int]:
    """右上角检测等级数字。OCR读出的'等级90/90'是同一文本框，先同框提取，找不到再角色名下方找。"""
    tr_results = [(r, _bbox_center(r["bbox"])) for r in results
                  if img_w > 0 and _in_top_right(r["bbox"], img_w, img_h)]
    if not tr_results:
        return None
    tr_results.sort(key=lambda x: x[1][1])

    # 策略A：找含"等级"/"Lv"的文本框，"等级90/90"格式取/前的数字
    for r, _ in tr_results:
        t = r["text"]
        if "等级" in t or "Lv" in t or "lv" in t or "LV" in t:
            # 优先解析 "等级90/90" 格式：取 / 前的数字
            digits = None
            before_slash = t.split("/")[0] if "/" in t else t
            digits = ''.join(c for c in before_slash if c.isdigit())
            if not digits:
                continue
            if digits[0] == '1':
                digits = digits[:3]
            else:
                digits = digits[:2]
            try:
                lv = int(digits)
                if 1 <= lv <= 100:
                    return lv
            except ValueError:
                continue
            break

    # 策略B：角色名下方找数字
    char_y = None
    for r, (cx, cy) in tr_results:
        text = _clean(r["text"])
        if len(text) >= 1 and any('一' <= c <= '鿿' for c in text):
            cn, sc = fuzzy_match(text, _char_map, threshold=0.4)
            if cn or sc > 0.3:
                char_y = cy
                break
    for r, (cx, cy) in tr_results:
        if char_y is not None and cy <= char_y:
            continue
        digits = ''.join(c for c in r["text"] if c.isdigit())
        if not digits:
            continue
        if digits[0] == '1':
            digits = digits[:3]
        else:
            digits = digits[:2]
        try:
            lv = int(digits)
            if 1 <= lv <= 100:
                return lv
        except ValueError:
            continue
    return None


def _extract_refinement(results: list[dict], img_w: int, img_h: int) -> Optional[int]:
    """右半区三等分取中间，检测精炼等级 '精炼N阶'。OCR可能把精读成清、数字漏读。"""
    import re
    for r in results:
        cx, cy = _bbox_center(r["bbox"])
        if cx < img_w * 0.5:
            continue
        if cy < img_h / 3 or cy >= img_h * 2 / 3:
            continue
        t = r["text"]
        # 标准: 精炼1阶, OCR误读: 清炼1阶, 漏数字: 清炼阶
        m = re.search(r'[精清]炼(\d*)阶', t)
        if m:
            d = m.group(1)
            if d:
                v = int(d)
                if 1 <= v <= 5:
                    return v
            # 没数字也说明有精炼文本，保守取1
            return 1
    return None


def _extract_artifact_set(results: list[dict], img_w: int, img_h: int) -> Optional[str]:
    """右上角检测'套装效果'，下方匹配圣遗物套装名。"""
    _load()
    # 找"套装效果"锚点，取底部 y
    anchor_bottom = None
    for r in results:
        cx, cy = _bbox_center(r["bbox"])
        if cx < img_w * 0.5:
            continue
        if "套装效果" in r["text"] or "效果" in r["text"]:
            ys = [p[1] for p in r["bbox"]]
            anchor_bottom = max(ys)
            break
    if anchor_bottom is None:
        return None
    # 下方 80px 内收集候选
    candidates = []
    for r in results:
        cx, cy = _bbox_center(r["bbox"])
        if cx < img_w * 0.5:
            continue
        my = min(p[1] for p in r["bbox"])
        if my > anchor_bottom and my < anchor_bottom + 80:
            text = r["text"].strip()
            if len(text) >= 2 and any('一' <= c <= '鿿' for c in text):
                candidates.append(text)
    for text in candidates:
        cleaned = _clean(text)
        cn, score = fuzzy_match(cleaned, _artifact_map, threshold=0.6)
        if cn:
            return cn
    return None


def _count_unlocked(frame_path: str, ocr_results: list[dict], char_name: str,
                    img_w: int, img_h: int, cn_names: Optional[list] = None) -> tuple:
    """右1/4区匹配命座名，检查文字左边亮度 → (解锁数, 命座名)。
    max>200=解锁(亮图标), max<=200=锁定(暗图标)。
    cn_names 为空时从 _constellation_map 查表。"""
    if cn_names is None:
        cn_names = _constellation_map.get(char_name, [])
    if not cn_names:
        return 0, None, 0, 0
    import cv2 as _cv2, numpy as np
    _img = _cv2.imread(frame_path, _cv2.IMREAD_GRAYSCALE)
    unlocked = 0
    first_cn = None
    for r in ocr_results:
        xs = [p[0] for p in r["bbox"]]
        if min(xs) < img_w * 3 / 4:
            continue
        ct = _clean(r["text"])
        match, _ = fuzzy_match(ct, {cn: cn for cn in cn_names}, 0.7)
        if not match:
            continue
        if first_cn is None:
            first_cn = match
        text_left = int(min(xs))
        text_top = int(min(p[1] for p in r["bbox"]))
        text_bottom = int(max(p[1] for p in r["bbox"]))
        text_h = text_bottom - text_top
        lock_left = max(img_w * 3 // 4, text_left - text_h)
        roi = _img[text_top:text_bottom, lock_left:text_left]
        if roi.size == 0:
            continue
        if np.max(roi) > 200:
            unlocked += 1
    return unlocked, first_cn




def _detect_constellation(frame_path: str, ocr_results: list, char_name: str,
                           img_w: int, img_h: int) -> tuple:
    """定位6个命座行 + 锚点匹配。返回 (cn, 锚点数, 框数, 6个位置) 不做亮度。"""
    import numpy as np
    _load()
    cn_names = _constellation_map.get(char_name, [])
    if not cn_names:
        return None, 0, 0, []

    ARC_GROUP = {0: 'L', 5: 'L', 1: 'M', 4: 'M', 2: 'R', 3: 'R'}
    name_idx_map = {cn: i for i, cn in enumerate(cn_names)}
    lookup = {cn: cn for cn in cn_names}

    # 1. 收集右1/4全部文本框
    raw_boxes = []
    for r in ocr_results:
        xs = [p[0] for p in r["bbox"]]
        if min(xs) < img_w * 3 / 4:
            continue
        cy = int(sum(p[1] for p in r["bbox"]) / 4)
        th = int(max(p[1] for p in r["bbox"]) - min(p[1] for p in r["bbox"]))
        tl = int(min(xs))
        text = r["text"].strip()
        raw_boxes.append((cy, th, tl, text))

    if len(raw_boxes) < 3:
        return None, 0, 0, []

    raw_boxes.sort()

    # 2. 命座名匹配 → 锚点 {idx: (cy, th, tl)}
    MIRROR = {0: 5, 5: 0, 1: 4, 4: 1, 2: 3, 3: 2}
    anchors = {}
    matched_cn = None
    for cy, th, tl, text in raw_boxes:
        if not any('一' <= c <= '鿿' for c in text):
            continue
        ct = _clean(text)
        matched, _ = lcs_match(ct, lookup, 0.5)
        if matched and matched in cn_names:
            idx = name_idx_map[matched]
            if idx not in anchors:
                anchors[idx] = (cy, th, tl)
                if matched_cn is None:
                    matched_cn = matched

    if not anchors:
        return matched_cn, 0, 0, []

    # 3. 镜面对称补全未匹配位置
    for i in range(6):
        if i not in anchors and MIRROR[i] in anchors:
            cy, th, tl = anchors[MIRROR[i]]
            anchors[i] = (cy, th, tl)  # 暂用镜像的tl，后面用raw_boxes修正

    # y插值：用有cy的锚点推算
    ai = sorted([(i, anchors[i][0]) for i in anchors])
    if len(ai) >= 2:
        i0, y0 = ai[0]; i1, y1 = ai[-1]
        step = (y1 - y0) / (i1 - i0) if i1 != i0 else 180
        cy0 = y0 - i0 * step
    else:
        step, cy0 = 180, ai[0][1] - ai[0][0] * 180

    positions = []
    for i in range(6):
        target_y = int(cy0 + i * step)
        group = ARC_GROUP.get(i, 'M')
        # 该y位置附近30px找最合适的框
        candidates = [(abs(cy - target_y), cy, th, tl)
                      for cy, th, tl, _ in raw_boxes if abs(cy - target_y) < 40]
        if i in anchors:
            _, best_th, best_tl = anchors[i]
            # 用锚点的tl，但y用target_y
            positions.append((target_y, best_tl, best_th))
        elif candidates:
            candidates.sort()
            if group == 'L':
                candidates.sort(key=lambda x: -x[3])  # C1/C6: 最靠右
            elif group == 'R':
                candidates.sort(key=lambda x: x[3])   # C3/C4: 最靠左
            _, _, best_th, best_tl = candidates[0]
            positions.append((target_y, best_tl, best_th))
        else:
            # 估算
            best_tl = anchors.get(MIRROR[i], (0, 24, int(img_w * 0.85)))[2]
            positions.append((target_y, best_tl, 24))

    return matched_cn, len(anchors), len(raw_boxes), positions


def _count_unlocks(frame_path: str, positions: list, img_w: int, img_h: int) -> int:
    """对6个位置做亮度检测，返回解锁数。"""
    import cv2 as _cv2, numpy as np
    _img = _cv2.imread(frame_path, _cv2.IMREAD_GRAYSCALE)
    if _img is None:
        return 0
    unlocked = 0
    for cy, tl, th in positions:
        y1 = max(0, int(cy - th * 0.75))
        y2 = min(img_h, int(cy + th * 0.75 + th * 0.45))
        x1 = max(0, tl - 36)
        x2 = max(0, tl - 18)
        roi = _img[y1:y2, x1:x2]
        if roi.size > 0 and np.sum(roi > 240) > 0:
            unlocked += 1
    return unlocked


def _try_traveler_constellation(results: list[dict]) -> Optional[tuple]:
    """尝试匹配旅行者命座名，返回 (元素, 命座名) 或 None。"""
    _load()
    SUFFIX_ELEMENT = {"2": "火", "3": "水", "4": "风", "6": "岩", "7": "雷", "8": "草"}
    seen = set()
    for entry in _traveler_entries:
        suffix = entry["id"].split("-")[-1]
        elem = SUFFIX_ELEMENT.get(suffix)
        if not elem or elem in seen:
            continue
        for cn_name in entry["constellationNames"]:
            if any(fuzzy_match(_clean(r["text"]), {cn_name: cn_name}, 0.7)[0] for r in results):
                seen.add(elem)
                return elem, cn_name
        seen.add(elem)
    return None


def _identify_by_element_weapon(hue_element: str, weapon_name: str,
                                 ocr_results: list, frame_path: str,
                                 img_w: int, img_h: int) -> Optional[tuple]:
    """底色元素+武器类型 → 候选角色 → 命座名匹配 → (角色名, 解锁数, 命座名)。"""
    _load()
    if not hue_element or not weapon_name:
        return None
    # 武器名 → 武器类型中文
    weapon_types = (_data or {}).get("weapon_types", {})
    wt_cn = weapon_types.get(weapon_name, "")
    if not wt_cn:
        return None
    candidates = _hue_candidates.get((hue_element, wt_cn), [])
    if not candidates:
        return None

    best_name, best_locks, best_cn = None, 0, None
    for cname in candidates:
        cn_names = _constellation_map.get(cname, [])
        if not cn_names:
            continue
        # 快速检查：OCR 文本中是否有该角色的命座名
        has_match = False
        for r in ocr_results:
            ct = _clean(r["text"])
            if any(fuzzy_match(ct, {cn: cn}, 0.7)[0] for cn in cn_names):
                has_match = True
                break
        if not has_match:
            continue
        # 做亮度检测
        locks, first_cn = _count_unlocked(frame_path, ocr_results, cname, img_w, img_h, cn_names)
        if first_cn is not None:
            if locks >= best_locks:
                best_locks = locks
                best_name = cname
                best_cn = first_cn

    if best_name:
        return best_name, best_locks, best_cn
    return None


# 最低角色名匹配分：低于此分大概率是旅行者自定义名或 OCR 噪音
_MIN_NAME_SCORE = 0.3


# ============================================================
# 面板起始帧精确定位（多分辨率搜索）
# ============================================================

def _check_panel_frame(frame_path: str, img_w: int = 0, img_h: int = 0) -> bool:
    """检查单帧是否为面板帧。
    规则：S1(元素/名字) 或 关键词≥3 或 (关键词≥2 且 右上角角色名≥0.55)
    img_w/img_h 用于位置感知 S2 检查，为 0 时跳过位置过滤。"""
    results = ocr_frame(frame_path)
    if not results:
        return False
    texts = [r["text"] for r in results]
    joined = " ".join(texts)
    # S1: "元素/名字" 格式，排除圣遗物描述词
    has_s1 = any("/" in t and any(e in t for e in _elements) and
                 not any(kw in t for kw in _S1_NOISE) for t in texts)
    if has_s1:
        return True
    kw_hits = sum(1 for kw in PANEL_KEYWORDS if kw in joined)
    if kw_hits >= 3:
        return True
    if kw_hits >= 2:
        if img_w > 0:
            s2_score = 0.0
            for t in results:
                cx = sum(p[0] for p in t["bbox"]) / 4
                cy = sum(p[1] for p in t["bbox"]) / 4
                if cx < img_w * 0.5 or cy >= img_h * 0.5:
                    continue
                cleaned = _clean(t["text"])
                if len(cleaned) < 1:
                    continue
                _, sc = fuzzy_match(cleaned, _char_map, threshold=0.0)
                if sc > s2_score:
                    s2_score = sc
            return s2_score >= 0.55
        return True
    # 关键词为0或1但 S2 命中 → 角色概览帧，也算面板
    if img_w > 0:
        for t in results:
            cx = sum(p[0] for p in t["bbox"]) / 4
            cy = sum(p[1] for p in t["bbox"]) / 4
            if cx < img_w * 0.5 or cy >= img_h * 0.5:
                continue
            txt = _clean(t["text"])
            if len(txt) < 1 or not any('一' <= c <= '鿿' for c in txt):
                continue
            _, sc = fuzzy_match(txt, _char_map, threshold=0.55)
            if sc >= 0.55:
                return True
    return False


def _extract_and_check(ffmpeg: str, video_path: str, start_sec: float, end_sec: float,
                       fps: float, outdir: str) -> tuple:
    """在时间范围内提取帧，返回 (第一个面板帧时间戳, 最后一个面板帧时间戳)。
    未找到时返回 (None, None)。"""
    import subprocess, tempfile, shutil
    tmp = tempfile.mkdtemp(prefix="ocr_scan_")
    try:
        dur = end_sec - start_sec
        subprocess.run([ffmpeg, "-y", "-ss", str(start_sec), "-t", str(dur),
                        "-i", video_path, "-vf", f"fps={fps}",
                        f"{tmp}/scan_%06d.jpg"], capture_output=True)
        frames = sorted(Path(tmp).glob("scan_*.jpg"))
        first, last = None, None
        for fp in frames:
            if _check_panel_frame(str(fp)):
                idx = int(fp.stem.split("_")[-1])
                ts = start_sec + idx / fps
                if first is None:
                    first = ts
                last = ts
        return first, last
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def find_panel_start(video_path: str, video_duration: float = 0,
                     tail_seconds: float = 60) -> tuple:
    """
    多分辨率搜索角色面板的起止时间戳。
    粗→细→精，逐级缩小区间、提高帧率，同时找起点和终点。

    Returns:
        (panel_start, panel_end) 单位秒
    """
    import subprocess
    ffmpeg = str(Path(__file__).parent / "tools" / "BBDown" / "ffmpeg.exe")
    if not Path(ffmpeg).exists():
        ffmpeg = "ffmpeg"

    tail_start = max(0, video_duration - tail_seconds) if video_duration > tail_seconds else 0
    logger.info("  面板定位: 粗扫 1fps [%d-%d]s", int(tail_start), int(video_duration))

    # 第一遍：粗扫 1fps，同时找起点和终点
    t_start, t_end = _extract_and_check(ffmpeg, video_path, tail_start, video_duration, 1, "")
    if t_start is None:
        head_end = min(tail_seconds, video_duration)
        logger.info("  面板定位: 尾部无面板，粗扫头部 1fps [0-%d]s", int(head_end))
        t_start, t_end = _extract_and_check(ffmpeg, video_path, 0, head_end, 1, "")
    if t_start is None:
        logger.info("  面板定位: 未找到面板帧")
        return None, None
    logger.info("  粗定位: %.1fs – %.1fs", t_start, t_end)

    # 第二遍：精扫 4fps，扩大搜索范围（起点往前5s，终点往后5s）
    t1, _ = _extract_and_check(ffmpeg, video_path, max(0, t_start - 5), max(0, t_start + 1), 4, "")
    if t1 is not None and t1 < t_start:
        t_start = t1
    _, t2 = _extract_and_check(ffmpeg, video_path, max(0, t_end - 1), min(video_duration, t_end + 5), 4, "")
    if t2 is not None and t2 > t_end:
        t_end = t2
    logger.info("  精定位: %.1fs – %.1fs", t_start, t_end)

    return t_start, t_end


# ============================================================
# 主函数
# ============================================================

def analyze_video_frames(bvid: str, frames_dir: str = "./frames", max_frames: int = 0) -> dict:
    """
    遍历视频末尾帧，识别角色+武器。

    策略:
      1. 扫全帧，找到每个角色首次出现的"分界帧"
      2. 按分界帧切段，段内武器归当前角色
    """
    _load()

    tail_dir = Path(frames_dir) / bvid / "tail"
    if not tail_dir.exists():
        return {"bvid": bvid, "valid": False, "characters": [],
                "error": "tail dir not found"}

    frames = sorted(tail_dir.glob("*.jpg"))
    if not frames:
        return {"bvid": bvid, "valid": False, "characters": [],
                "error": "no frames"}

    if max_frames > 0:
        frames = frames[:max_frames]

    logger.info("===== %s: %d 帧 =====", bvid, len(frames))

    # 获取图像尺寸
    from PIL import Image
    sample_img = Image.open(str(frames[len(frames)//2]))
    img_w, img_h = sample_img.size

    # ====== 第一层：全部帧扫角色名 + 标记角色概览帧(s2) ======
    from concurrent.futures import ThreadPoolExecutor, as_completed
    def _name_one_frame(idx_fp):
        idx, fp = idx_fp
        results = ocr_frame(str(fp))
        if not results:
            return (idx, None, False, False, None)
        name = extract_character_name(results, img_w, img_h)
        s2 = _has_s2_name(results, img_w, img_h)
        hue_elem, hue_raw, val_raw = _detect_hue_element(str(fp), img_w, img_h)
        # 检测可能的未知角色（旅行者改名）：S2有中文但不匹配_char_map
        unknown = False
        if not name and s2:
            for r in results:
                if _in_top_right(r["bbox"], img_w, img_h):
                    text = _clean(r["text"])
                    if text and any('一' <= c <= '鿿' for c in text):
                        cn, sc = fuzzy_match(text, _char_map, threshold=0.4)
                        if cn is None and sc < 0.3:
                            unknown = True
                        break
        return (idx, name, s2, unknown, hue_elem, hue_raw, val_raw, results)

    frame_names = [None] * len(frames)
    frame_hues = [None] * len(frames)  # [(elem, h_raw, v_raw)]
    frame_ocr = [None] * len(frames)   # OCR 结果缓存，后续层复用
    s2_frames = set()
    done = 0
    with ThreadPoolExecutor(max_workers=4) as ex:
        futures = {ex.submit(_name_one_frame, (i, fp)): i for i, fp in enumerate(frames)}
        for fut in as_completed(futures):
            idx, name, s2, unknown, hue_elem, hue_raw, val_raw, ocr_results = fut.result()
            frame_names[idx] = (idx, name, unknown)
            frame_hues[idx] = (hue_elem, hue_raw, val_raw)
            frame_ocr[idx] = ocr_results
            if s2:
                s2_frames.add(idx)
            done += 1
            if done % 20 == 0:
                logger.info("  角色识别: %d/%d", done, len(frames))
    logger.info("  策略2角色概览帧: %d", len(s2_frames))

    # 建边界：S2 第一帧为锚点，之前过渡帧跳过；之后 S1/S2 优先 + 底色变化辅助
    name_counts = {}
    for _, name, _ in frame_names:
        if name:
            name_counts[name] = name_counts.get(name, 0) + 1

    # 找到 S2 锚点：第一个有名字的 S2 帧
    anchor_idx = None
    for i, name, _ in frame_names:
        if name and i in s2_frames:
            anchor_idx = i
            break

    boundaries = []
    current_name = None  # 当前段角色名
    ref_h, ref_v = None, None
    pending_switch = 0
    HUE_DIFF = 12
    V_DIFF = 40
    unknown_count = 0
    for i, name, unknown in frame_names:
        if anchor_idx is not None and i < anchor_idx:
            continue

        hue_info = frame_hues[i]
        ts = float(frames[i].stem.split("_")[-1].replace("s", ""))
        is_new = False

        if hue_info is not None:
            elem, h_raw, v_raw = hue_info
        else:
            elem, h_raw, v_raw = None, None, None

        if h_raw is not None and v_raw is not None:
            h_raw = float(h_raw)
            v_raw = float(v_raw)
            if ref_h is None:
                ref_h, ref_v = h_raw, v_raw
            else:
                v_diff = abs(v_raw - ref_v)
                h_diff = abs(h_raw - ref_h)
                if v_diff < V_DIFF and h_diff > HUE_DIFF:
                    pending_switch += 1
                else:
                    pending_switch = 0
                if v_diff < V_DIFF and h_diff <= HUE_DIFF:
                    ref_h, ref_v = h_raw, v_raw
                if v_diff >= V_DIFF and h_diff > HUE_DIFF:
                    pending_switch = 0
                if v_diff >= V_DIFF and h_diff <= HUE_DIFF:
                    ref_h, ref_v = h_raw, v_raw

        # S1/S2 名字变了 → 切段（同名也切！）
        if name and name != current_name:
            is_new = True
            pending_switch = 0
        # 底色变了且没名字 → 未知段
        elif pending_switch >= 3 and not name:
            unknown_count += 1
            name = f"unknown_{elem}"
            unknown = True
            is_new = True
            pending_switch = 0

        if is_new:
            boundaries.append((i, ts, name))
            current_name = name
            if h_raw is not None:
                ref_h, ref_v = h_raw, v_raw
            if unknown:
                logger.info("  🧳 [%.1fs] %s (H=%s)", ts, name, elem)
            else:
                logger.info("  🏷 [%.1fs] %s (%d帧)", ts, name, name_counts.get(name, 0))

    if not boundaries:
        return {"bvid": bvid, "valid": False, "characters": [], "error": "no character detected"}

    # 相似名合并（只合OCR误读的近似名，不同名）
    from Levenshtein import distance as lev_dist
    merged = []
    dropped = set()
    for i in range(len(boundaries)):
        if i in dropped:
            continue
        si, sts, sname = boundaries[i]
        for j in range(i + 1, len(boundaries)):
            if j in dropped:
                continue
            _, _, oname = boundaries[j]
            if sname == oname:
                continue  # 同名字不合并，各自处理完再合
            max_len = max(len(sname), len(oname))
            if max_len > 0 and lev_dist(sname, oname) / max_len <= 0.5:
                sc = name_counts.get(sname, 0)
                oc = name_counts.get(oname, 0)
                if sc >= oc:
                    dropped.add(j)
                    logger.info("  🔀 %s 合并到 %s (帧数 %d vs %d)", oname, sname, oc, sc)
                else:
                    dropped.add(i)
                    logger.info("  🔀 %s 合并到 %s (帧数 %d vs %d)", sname, oname, sc, oc)
                    break
        if i not in dropped:
            merged.append(boundaries[i])
    boundaries = merged

    # ====== 每段独立处理：L1等级 → L2武器 → L3圣遗物 → L4属性 → L5命座 ======
    import os
    seg_snapshots = []
    for idx, (start_i, ts, name) in enumerate(boundaries):
        end_i = boundaries[idx + 1][0] if idx + 1 < len(boundaries) else len(frames)
        characters = {name: {"name": name, "level": None, "weapon": None, "refinement": None,
                              "verified": False, "weapon_ts": None}}

        # L1: 等级检测
        for fi, fp in enumerate(frames[start_i:end_i]):
            abs_fi = start_i + fi
            if abs_fi not in s2_frames:
                continue
            ocr_r = frame_ocr[abs_fi]
            if not ocr_r:
                continue
            lv = _extract_level_from_top_right(ocr_r, img_w, img_h)
            if lv is not None:
                characters[name]["level"] = lv
                logger.info("  📏 [%s] 等级: %d", name, lv)
                break

        # L2: 武器扫描（只扫本段帧）
        weapon_candidates = []
        weapon_consumed = set()
        for fi, fp in enumerate(frames[start_i:end_i]):
            abs_fi = start_i + fi
            if abs_fi in s2_frames:
                continue
            ocr_results = frame_ocr[abs_fi]
            if not ocr_results:
                continue
            fts = float(os.path.basename(fp).split("_")[-1].replace("s.jpg", ""))

            best_w = None
            best_ws = 0.0
            for r in ocr_results:
                if img_w > 0 and not _in_weapon_area(r["bbox"], img_w, img_h):
                    continue
                text = r["text"].strip()
                if sum(1 for c in text if '一' <= c <= '鿿') < 2:
                    continue
                fz_match, fz_score = fuzzy_match(text, _char_map, threshold=0.0)
                if fz_match and fz_score >= 0.5:
                    continue
                wname, wscore = fuzzy_match(text, _weapon_map, threshold=0.6)
                if wname and wscore > best_ws:
                    best_ws = wscore
                    best_w = wname
            if not best_w:
                continue

            panel_name = extract_element_name(ocr_results, img_w, img_h)
            owner = None
            verified = False

            if panel_name and panel_name == name:
                char_wt = (_data or {}).get("character_weapon_types", {}).get(panel_name)
                weapon_wt = (_data or {}).get("weapon_types", {}).get(best_w)
                if char_wt and weapon_wt and char_wt != weapon_wt:
                    logger.info("  ⚠ [%.1fs] 武器类型冲突: S1=%s(%s) vs %s(%s), 待命座验证",
                               fts, panel_name, char_wt, best_w, weapon_wt)
                else:
                    owner = panel_name
                    verified = True
            else:
                # 分段推测，归给本段角色
                owner = name

            refine_level = _extract_refinement(ocr_results, img_w, img_h)
            if owner:
                weapon_candidates.append((fts, best_w, best_ws, owner, verified, refine_level))
                weapon_consumed.add(abs_fi)

        c = characters[name]
        owned = [(fts, w, ws, v, r) for fts, w, ws, owner, v, r in weapon_candidates if owner == name]
        if owned:
            owned.sort(key=lambda x: (x[3], x[2]), reverse=True)
            fts, w, ws, v, r = owned[0]
            best_refine = max((rr for _, ww, _, _, rr in owned if ww == w and rr is not None), default=r)
            c["weapon"] = w
            c["refinement"] = best_refine
            c["weapon_ts"] = round(fts, 1)
            c["verified"] = v
            tag = "元素/名字" if v else "分段推测"
            logger.info("  ✓ [%.1fs] %s 武器: %s (精炼%d, 得分%.2f, %s)", fts, name, w, best_refine or 0, ws, tag)

        # L3: 圣遗物检测
        artifact_consumed = set()
        for fi, fp in enumerate(frames[start_i:end_i]):
            abs_fi = start_i + fi
            if abs_fi in s2_frames or abs_fi in weapon_consumed:
                continue
            ocr_r = frame_ocr[abs_fi]
            if not ocr_r:
                continue
            art = _extract_artifact_set(ocr_r, img_w, img_h)
            if art:
                characters[name]["artifact_set"] = art
                artifact_consumed.add(abs_fi)
                fts = float(os.path.basename(fp).split("_")[-1].replace("s.jpg", ""))
                logger.info("  🏺 [%.1fs] %s 圣遗物: %s", fts, name, art)
                break

        # L4: 属性识别
        stats_consumed = set()
        best_stats = {}
        best_label_n = 0
        for fi, fp in enumerate(frames[start_i:end_i]):
            abs_fi = start_i + fi
            if abs_fi in s2_frames or abs_fi in weapon_consumed or abs_fi in artifact_consumed:
                continue
            ocr_r = frame_ocr[abs_fi]
            if not ocr_r:
                continue
            stats = extract_panel_stats(ocr_r, img_w, img_h)
            label_n = stats.pop("_label_hits", 0)
            if label_n > best_label_n:
                best_label_n = label_n
                best_stats = stats
                fts = float(os.path.basename(fp).split("_")[-1].replace("s.jpg", ""))
                best_stats["_ts"] = round(fts, 1)
        if best_stats:
            characters[name]["stats"] = best_stats
            logger.info('  📊 [%s] %s: 标签%d项 数值%d项', best_stats.get('_ts', '?'), name, best_label_n,
                        len([k for k in best_stats if k != "_ts"]))
            best_stats_ts = best_stats.get("_ts", 0)
            for fi, fp in enumerate(frames[start_i:end_i]):
                fts = float(os.path.basename(fp).split("_")[-1].replace("s.jpg", ""))
                if abs(fts - best_stats_ts) < 0.5:
                    stats_consumed.add(start_i + fi)
                    break

        # L5: 命座识别
        traveler_elem = None
        identified_name = None
        is_unknown = name.startswith("unknown_")
        hue_element = None
        if name.startswith("unknown_"):
            hue_element = name.replace("unknown_", "")

        weapon_for_fallback = None
        char_weapon_type = None
        if is_unknown and name in characters:
            weapon_for_fallback = characters[name].get("weapon")
            if weapon_for_fallback:
                weapon_types_map = (_data or {}).get("weapon_types", {})
                char_weapon_type = weapon_types_map.get(weapon_for_fallback, "")

        best_unlock = 0
        best_cn = None
        best_ts = 0.0
        candidates = []
        for fi, fp in enumerate(frames[start_i:end_i]):
            abs_fi = start_i + fi
            if abs_fi in s2_frames or abs_fi in weapon_consumed or \
               abs_fi in artifact_consumed or abs_fi in stats_consumed:
                continue
            fts = float(os.path.basename(fp).split("_")[-1].replace("s.jpg", ""))
            ocr_r = frame_ocr[abs_fi]
            if not ocr_r:
                continue

            if is_unknown:
                if char_weapon_type == "单手剑":
                    trav_result = _try_traveler_constellation(ocr_r)
                    if trav_result:
                        traveler_elem, cn_name = trav_result
                        unlock_n, _ = _count_unlocked(str(fp), ocr_r, "旅行者", img_w, img_h)
                        if unlock_n >= 0:
                            identified_name = f"旅行者({traveler_elem})"
                            best_cn = cn_name
                            best_ts = fts
                            best_unlock = unlock_n
                        logger.info("  🧳 [%.1fs] 旅行者(%s) 命座: %s (解锁%d)",
                                    fts, traveler_elem, cn_name, unlock_n)
                        continue

                if hue_element and weapon_for_fallback and not identified_name:
                    result = _identify_by_element_weapon(
                        hue_element, weapon_for_fallback, ocr_r, str(fp), img_w, img_h)
                    if result:
                        identified_name, unlock_n, cn_name = result
                        best_cn = cn_name
                        best_ts = fts
                        best_unlock = unlock_n
                        logger.info("  🔍 [%.1fs] 兜底识别: %s(%s+%s) → %s C%d",
                                    fts, hue_element, char_weapon_type,
                                    weapon_for_fallback, identified_name, unlock_n)
            else:
                cn, anc_n, box_n, positions = _detect_constellation(str(fp), ocr_r, name, img_w, img_h)
                if anc_n > 0:
                    candidates.append((anc_n, box_n, str(fp), cn, positions, fts))

        if candidates:
            best_unlock = 0
            max_anc = max(c[0] for c in candidates)
            best_cands = [c for c in candidates if c[0] == max_anc]
            max_box = max(c[1] for c in best_cands)
            best_cands = [c for c in best_cands if c[1] == max_box]
            picked = best_cands[len(best_cands) // 2]
            best_cn = picked[3]
            best_positions = picked[4]
            best_ts = picked[5]
            best_unlock = _count_unlocks(picked[2], best_positions, img_w, img_h)
            logger.info("  🔒 [%.1fs] %s 命座: C%d (%s)", best_ts, name, best_unlock, best_cn or "-")

        char_key = name
        if is_unknown and identified_name:
            if name in characters:
                old = characters.pop(name)
                old["name"] = identified_name
                characters[identified_name] = old
                char_key = identified_name
                for bi, (bi_s, bi_ts, bi_n) in enumerate(boundaries):
                    if bi_n == name:
                        boundaries[bi] = (bi_s, bi_ts, identified_name)
        elif is_unknown and traveler_elem:
            traveler_name = f"旅行者({traveler_elem})"
            if name in characters:
                old = characters.pop(name)
                old["name"] = traveler_name
                characters[traveler_name] = old
                char_key = traveler_name
                for bi, (bi_s, bi_ts, bi_n) in enumerate(boundaries):
                    if bi_n == name:
                        boundaries[bi] = (bi_s, bi_ts, traveler_name)

        if char_key in characters:
            if best_cn is not None:
                characters[char_key]["constellation"] = best_unlock
                characters[char_key]["constellation_name"] = best_cn
                characters[char_key]["constellation_ts"] = round(best_ts, 1)
            elif characters[char_key].get("constellation_name") is not None:
                pass
            else:
                characters[char_key]["constellation"] = 0
                characters[char_key]["constellation_name"] = None
                characters[char_key]["constellation_ts"] = None
            logger.info("  ★ %s 命座: C%d", char_key, best_unlock if best_cn is not None else 0)

        # SAVE
        seg_snapshots.append(dict(characters[name]))

    # 同名段合并：每字段保留第一个非空
    merged = {}
    order = []
    for sc in seg_snapshots:
        sname = sc["name"]
        if sname not in merged:
            merged[sname] = dict(sc)
            order.append(sname)
        else:
            prev = merged[sname]
            if prev.get("level") is None:
                prev["level"] = sc.get("level")
            if prev.get("weapon") is None:
                prev["weapon"] = sc.get("weapon")
                prev["refinement"] = sc.get("refinement")
                prev["weapon_ts"] = sc.get("weapon_ts")
                prev["verified"] = sc.get("verified")
            if prev.get("artifact_set") is None:
                prev["artifact_set"] = sc.get("artifact_set")
            if prev.get("stats") is None:
                prev["stats"] = sc.get("stats")
            if prev.get("constellation_name") is None:
                prev["constellation"] = sc.get("constellation")
                prev["constellation_name"] = sc.get("constellation_name")
                prev["constellation_ts"] = sc.get("constellation_ts")
    characters = [merged[n] for n in order]

    # ====== 后处理：>4角色时丢弃无武器且无属性的角色（误触切换到别的角色） ======
    if len(characters) > 4:
        kept = []
        for c in characters:
            has_weapon = bool(c.get("weapon"))
            has_stats = bool(c.get("stats") and len(c["stats"]) > 1)
            if has_weapon or has_stats:
                kept.append(c)
            else:
                logger.info("  🚫 丢弃 %s (无武器且无属性，误触)", c["name"])
        dropped = len(characters) - len(kept)
        if dropped > 0:
            logger.info("  🚫 丢弃 %d 个误触角色", dropped)
        characters = kept

    # ====== 后处理：星级 + 默认值 ======
    for c in characters:
        name = c["name"]
        info = _lookup_char_info(name)
        c["rarity"] = info.get("rarity", 0)

        if c.get("level") is None:
            c["level"] = 90
            logger.info("  🔧 [%s] 等级未展示 → 默认 Lv90", name)

        if c.get("constellation_name") is None:
            if c["rarity"] == 4:
                c["constellation"] = 6
                c["constellation_name"] = "(默认满命)"
                logger.info("  🔧 [%s] 4★未展示命座 → C6", name)
            elif c["rarity"] == 5:
                c["constellation"] = 0
                c["constellation_name"] = "(默认零命)"
                logger.info("  🔧 [%s] 5★未展示命座 → C0", name)

    # ====== 帧详情摘要 ======
    frame_details = []
    for fi, fp in enumerate(frames):
        fts = float(os.path.basename(fp).split("_")[-1].replace("s.jpg", ""))
        r = frame_ocr[fi]
        name = extract_character_name(r, img_w, img_h) if r else None
        s2 = _has_s2_name(r, img_w, img_h) if r else False
        level = _extract_level_from_top_right(r, img_w, img_h) if r else None
        # 武器得分
        best_w, best_ws, refine = None, 0.0, None
        if r and fi not in s2_frames:
            for t in r:
                cx = sum(p[0] for p in t["bbox"]) / 4
                cy = sum(p[1] for p in t["bbox"]) / 4
                if cx < img_w * 0.5 or cy < 40 or cy >= img_h * 0.25:
                    continue
                txt = t["text"].strip()
                if sum(1 for c in txt if '一' <= c <= '鿿') < 2:
                    continue
                wname, wscore = fuzzy_match(txt, _weapon_map, threshold=0.6)
                if wname and wscore > best_ws:
                    best_w, best_ws = wname, wscore
            refine = _extract_refinement(r, img_w, img_h)
        artifact_set = _extract_artifact_set(r, img_w, img_h) if r and fi not in s2_frames else None
        stats = extract_panel_stats(r, img_w, img_h) if r and fi not in s2_frames and fi not in weapon_consumed and fi not in artifact_consumed else {}
        n_stats = len([k for k in stats if k != "_ts"])
        unlock_n, _ = _count_unlocked(str(fp), r, name, img_w, img_h) if r and name and fi not in s2_frames and fi not in weapon_consumed and fi not in artifact_consumed and fi not in stats_consumed else (0, None)
        locks = -1 if fi in s2_frames or fi in weapon_consumed or fi in artifact_consumed or fi in stats_consumed else unlock_n
        # 命座名
        cn_name = None
        if name and r and fi not in s2_frames:
            for cn in _constellation_map.get(name, []):
                if any(cn in t["text"] for t in r):
                    cn_name = cn
                    break
        layer = "s2" if s2 else ("weapon" if best_w else ("artifact" if artifact_set else ("stats" if n_stats > 0 else ("constellation" if locks >= 0 else "none"))))
        frame_details.append({
            "ts": round(fts, 1),
            "panel": True,
            "name": name,
            "level": level,
            "s2": s2,
            "weapon": best_w,
            "weapon_score": round(best_ws, 3) if best_w else 0,
            "refinement": refine,
            "artifact_set": artifact_set,
            "stats_n": n_stats,
            "locks": locks,
            "constellation_name": cn_name,
            "layer": layer,
        })
        logger.info("  [%.1fs] %s | lv=%s s2=%d | w=%s(%.2f) r%d | art=%s stats=%d locks=%d cn=%s | → %s",
                     fts, name or "-", level or "-", int(s2), best_w or "-", best_ws, refine or 0,
                     artifact_set or "-", n_stats, locks, cn_name or "-", layer)

    for c in characters:
        c.pop("_boundary_idx", None)

    # 提取UID
    uid = ""
    if frame_ocr and frame_ocr[0]:
        for r in frame_ocr[0]:
            if "UID" in r["text"] or "uid" in r["text"].lower():
                uid = "".join(c for c in r["text"] if c.isdigit())
                break

    return {
        "bvid": bvid,
        "valid": True,
        "uid": uid,
        "characters": characters,
        "frame_details": frame_details,
    }


# ============================================================
# 统一入口：下载后直接处理一个视频
# ============================================================

def process_video(video_path: str, bvid: str = "",
                  output_dir: str = "./output",
                  tail_seconds: float = 45) -> dict:
    """
    处理单个视频的完整流程：
      1. find_panel_start — 多分辨率定位面板起止点
      2. extract_frames_from — 从面板起点前1s 到终点后1s，6fps 提取帧
      3. analyze_video_frames — OCR 识别角色+武器
      4. 保存 JSON 结果到 output_dir

    Args:
        video_path: 视频文件路径（支持通配符，如 "videos/BVxxx*.m4s"）
        bvid: 视频 BVID，为空则从文件名提取
        output_dir: JSON 结果输出目录
        tail_seconds: 面板搜索范围（从末尾倒数秒数）

    Returns:
        {"bvid", "valid", "characters": [{name, weapon, verified, weapon_ts}]}
    """
    import glob as _glob
    import re as _re
    import os as _os
    import shutil as _shutil

    # 解析通配符
    matches = _glob.glob(video_path)
    if not matches:
        return {"bvid": bvid, "valid": False, "error": f"video not found: {video_path}"}
    vp = matches[0]

    # 自动提取 BVID
    if not bvid:
        m = _re.search(r"BV\w+", _os.path.basename(vp))
        if m:
            bvid = m.group()

    print(f"处理视频: {vp}")
    print(f"  BVID: {bvid}")

    # 1. 获取时长
    import cv2 as _cv2
    cap = _cv2.VideoCapture(vp)
    duration = 0.0
    if cap.isOpened():
        fps = cap.get(_cv2.CAP_PROP_FPS)
        total_frames = int(cap.get(_cv2.CAP_PROP_FRAME_COUNT))
        duration = total_frames / fps if fps > 0 else 0
        cap.release()
    print(f"  时长: {duration:.0f}s")

    # 2. 定位面板起点 + 提取帧 + OCR
    frames_dir = f"./frames/{bvid}/tail"
    from frame_extractor import extract_frames_from

    panel_start, panel_end = find_panel_start(vp, duration, tail_seconds=tail_seconds)
    if panel_start is None:
        result = {"bvid": bvid, "valid": False, "error": "no panel frames found"}
    else:
        if _os.path.exists(frames_dir):
            _shutil.rmtree(frames_dir)
        start = max(0, panel_start - 1.0)
        end = min(duration, panel_end + 1.0)
        extract_frames_from(vp, start_sec=start, end_sec=end, fps=6.0, output_dir=frames_dir)
        print(f"  面板定位: {panel_start:.1f}s–{panel_end:.1f}s, 从 {start:.0f}s 提取 6fps")
        result = analyze_video_frames(bvid)

    if result and result["valid"]:
        print(f"  ✓ 识别 {len(result['characters'])} 个角色:")
        for c in result["characters"]:
            tag = "✅" if c.get("verified") else "⚠️"
            ref = f" 精炼{c['refinement']}" if c.get("refinement") else ""
            art = f" | {c['artifact_set']}" if c.get("artifact_set") else ""
            cn = f"({c['constellation_name']})" if c.get("constellation_name") else ""
            print(f"    {c['name']} Lv{c.get('level','?')} → {c.get('weapon') or '?'}{ref} {tag}{art} | C{c.get('constellation','?')}{cn}")
            s = c.get("stats")
            if s:
                cn = stats_to_labels(s)
                triple = []
                for k in ["生命值", "攻击力", "防御力"]:
                    if isinstance(cn.get(k), dict):
                        triple.append(f"{k}: {cn[k]['白值']}+{cn[k]['绿值']}")
                if triple:
                    print(f"      {'  '.join(triple)}")
                extras = []
                for k in ["元素精通", "暴击率", "暴击伤害", "元素充能效率"]:
                    v = cn.get(k)
                    if v is not None and not isinstance(v, dict):
                        extras.append(f"{k}: {v}")
                if extras:
                    print(f"      {'  '.join(extras)}")
    else:
        print(f"  ✗ 识别失败: {result.get('error', 'unknown') if result else 'all attempts exhausted'}")

    # 4. 保存 JSON
    out_path = Path(output_dir) / f"{bvid}.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        __import__('json').dumps(result, ensure_ascii=False, indent=2),
        encoding="utf-8")
    print(f"  结果: {out_path}")

    return result
