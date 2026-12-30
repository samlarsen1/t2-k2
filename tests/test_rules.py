"""Where the selling rules come from, and that example rules never place an order."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from t2k2 import cli, rules
from t2k2.config import Settings
from t2k2.strategy import StrategyError, load_strategy
from t2k2.t2config import find_config

from .payloads import POSITIONS
from .test_cli import CREDS, isolated_env, patch_io  # noqa: F401
from .test_harvest import FakeBroker

EXAMPLES = rules.APP_DIR / "examples"
OWN = "harvest: {min_gain_pct: 33}\n"


@pytest.fixture
def app(tmp_path: Path) -> Path:
    """A clone of this repository with only its examples, beside a filled-in t2-config."""
    app = tmp_path / "t2-k2"
    shutil.copytree(EXAMPLES, app / "examples")
    folder = tmp_path / "t2-config"
    folder.mkdir()
    for name in ("stocks", "strategy"):
        shutil.copy(EXAMPLES / f"{name}.example.yaml", folder / f"{name}.yaml")
    edit(folder / "strategy.yaml", "min_gain_pct: 50.0", "min_gain_pct: 45.0")
    edit(folder / "stocks.yaml", "yahoo_symbols: {}", "yahoo_symbols: {KO_US_EQ: KOX}")
    return app


def edit(path: Path, old: str, new: str) -> None:
    text = path.read_text()
    assert old in text
    path.write_text(text.replace(old, new, 1))


def settings(config_dir: str | None = None, strategy_file: Path | None = None) -> Settings:
    return Settings("k", "s", config_dir=config_dir, strategy_file=strategy_file)


def own_file(app: Path) -> Path:
    (app / "config").mkdir()
    path = app / "config" / "strategy.yaml"
    path.write_text(OWN)
    return path


def test_the_private_folder_wins_over_this_repositorys_file(app: Path) -> None:
    own_file(app)
    loaded = rules.load_rules(settings("../t2-config"), app_dir=app)
    assert loaded.strategy.harvest.min_gain_pct == 45
    assert loaded.strategy.yahoo_symbols == {"KO_US_EQ": "KOX"}
    assert loaded.source == {"folder": "t2-config", "example": False, "commit": None}
    assert not loaded.is_example


def test_this_repositorys_file_is_used_until_the_folder_is_set(app: Path) -> None:
    own_file(app)
    loaded = rules.load_rules(settings(), app_dir=app)
    assert loaded.strategy.harvest.min_gain_pct == 33
    assert not loaded.is_example


def test_without_either_the_examples_are_used_and_say_so(app: Path) -> None:
    loaded = rules.load_rules(settings(), app_dir=app)
    assert loaded.is_example
    assert loaded.source["example"] is True
    assert "no real order" in loaded.notes[0]
    assert "t2-config exists but isn't used" in loaded.notes[1]


def test_a_wrong_folder_stops_and_never_falls_back(app: Path) -> None:
    own_file(app)
    with pytest.raises(StrategyError, match="t2-confg"):
        rules.load_rules(settings("../t2-confg"), app_dir=app)


def test_two_settings_that_name_the_rules_are_refused(app: Path) -> None:
    with pytest.raises(StrategyError, match="not both"):
        rules.load_rules(settings("../t2-config", own_file(app)), app_dir=app)


@pytest.mark.parametrize(
    ("name", "old", "new", "problem"),
    [
        ("strategy", "\nsell:", "\nshared: {}\nsell:", "no others"),
        ("strategy", "\nsell:", "\nsel:", "no others"),
        ("strategy", "    min_gain_pct: 45.0", "    min_gain_pc: 45.0", "min_gain_pc"),
        # Left out, it would become a default nobody chose
        ("strategy", "limit_offset_pct: 0.5", "# gone", "missing sell.harvest.limit_offset_pct"),
        ("strategy", "  max_orders_per_run: 1\n", "", "missing sell.max_orders_per_run"),
        ("strategy", "  exclude_tickers: []", "  yahoo_symbols: {}", "belongs in stocks.yaml"),
        ("stocks", "{KO_US_EQ: KOX}", "[KO]", "yahoo_symbols"),
        ("stocks", "markets:", "markets: [", "not valid YAML"),
    ],
)
def test_mistakes_in_the_folder_stop_the_run(
    app: Path, name: str, old: str, new: str, problem: str
) -> None:
    edit(app.parent / "t2-config" / f"{name}.yaml", old, new)
    with pytest.raises(StrategyError, match=problem):
        rules.load_rules(settings("../t2-config"), app_dir=app)


def sell_section(path: Path) -> str:
    text = path.read_text().split("\nsell:\n", 1)[1]
    return "\n".join(line.removeprefix("  ") for line in text.splitlines())


@pytest.mark.parametrize("how", ["not set", "folder", "variable", "option"])
def test_example_rules_never_place_an_order(
    how: str, app: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Whichever way the example rules arrive, a real run stops before reaching Trading212."""
    for name, value in CREDS.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("T2K2_STRATEGY_FILE")
    copied = tmp_path / "copied.yaml"
    copied.write_text(sell_section(EXAMPLES / "strategy.example.yaml"))
    argv = ["--execute"]
    if how == "folder":
        for name in ("stocks", "strategy"):
            target = tmp_path / "t2-config" / f"{name}.yaml"
            shutil.copy(EXAMPLES / f"{name}.example.yaml", target)
        monkeypatch.setenv("T2_CONFIG_DIR", str(tmp_path / "t2-config"))
    elif how == "variable":
        monkeypatch.setenv("T2K2_STRATEGY_FILE", str(copied))
    elif how == "option":
        argv += ["--strategy", str(copied)]
    load = rules.load_rules
    monkeypatch.setattr(cli, "load_rules", lambda given, chosen: load(given, chosen, app))

    def no_client(*args: object, **kwargs: object) -> None:
        raise AssertionError("reached Trading212")

    monkeypatch.setattr(cli, "Trading212Client", no_client)
    assert cli.main(argv) == cli.EXIT_CONFIG
    report = json.loads(next((tmp_path / "runs").glob("*.json")).read_text())
    assert report["status"] == "config_error"
    assert "example rules" in report["errors"][0]
    assert report["result"]["config"]["example"] is True


def test_a_dry_run_works_on_the_examples(
    app: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    for name, value in CREDS.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("T2K2_STRATEGY_FILE")
    load = rules.load_rules
    monkeypatch.setattr(cli, "load_rules", lambda given, chosen: load(given, chosen, app))
    broker = FakeBroker(POSITIONS)
    patch_io(monkeypatch, broker)
    assert cli.main([]) == cli.EXIT_OK
    assert broker.placed == []


def test_real_rules_from_the_folder_can_place_orders(
    app: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The guard stops only the examples."""
    for name, value in CREDS.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("T2K2_STRATEGY_FILE")
    path = tmp_path / "t2-config" / "strategy.yaml"
    for old, new in (("rsi_min: 80.0", "rsi_min: 70.0"), ("min_signals: 3", "min_signals: 1")):
        edit(path, old, new)
    monkeypatch.setenv("T2_CONFIG_DIR", str(tmp_path / "t2-config"))
    broker = FakeBroker(POSITIONS)
    patch_io(monkeypatch, broker)
    monkeypatch.setattr("t2k2.harvest.time.sleep", lambda _: None)
    assert cli.main(["--execute"]) == cli.EXIT_OK
    assert broker.placed
    report = json.loads(next((tmp_path / "runs").glob("*.json")).read_text())
    assert report["result"]["config"]["folder"] == "t2-config"


def test_the_examples_are_complete() -> None:
    assert find_config(rules.APP_DIR, None, ("stocks.yaml", "strategy.yaml")).is_example


def test_a_file_of_its_own_still_loads(tmp_path: Path) -> None:
    path = tmp_path / "mine.yaml"
    path.write_text(OWN)
    assert load_strategy(path).harvest.min_gain_pct == 33


BY_STRATEGY = """\nsell:
  by_strategy:
    aggressive: { gain_fraction: 0.1, max_position_sell_pct: 5.0 }
"""


def test_the_folder_says_how_much_each_strategy_sells(app: Path) -> None:
    edit(app.parent / "t2-config" / "strategy.yaml", "\nsell:\n", BY_STRATEGY)
    loaded = rules.load_rules(settings("../t2-config"), app_dir=app)
    amounts, name = loaded.strategy.harvest_for("PG_US_EQ")
    assert (amounts.gain_fraction, amounts.max_position_sell_pct, name) == (0.1, 5, "aggressive")
    assert amounts.order_expiry_days == loaded.strategy.harvest.order_expiry_days
    for ticker in ("KO_US_EQ", "NOT_LISTED_EQ"):
        assert loaded.strategy.harvest_for(ticker) == (loaded.strategy.harvest, None)


@pytest.mark.parametrize(
    ("name", "old", "new", "problem"),
    [
        ("strategy", "    aggressive: { g", "    agressive: { g", "no such strategy: agressive"),
        ("strategy", ", max_position_sell_pct: 5.0 }", " }", "max_position_sell_pct"),
        ("strategy", "gain_fraction: 0.1,", "gain_fraction: 0,", "greater than 0"),
        ("strategy", "  by_strategy:\n    aggressive: {", "  by_strategy: [", "strategy.yaml"),
        ("strategy", "\nsell:\n", "\nsell:\n  stock_strategies: {}\n", "belongs in stocks.yaml"),
        ("stocks", "        strategy: aggressive\n", "", "needs a t212_ticker and a strategy"),
        ("stocks", "PG_US_EQ", "KO_US_EQ", "listed once"),
    ],
)
def test_mistakes_in_the_strategies_stop_the_run(
    app: Path, name: str, old: str, new: str, problem: str
) -> None:
    folder = app.parent / "t2-config"
    edit(folder / "strategy.yaml", "\nsell:\n", BY_STRATEGY)
    edit(folder / f"{name}.yaml", old, new)
    with pytest.raises(StrategyError, match=problem):
        rules.load_rules(settings("../t2-config"), app_dir=app)


def test_a_file_of_its_own_cant_sell_by_strategy(app: Path, tmp_path: Path) -> None:
    path = tmp_path / "mine.yaml"
    path.write_text("by_strategy: {mild: {gain_fraction: 0.1, max_position_sell_pct: 5}}\n")
    with pytest.raises(StrategyError, match="needs T2_CONFIG_DIR"):
        rules.load_rules(settings(), path, app)


def test_example_rules_with_strategies_added_are_still_the_example(app: Path) -> None:
    folder = app.parent / "t2-config"
    shutil.copy(EXAMPLES / "strategy.example.yaml", folder / "strategy.yaml")
    edit(folder / "strategy.yaml", "\nsell:\n", BY_STRATEGY)
    assert rules.load_rules(settings("../t2-config"), app_dir=app).is_example
