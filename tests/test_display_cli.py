from unittest.mock import Mock

import pytest

from romper.cli import main
from romper.commands import display


@pytest.fixture
def run_spy(monkeypatch):
    spy = Mock(return_value=0)
    monkeypatch.setattr(display, "run", spy)
    return spy


def test_stop_requires_an_explicit_display(run_spy, capsys):
    with pytest.raises(SystemExit) as exit_info:
        main(["display", "stop"])
    assert exit_info.value.code == 2
    assert "the following arguments are required: display" in capsys.readouterr().err
    run_spy.assert_not_called()


def test_stop_passes_the_explicit_display(run_spy):
    assert main(["display", "stop", ":78"]) == 0
    run_spy.assert_called_once()
    args = run_spy.call_args.args[0]
    assert args.action == "stop"
    assert args.display == ":78"


def test_status_defaults_to_the_primary_display(run_spy):
    assert main(["display", "status"]) == 0
    run_spy.assert_called_once()
    args = run_spy.call_args.args[0]
    assert args.action == "status"
    assert args.display == ":77"
