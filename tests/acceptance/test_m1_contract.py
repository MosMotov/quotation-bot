from pathlib import Path


def test_datetime_now_is_isolated_to_clock_module() -> None:
    offenders = []
    for path in Path("src/app").rglob("*.py"):
        if path.name != "clock.py" and "datetime.now(" in path.read_text(
            encoding="utf-8"
        ):
            offenders.append(path.as_posix())
    assert offenders == []
