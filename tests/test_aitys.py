import json
import subprocess
import tomllib
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from harbor.agents.installed.base import ApiRateLimitError
from harbor.agents.installed.pi import Pi as HarborPi
from harbor.environments.base import ExecResult

from aitys.pi_agent import Pi

TASKS = sorted((Path(__file__).parent.parent / "tasks").iterdir())


def agent(tmp_path, **kwargs):
    return Pi(logs_dir=tmp_path, model_name="openrouter/x/y", environment_logs_dir=tmp_path, **kwargs)


def shell(tmp_path):
    (tmp_path / ".nvm").mkdir()
    (tmp_path / ".nvm/nvm.sh").write_text('pi() { echo "$@" > "$HOME/pi-args"; }\n')

    def execute(command, **kwargs):
        r = subprocess.run(["bash", "-c", f"export HOME={tmp_path}; {command}"], capture_output=True, text=True, timeout=20)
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


@pytest.mark.asyncio
@pytest.mark.parametrize(("stops", "fails"), [(["stop", "error"], True), (["error", "stop"], False)])
async def test_only_a_run_that_ends_on_a_model_error_fails(tmp_path, monkeypatch, stops, fails):
    monkeypatch.setattr(HarborPi, "run", AsyncMock())
    (tmp_path / "pi.txt").write_text(
        "".join(
            json.dumps({"type": "message_end", "message": {"role": "assistant", "stopReason": s, "errorMessage": "429: Rate limit exceeded"}}) + "\n"
            for s in stops
        )
    )
    run = agent(tmp_path).run("x", shell(tmp_path), None)
    if fails:
        with pytest.raises(ApiRateLimitError):
            await run
    else:
        await run


@pytest.mark.parametrize("task", TASKS, ids=lambda t: t.name)
def test_tasks_follow_the_protocol(task):
    config = tomllib.loads((task / "task.toml").read_text())
    assert config["agent"] == {"network_mode": "no-network", "timeout_sec": 28800.0}
    assert config["verifier"]["network_mode"] == "no-network"
    environment = config["environment"]
    assert (environment["gpus"], environment["cpus"], environment["memory_mb"]) == (1, 8, 32768)
