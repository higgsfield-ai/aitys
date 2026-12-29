import json
import subprocess
import tomllib
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from harbor.agents.installed.base import NonZeroAgentExitCodeError
from harbor.agents.installed.pi import Pi as HarborPi
from harbor.environments.base import ExecResult
from harbor.models.trial.error_policy import policy_for

from aitys.pi_agent import Pi

TASKS = sorted((Path(__file__).parent.parent / "tasks").iterdir())


def agent(tmp_path, **kwargs):
    return Pi(logs_dir=tmp_path, model_name="openrouter/x/y", environment_logs_dir=tmp_path, **kwargs)


def shell(tmp_path):
    (tmp_path / ".nvm").mkdir()
    (tmp_path / ".nvm/nvm.sh").write_text('PATH="$HOME/.nvm:$PATH"\npi() { echo "$@" > "$HOME/pi-args"; }\n')
    (tmp_path / ".nvm/ffprobe").write_text(
        '#!/bin/sh\n'
        'for film do :; done\n'
        'case "$(cat "$film" 2>/dev/null)" in\n'
        '  playable) echo 10 ;;\n'
        '  "single frame") echo 1 ;;\n'
        '  "audio only") : ;;\n'
        '  *) exit 1 ;;\n'
        'esac\n'
    )
    (tmp_path / ".nvm/ffprobe").chmod(0o755)

    def execute(command, **kwargs):
        r = subprocess.run(
            ["bash", "-c", f"export HOME={tmp_path}; {command}"],
            cwd=tmp_path, capture_output=True, text=True, timeout=20,
        )
        return ExecResult(return_code=r.returncode, stdout=r.stdout, stderr=r.stderr)

    environment = AsyncMock()
    environment.exec.side_effect = execute
    return environment


def test_defaults(tmp_path):
    pi = agent(tmp_path)
    assert pi._version == "1.5.2"
    assert "--thinking max" in pi.build_cli_flags()
    assert pi.extra_env["PI_EVALS_MODEL"] == "openrouter/x/y:max"


@pytest.mark.asyncio
async def test_configure_writes_the_retry_setting(tmp_path):
    await agent(tmp_path).configure(shell(tmp_path))
    settings = json.loads((tmp_path / ".pi/agent/settings.json").read_text())
    assert settings == {"retry": {"maxRetries": 3, "baseDelayMs": 20000}}
    assert (tmp_path / "pi-args").read_text() == "update --models\n"


async def run_ending_with(tmp_path, monkeypatch, *replies):
    monkeypatch.setattr(HarborPi, "run", AsyncMock())
    (tmp_path / "pi.txt").write_text(
        "".join(json.dumps({"type": "message_end", "message": {"role": "assistant", **r}}) + "\n" for r in replies)
    )
    await agent(tmp_path).run("x", shell(tmp_path), None)


@pytest.mark.asyncio
async def test_a_run_that_recovers_from_a_model_error_passes(tmp_path, monkeypatch):
    failed = {"stopReason": "error", "errorMessage": "429 Rate limit exceeded"}
    await run_ending_with(tmp_path, monkeypatch, failed, {"stopReason": "stop"})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "raw_stop", "film", "retried"),
    [
        ("429 Rate limit exceeded", None, None, True),
        ("502 Provider returned error", None, None, True),
        ("Connection error.", None, None, True),
        ("Provider finish_reason: error", "error", None, True),
        ('402: {"message":"Insufficient credits","code":402}', None, None, True),
        ("413 Request Entity Too Large", None, None, False),
        ("422 Unprocessable Entity", None, None, False),
        ('502: {"message":"Upstream status 400","code":502}', None, None, True),
        ('403: {"code":403,"metadata":{"reasons":["violence"],"flagged_input":"..."}}', None, None, False),
        ('403: {"code":403,"metadata":{"error_type":"refusal"}}', None, None, False),
        ('403: {"code":403,"message":"Key limit exceeded"}', None, None, True),
        ('Provider returned error\n{"error":{"type":"invalid_request_error"}}', None, None, False),
        ("400 Provider returned error", None, None, False),
        ("This request was declined for safety reasons", "refusal", None, False),
        ("Provider finish_reason: content_filter", "content_filter", None, False),
        ("502 Provider returned error", None, ("final.mp4", "half written"), True),
        ("502 Provider returned error", None, ("final.mp4", "single frame"), True),
        ("502 Provider returned error", None, ("final.mp4", "audio only"), True),
        ("429 Rate limit exceeded", None, ("deliver/final.mp4", "single frame"), True),
        ("429 Rate limit exceeded", None, ("deliver/final.mp4", "audio only"), True),
        ("502 Provider returned error", None, ("final.mp4", "playable"), False),
        ("429 Rate limit exceeded", None, ("final.mp4", "playable"), False),
        ("429 Rate limit exceeded", None, ("deliver/final.mp4", "playable"), False),
    ],
)
async def test_harbor_retries_api_errors_and_keeps_films(tmp_path, monkeypatch, error, raw_stop, film, retried):
    if film:
        (tmp_path / film[0]).parent.mkdir(exist_ok=True)
        (tmp_path / film[0]).write_text(film[1])
    failed = {"stopReason": "error", "errorMessage": error, "rawStopReason": raw_stop}
    with pytest.raises(NonZeroAgentExitCodeError) as raised:
        await run_ending_with(tmp_path, monkeypatch, {"stopReason": "stop"}, failed)
    policy = policy_for(raised.type.__name__)
    assert (policy.should_retry, policy.has_valid_reward) == (retried, not retried)
    if film and not retried:
        assert f"last request failed ({error[:3]})" in str(raised.value)


@pytest.mark.parametrize("task", TASKS, ids=lambda t: t.name)
def test_tasks_follow_the_protocol(task):
    config = tomllib.loads((task / "task.toml").read_text())
    assert config["agent"] == {"network_mode": "no-network", "timeout_sec": 28800.0}
    assert config["verifier"]["network_mode"] == "no-network"
    environment = config["environment"]
    assert (environment["gpus"], environment["cpus"], environment["memory_mb"]) == (1, 8, 32768)
