"""Finds the selling rules: the private configuration folder, this repository's file, or examples.

The folder's ``strategy.yaml`` holds every droid's rules; T2-K2 reads its ``sell`` section, and each
stock's strategy and the ``yahoo_symbols`` in ``stocks.yaml``. ``t2config.py`` finds the folder.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from pydantic import TypeAdapter, ValidationError

from .config import Settings
from .strategy import Strategy, StrategyError, load_strategy, validate_strategy
from .t2config import SETTING, STOCKS, STRATEGY, ConfigFolder, ConfigFolderError, find_config

# This app's own folder: the checkout that holds src/ and examples/.
APP_DIR = Path(__file__).resolve().parents[2]
# This repository's own rules, used until T2_CONFIG_DIR is set.
OWN_FILE = Path("config") / "strategy.yaml"

_NEEDS = (STOCKS, STRATEGY)
_SYMBOLS = TypeAdapter(dict[str, str])


@dataclass(frozen=True)
class Rules:
    """The rules for a run, and where they came from.

    Attributes:
        strategy: The rules.
        source: What the run report records.
        is_example: True for the made-up example rules, wherever they were read from. Never place
            a real order on them.
        notes: Anything the operator should be told.
    """

    strategy: Strategy
    source: dict[str, object]
    is_example: bool
    notes: list[str] = field(default_factory=list)


def _read(path: Path) -> dict[str, Any]:
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError) as exc:
        raise StrategyError(f"can't read {path} ({type(exc).__name__})") from exc
    except yaml.YAMLError as exc:
        raise StrategyError(f"{path} is not valid YAML") from exc
    if not isinstance(raw, dict):
        raise StrategyError(f"{path} is not a set of named settings")
    return raw


def _stock_strategies(path: Path, stocks: dict[str, Any]) -> dict[str, str]:
    """Each listed stock's strategy, by its Trading212 ticker."""
    found: dict[str, str] = {}
    try:
        for market in stocks["markets"].values():
            for stock in market["tickers"]:
                ticker, name = stock["t212_ticker"], stock["strategy"]
                if not isinstance(ticker, str) or not isinstance(name, str) or ticker in found:
                    raise ValueError
                found[ticker] = name
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise StrategyError(
            f"{path}: every stock needs a t212_ticker and a strategy, and is listed once"
        ) from exc
    return found


def _check_names(path: Path, by_strategy: object, buy: object) -> None:
    """Stop on a misspelt strategy: its stocks would quietly sell the usual amount instead."""
    modes = buy.get("modes") if isinstance(buy, dict) else None
    known = set(modes) if isinstance(modes, dict) else set()
    names = by_strategy if isinstance(by_strategy, dict) else {}
    unknown = sorted(str(name) for name in names if name not in known)
    if unknown:
        raise StrategyError(f"{path}: sell.by_strategy has no such strategy: {', '.join(unknown)}")


def _from_folder(folder: ConfigFolder) -> Strategy:
    path = folder.file(STRATEGY)
    raw = _read(path)
    if set(raw) != {"buy", "sell"}:
        raise StrategyError(f"{path} must have the sections buy and sell, and no others")
    if not isinstance(raw["sell"], dict):
        raise StrategyError(f"{path}: sell is not a set of named settings")
    if "yahoo_symbols" in raw["sell"]:
        raise StrategyError(f"{path}: yahoo_symbols belongs in {STOCKS}")
    if "stock_strategies" in raw["sell"]:
        raise StrategyError(f"{path}: a stock's strategy belongs in {STOCKS}")
    by_strategy = raw["sell"].get("by_strategy")
    _check_names(path, by_strategy, raw["buy"])

    stocks = folder.file(STOCKS)
    listed = _read(stocks)
    try:
        symbols = _SYMBOLS.validate_python(listed.get("yahoo_symbols") or {})
    except ValidationError as exc:
        raise StrategyError(f"{stocks}: yahoo_symbols must map codes to symbols") from exc

    # Only needed, so only checked, when the strategies change what is sold.
    strategies = _stock_strategies(stocks, listed) if by_strategy else {}
    strategy = validate_strategy(
        {**raw["sell"], "yahoo_symbols": symbols, "stock_strategies": strategies}, path
    )
    # A setting left out would quietly take a default that the operator never chose.
    unset = [
        f"sell.{name}.{key}"
        for name, part in (("overbought", strategy.overbought), ("harvest", strategy.harvest))
        for key in type(part).model_fields
        if key not in part.model_fields_set
    ]
    if "max_orders_per_run" not in strategy.model_fields_set:
        unset.append("sell.max_orders_per_run")
    if unset:
        raise StrategyError(f"{path}: missing {', '.join(unset)}")
    return strategy


def _is_the_example(strategy: Strategy, app_dir: Path) -> bool:
    """Whether these are the example's rules, so a copy of it can't place an order either."""
    try:
        example = _from_folder(find_config(app_dir, None, _NEEDS))
    except (ConfigFolderError, StrategyError):
        return False
    unnamed: dict[str, Any] = {"yahoo_symbols": {}, "by_strategy": {}, "stock_strategies": {}}
    return strategy.model_copy(update=unnamed) == example.model_copy(update=unnamed)


def load_rules(settings: Settings, chosen: Path | None = None, app_dir: Path = APP_DIR) -> Rules:
    """Load the rules for a run.

    In order: ``--strategy``, or else ``T2_CONFIG_DIR`` or ``T2K2_STRATEGY_FILE``, or else this
    repository's own file, or else the examples. One that is asked for and is wrong stops the run.

    Args:
        settings: The environment's settings.
        chosen: A rules file named on the command line.
        app_dir: This app's own folder.

    Raises:
        StrategyError: If the rules are missing or invalid, or two settings name them.
    """
    notes: list[str] = []
    folder: ConfigFolder | None = None
    file = chosen
    if file is None:
        if settings.config_dir and settings.strategy_file:
            raise StrategyError(f"set {SETTING} or T2K2_STRATEGY_FILE, not both")
        file = settings.strategy_file
    if file is None and not settings.config_dir and (app_dir / OWN_FILE).exists():
        file = app_dir / OWN_FILE

    if file is not None:
        strategy = load_strategy(file)
        if strategy.by_strategy:
            raise StrategyError(f"{file}: by_strategy needs {SETTING}, whose {STOCKS} it looks up")
        source: dict[str, object] = {"folder": file.parent.name, "example": False, "commit": None}
    else:
        try:
            folder = find_config(app_dir, settings.config_dir, _NEEDS)
        except ConfigFolderError as exc:
            raise StrategyError(str(exc)) from exc
        strategy = _from_folder(folder)
        source = folder.summary()
        if folder.unused:
            notes.append(f"{folder.unused} exists but isn't used; set {SETTING} to use it")

    is_example = (folder is not None and folder.is_example) or _is_the_example(strategy, app_dir)
    source["example"] = is_example
    if is_example:
        notes.insert(0, "these are the made-up example rules, so no real order can be placed")
    return Rules(strategy, source, is_example, notes)
