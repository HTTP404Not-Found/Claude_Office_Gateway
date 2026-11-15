"""模型名稱映射。

Office 外掛只認得 Claude 系列的模型名稱（例如 claude-sonnet-4-6），
而 MiniMax 等服務使用自己的模型名稱（MiniMax-M2.7 等）。
外掛端無法自訂模型名稱（官方文件：「Custom model names — Not configurable in v1」），
因此映射必須在 Gateway 端完成。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

# 對話中實際觀察到的外掛模型選單（claude-sonnet-4-6 / claude-opus-4-7 / claude-opus-4-6）
DEFAULT_ALIASES: Dict[str, str] = {
    "claude-sonnet-4-6": "",
    "claude-opus-4-7": "",
    "claude-opus-4-6": "",
}

# 常見的其他 Claude 名稱，設定時可一鍵加入
SUGGESTED_ALIASES: List[str] = [
    "claude-sonnet-4-6",
    "claude-opus-4-7",
    "claude-opus-4-6",
    "claude-sonnet-4-5",
    "claude-haiku-4-5",
    "claude-opus-4-5",
]


@dataclass
class ModelResolution:
    requested: str
    target: str
    source: str  # "alias" | "fallback" | "passthrough"

    @property
    def mapped(self) -> bool:
        return self.source in ("alias", "fallback")


def resolve_model(requested: str, aliases: Dict[str, str], fallback: str = "") -> ModelResolution:
    """把外掛送來的模型名解析成上游實際模型名。

    優先序：別名對照 > 設定檔的預設模型 > 原樣透傳。
    """
    name = (requested or "").strip()
    if name in aliases:
        mapped = (aliases[name] or "").strip()
        if mapped:
            return ModelResolution(name, mapped, "alias")
    if fallback:
        return ModelResolution(name, fallback, "fallback")
    return ModelResolution(name, name, "passthrough")


def exposed_model_ids(aliases: Dict[str, str], fallback: str = "") -> List[str]:
    """回傳應在 GET /v1/models 公布的模型 ID 集合。"""
    names = [alias for alias in aliases if alias]
    if not names and fallback:
        names = [fallback]
    return sorted(set(names))
