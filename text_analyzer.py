#!/usr/bin/env python3
"""
视频标题/简介文本分析

从 B站视频的标题、简介、标签中提取角色、武器、命座等配置信息。
在下载视频之前运行，用于预筛选和结构化数据提取。

数据来源: genshin_data.json（角色、武器、怪物等名称及别名）
"""

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

# 数据文件路径
_DATA_PATH = Path(__file__).parent / "genshin_data.json"


# ============================================================
# 数据加载
# ============================================================

def _load_data():
    with open(_DATA_PATH, "r", encoding="utf-8") as f:
        return json.load(f)

# 模块级懒加载
_data: Optional[dict] = None
_alias_to_character: Optional[dict[str, str]] = None
_alias_to_weapon: Optional[dict[str, str]] = None


def _ensure_loaded():
    global _data, _alias_to_character, _alias_to_weapon
    if _data is None:
        _data = _load_data()
        _alias_to_character = {}
        for std_name, aliases in _data.get("characters", {}).items():
            for a in aliases:
                _alias_to_character[a] = std_name
        _alias_to_weapon = {}
        for std_name, aliases in _data.get("weapons", {}).items():
            for a in aliases:
                _alias_to_weapon[a] = std_name


def get_character_map() -> dict[str, str]:
    """返回 {别名: 标准角色名} 映射"""
    _ensure_loaded()
    return dict(_alias_to_character)


def get_weapon_map() -> dict[str, str]:
    """返回 {别名: 标准武器名} 映射"""
    _ensure_loaded()
    return dict(_alias_to_weapon)


def reload_data():
    """重新加载数据文件（手动更新后调用）"""
    global _data, _alias_to_character, _alias_to_weapon
    _data = None
    _ensure_loaded()


# ============================================================
# 规则匹配
# ============================================================

# 命座: "6命" / "0命" / "满命" / "C6" / "c3"
_RE_CONSTELLATION = re.compile(
    r"(?:命座|命|座|[Cc])\s*(\d+)|(\d+)\s*(?:命|座)|(满命)"
)

# 武器精炼: "精1" / "精5" / "R1" / "r5"
_RE_REFINEMENT = re.compile(
    r"(?:精[炼炼]?|[Rr])\s*(\d+)|(\d+)\s*精"
)

# 天赋: "10/10/10" / "10-10-10" / "天赋 8/8/8"
_RE_TALENT = re.compile(
    r"(?:天赋|技能)?\s*(\d+)\s*[/\-]\s*(\d+)\s*[/\-]\s*(\d+)"
)

# 配置简写: "1+1" / "2+1" / "6+5" (命座+精炼)
_RE_BUILD_SHORT = re.compile(r"(\d+)\s*\+\s*(\d+)")

# --- 竞速时间 ---

# "12秒" / "45s" / "60S"  — 用 re.ASCII 避免中文被 \w 误匹配
_RE_TIME_SEC = re.compile(r"(?<!\d)(\d{1,3})\s*[秒sS](?![a-zA-Z0-9])", re.ASCII)

# "1分30秒" / "2分15" / "1分30" / "1分钟"
_RE_TIME_MIN_SEC = re.compile(r"(\d{1,2})\s*分\s*(\d{1,2})\s*秒?")

# "耗时12秒" / "成绩45s" / "用时1分30" / "时间 45秒"
_RE_TIME_PREFIX = re.compile(
    r"(?:耗时|成绩|用时|时间|通关)[：:\s]*"
    r"(?:(\d+)\s*分\s*)?(\d+)\s*[秒sS]?"
)

# "1:30" / "2:15" / "1:30.5" — 冒号格式，排除 22:41 这类视频时长
_RE_TIME_COLON = re.compile(r"(?<!\d)([0-5]?\d):(\d{2})(?:\.(\d+))?(?!\d)")

# 面板关键词
_RE_STATS = re.compile(
    r"(?:面板|攻击|防御|生命|精通|暴击|暴伤|充能|元素).*?\d+"
)


def _extract_speedrun_time(text: str) -> tuple[Optional[float], str]:
    """
    从文本中提取竞速通关时间，返回 (总秒数, 原始字符串)。
    未匹配到返回 (None, "")。

    支持格式:
      - "12秒" / "45s"         → 纯秒数
      - "1分30秒" / "2分15"    → 分+秒
      - "耗时12秒" / "成绩45s" → 带前缀
      - "1:30" / "2:15.5"     → 冒号格式
    """
    # 按优先级尝试，最常见的放前面

    # 1. "12秒" / "45s" — 最常见格式，先匹配
    m = _RE_TIME_SEC.search(text)
    if m:
        total = int(m.group(1))
        if total <= 300:
            return total, m.group()

    # 2. "1分30秒" / "2分15"
    m = _RE_TIME_MIN_SEC.search(text)
    if m:
        total = int(m.group(1)) * 60 + int(m.group(2))
        return total, m.group()

    # 3. "耗时12秒" / "成绩45s" / "用时1分30"
    m = _RE_TIME_PREFIX.search(text)
    if m:
        if m.group(1):
            total = int(m.group(1)) * 60 + int(m.group(2))
        else:
            total = int(m.group(2))
        return total, m.group()

    # 4. "1:30" / "2:15.5" — 冒号格式
    m = _RE_TIME_COLON.search(text)
    if m:
        mins = int(m.group(1))
        secs = int(m.group(2))
        ms = float(f"0.{m.group(3)}") if m.group(3) else 0.0
        total = mins * 60 + secs + ms
        if total <= 600:
            return total, m.group()

    return None, ""


# ============================================================
# 结果 & 分析
# ============================================================

@dataclass
class BuildInfo:
    """从文本中提取的角色/配置信息"""
    characters: list[str] = field(default_factory=list)
    weapons: list[str] = field(default_factory=list)
    constellation: dict[str, int] = field(default_factory=dict)
    refinement: dict[str, int] = field(default_factory=dict)
    talent_levels: list[str] = field(default_factory=list)
    speedrun_time_seconds: Optional[float] = None   # 竞速通关总秒数
    speedrun_time_raw: str = ""                      # 原始时间字符串
    raw_matches: list[str] = field(default_factory=list)

    def is_empty(self) -> bool:
        return not (self.characters or self.weapons or self.constellation
                     or self.refinement or self.talent_levels
                     or self.speedrun_time_seconds)


def analyze_text(title: str, description: str = "", tags: list[str] = None) -> BuildInfo:
    """
    分析标题 + 简介 + 标签，提取角色配置信息。

    返回 BuildInfo。如果文本中没有任何可识别信息，is_empty() 为 True。
    """
    _ensure_loaded()

    # 合并所有文本
    parts = [title]
    if description:
        parts.append(description)
    if tags:
        parts.append(" ".join(tags))
    full_text = "\n".join(parts)

    info = BuildInfo()

    # 0. 检测竞速时间
    seconds, raw = _extract_speedrun_time(full_text)
    info.speedrun_time_seconds = seconds
    info.speedrun_time_raw = raw

    # 1. 检测命座+精炼简写 (如 "胡桃6+1")
    for m in _RE_BUILD_SHORT.finditer(full_text):
        c_val = int(m.group(1))
        r_val = int(m.group(2))
        prefix = full_text[:m.start()]
        for alias, name in sorted(_alias_to_character.items(), key=lambda x: -len(x[0])):
            if prefix.endswith(alias) or alias in prefix[-20:]:
                info.constellation[name] = c_val
                info.characters.append(name)
                info.refinement[f"未知武器_{name}"] = r_val
                break

    # 2. 检测命座 (如 "2命胡桃", "C6胡桃", "满命")
    for m in _RE_CONSTELLATION.finditer(full_text):
        if m.group(3):  # 满命
            c_val = 6
        elif m.group(1):
            c_val = int(m.group(1))
        else:
            c_val = int(m.group(2))

        context = full_text[max(0, m.start() - 30):m.end() + 30]
        for alias, name in sorted(_alias_to_character.items(), key=lambda x: -len(x[0])):
            if alias in context:
                info.constellation[name] = c_val
                if name not in info.characters:
                    info.characters.append(name)
                break

    # 3. 检测武器精炼
    for m in _RE_REFINEMENT.finditer(full_text):
        r_val = int(m.group(1) or m.group(2))
        context = full_text[max(0, m.start() - 30):m.end() + 30]
        for alias, name in sorted(_alias_to_weapon.items(), key=lambda x: -len(x[0])):
            if alias in context:
                info.refinement[name] = r_val
                if name not in info.weapons:
                    info.weapons.append(name)
                break

    # 4. 检测角色名（独立出现）
    for alias, name in _alias_to_character.items():
        if alias in full_text and name not in info.characters:
            info.characters.append(name)

    # 5. 检测武器名
    for alias, name in _alias_to_weapon.items():
        if alias in full_text and name not in info.weapons:
            info.weapons.append(name)

    # 6. 检测天赋
    for m in _RE_TALENT.finditer(full_text):
        info.talent_levels.append(f"{m.group(1)}/{m.group(2)}/{m.group(3)}")

    # 7. 检测面板信息
    for m in _RE_STATS.finditer(full_text):
        info.raw_matches.append(m.group())

    return info


# ============================================================
# 预筛选 — 判断视频是否值得下载
# ============================================================

def should_download(title: str, description: str = "", tags: list[str] = None) -> tuple[bool, str]:
    """
    根据标题/简介判断视频是否值得下载。

    返回 (是否下载, 原因)
    """
    full_text = title + " " + description

    # 排除非攻略/配置类内容
    exclude_keywords = ["直播", "抽卡", "整活", "搞笑", "剧情", "尘歌壶", "纯享版"]
    for kw in exclude_keywords:
        if kw in full_text.lower():
            return False, f"非攻略内容: {kw}"

    # 排除纯录播（无配置展示）
    if "录播" in full_text and "竞速" not in full_text and "配置" not in full_text:
        return False, "纯录播"

    # 检查是否有竞速时间（标题或简介中必须有类似 "12s" / "1分30" / "1:30" 的时间）
    # 注意：检查原始文本，不要用 lower()
    seconds, _ = _extract_speedrun_time(full_text)
    if seconds is None:
        return False, "未找到竞速时间（标题/简介中缺少 如 12s、1分30秒 等通关时间标识）"

    return True, "ok"
