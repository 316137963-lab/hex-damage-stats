from __future__ import annotations

import json
import os
import tempfile
import unicodedata
from collections.abc import Mapping
from pathlib import Path

from damage_data import parse_multiplier


DEFAULT_MULTIPLIERS = {
    "恶非留丝#33630": "1.20",
    "SupLife丶#27720": "1.20",
    "直道相思了无益#10284": "1.20",
}


def normalize_rules(mapping) -> dict[str, str]:
    """Validate a name-to-multiplier table without changing its input."""
    if not isinstance(mapping, Mapping):
        raise ValueError("队员倍率设置必须是名字与倍率的对应表")
    normalized = {}
    seen = set()
    for raw_name, raw_multiplier in mapping.items():
        if not isinstance(raw_name, str):
            raise ValueError("队员名字必须是文字")
        if any(unicodedata.category(char) in ("Cc", "Cf", "Cs") for char in raw_name):
            raise ValueError("队员名字不能包含换行或控制字符")
        name = raw_name.strip()
        if not name:
            raise ValueError("队员名字不能为空")
        folded = name.casefold()
        if folded in seen:
            raise ValueError(f"队员名字重复：{name}")
        if raw_multiplier is None or not str(raw_multiplier).strip():
            raise ValueError(f"请填写 {name} 的基础倍率")
        try:
            factor = parse_multiplier(raw_multiplier)
        except ValueError as exc:
            raise ValueError(f"{name} 的基础倍率无效：{exc}") from None
        number = format(factor, "f")
        whole, _, fraction = number.partition(".")
        normalized[name] = whole + "." + fraction.rstrip("0").ljust(2, "0")
        seen.add(folded)
    return normalized


def lookup_multiplier(name: str, rules) -> str:
    folded = str(name).strip().casefold()
    return next((value for player, value in rules.items() if player.casefold() == folded), "1.00")


class MultiplierSettings:
    def __init__(self, path):
        self.path = Path(path)
        self.rules = dict(DEFAULT_MULTIPLIERS)

    def load(self) -> dict[str, str]:
        try:
            raw = self.path.read_text(encoding="utf-8-sig")
        except FileNotFoundError:
            self.rules = dict(DEFAULT_MULTIPLIERS)
            return dict(self.rules)
        except UnicodeError:
            raise ValueError("倍率设置文件无法按 UTF-8 读取") from None
        try:
            data = json.loads(raw)
        except (json.JSONDecodeError, ValueError):
            raise ValueError("倍率设置文件不是有效的 JSON") from None
        if (not isinstance(data, dict) or type(data.get("version")) is not int
                or data["version"] != 1 or "player_multipliers" not in data):
            raise ValueError("倍率设置文件格式不正确或版本不支持")
        rules = normalize_rules(data["player_multipliers"])
        self.rules = rules
        return dict(rules)

    def save(self, rules) -> dict[str, str]:
        normalized = normalize_rules(rules)
        content = json.dumps({"version": 1, "player_multipliers": normalized},
                             ensure_ascii=False, indent=2) + "\n"
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8",
                                             dir=self.path.parent, prefix=self.path.name + ".",
                                             suffix=".tmp", delete=False) as handle:
                temporary = Path(handle.name)
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        self.rules = normalized
        return dict(normalized)
