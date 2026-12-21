import pytest

from wedge.cli import build_parser, main


@pytest.mark.parametrize("command", ["scan", "settle", "report"])
def test_stub_subcommand_runs(command, capsys):
    assert main([command]) == 0
    out = capsys.readouterr().out
    assert f"wedge {command}: not implemented yet" in out


def test_no_command_exits_with_usage_error(capsys):
    with pytest.raises(SystemExit) as exc:
        main([])
    assert exc.value.code == 2
    assert "usage: wedge" in capsys.readouterr().err


def test_unknown_command_exits_with_usage_error():
    with pytest.raises(SystemExit) as exc:
        main(["bogus"])
    assert exc.value.code == 2


def test_parser_prog_name():
    assert build_parser().prog == "wedge"
