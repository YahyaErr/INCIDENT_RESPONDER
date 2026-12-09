"""responder/tools.py: argument parsing and output that the responder (and Phase 5) rely on."""

import importlib.util
import shlex
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location(
    "tools", Path(__file__).resolve().parents[1] / "tools.py"
)
tools = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tools)


def test_window():
    assert tools.window_seconds("90s") == 90
    assert tools.window_seconds("15m") == 900
    assert tools.window_seconds("2h") == 7200
    for bad in ("", "15", "1w", "-5m", "5 m"):
        with pytest.raises(tools.Fail):
            tools.window_seconds(bad)


def test_parse_act_dry_run_and_token():
    a = tools.parse_act(
        ["rollback", '{"service":"payments","tag":"1.0.0"}', "--incident", "inc-1", "--dry-run"]
    )
    assert a["dry_run"] and a["params"] == {"service": "payments", "tag": "1.0.0"}
    b = tools.parse_act(["restart", '{"service":"orders"}', "--token", "t", "--incident", "i"])
    assert b["token"] == "t" and not b["dry_run"]


@pytest.mark.parametrize(
    "args",
    [
        ["restart", '{"service":"orders"}', "--incident", "i"],  # neither
        ["restart", '{"service":"orders"}', "--incident", "i", "--dry-run", "--token", "t"],
        ["restart", '{"service":"orders"}', "--dry-run"],  # no incident
        ["exec", "{}", "--incident", "i", "--dry-run"],
        ["restart", "[1]", "--incident", "i", "--dry-run"],
        ["restart", '{"incident_id":"x"}', "--incident", "i", "--dry-run"],
        ["restart", '{"service":"orders"}', "--incident", "i", "--dry-run", "--force"],
    ],
)
def test_parse_act_rejects(args):
    with pytest.raises(tools.Fail):
        tools.parse_act(args)


def test_approve_command_round_trips_through_the_shell():
    params = {"service": "payments", "key": "PROVIDER_URL", "value": "http://mock-provider:8000"}
    cmd = tools.approve_command("set_config", "inc-0001", params)
    assert cmd.startswith("make approve action=set_config incident=inc-0001 params=")
    argv = shlex.split(cmd)
    assert (
        argv[-1] == 'params={"service":"payments","key":"PROVIDER_URL",'
        '"value":"http://mock-provider:8000"}'
    )


def test_approve_command_quotes_awkward_values():
    cmd = tools.approve_command("set_config", "inc-1", {"value": "it's"})
    assert shlex.split(cmd)[-1] == 'params={"value":"it\'s"}'


def test_log_line_formats_json():
    line = (
        '{"level":"error","msg":"POST /refund failed","route":"/refund","status":500,'
        '"error":{"type":"KeyError","message":"amount"}}'
    )
    out = tools.log_line(line)
    assert out.startswith("error POST /refund failed [KeyError: amount]")
    assert "status=500" in out
    assert tools.log_line("plain text\n") == "plain text"


def test_print_prom_vector(capsys):
    tools.print_prom(
        {
            "resultType": "vector",
            "result": [{"metric": {"__name__": "up", "service": "orders"}, "value": [0, "1"]}],
        }
    )
    assert 'up{service="orders"}' in capsys.readouterr().out


def test_dispatch_on_program_name(capsys):
    assert tools.main(["/usr/local/bin/unknown"]) == 2
    assert tools.main(["/usr/local/bin/q"]) == 1  # usage error
