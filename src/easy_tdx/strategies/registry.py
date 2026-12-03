"""Global Strategy Registry and Discovery Hub."""
from __future__ import annotations
from typing import Type, Any
from easy_tdx.strategies.base import BaseStrategy

STRATEGY_REGISTRY: dict[str, Type[BaseStrategy]] = {}
STRATEGY_ALIASES: dict[str, str] = {
    "weekly_big_bull_consolidation": "weekly_bull_flag",
}

def register_strategy(cls: Type[BaseStrategy]) -> Type[BaseStrategy]:
    if cls.name != "base_strategy":
        STRATEGY_REGISTRY[cls.name] = cls
    return cls

def register_alias(alias: str, target: str) -> None:
    """Register an alias for an existing strategy so it doesn't duplicate in the public UI list."""
    STRATEGY_ALIASES[alias] = target

def get_strategy(name: str, **kwargs) -> BaseStrategy:
    target = STRATEGY_ALIASES.get(name, name)
    if target not in STRATEGY_REGISTRY:
        raise ValueError(f"Unknown strategy: {name}. Available: {list(STRATEGY_REGISTRY.keys())}")
    return STRATEGY_REGISTRY[target](**kwargs)

def get_strategy_class(name: str) -> Type[BaseStrategy]:
    target = STRATEGY_ALIASES.get(name, name)
    if target not in STRATEGY_REGISTRY:
        raise ValueError(f"Unknown strategy: {name}. Available: {list(STRATEGY_REGISTRY.keys())}")
    return STRATEGY_REGISTRY[target]

def list_all_strategies() -> list[dict[str, Any]]:
    strategies = [
        {
            "name": cls.name,
            "display_name": cls.display_name,
            "category": cls.category,
            "description": cls.description,
            "params_schema": cls.params_schema,
            "params": cls.get_params_schema() if hasattr(cls, "get_params_schema") else [],
        }
        for cls in STRATEGY_REGISTRY.values()
    ]
    # 置顶 mainline_capital_chanlun (主线资金+缠论四维共振) 与 chanlun_resonance
    priority_order = {
        "mainline_capital_chanlun": 0,
        "chanlun_resonance": 1,
        "chanlun_dual_resonance": 2,
        "chanlun_strategy": 3,
    }
    strategies.sort(key=lambda s: (priority_order.get(s["name"], 99), s.get("category", ""), s["name"]))
    return strategies

list_strategies = list_all_strategies
