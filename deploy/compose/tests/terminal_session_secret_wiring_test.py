"""The terminal's session secret is minted on compose (offline: no stack, no docker).

Without ``VEXA_TERMINAL_SESSION_SECRET`` a browser sign-in is an ordinary key, and agent-api refuses
every act only a person's session may do: adding or inviting workspace members among them.
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

from workspace_store_wiring_test import ROOT, _env, _service

MINT = ROOT / "deploy" / "compose" / "mint-dev-env.sh"
KEY = "VEXA_TERMINAL_SESSION_SECRET"


def _values(env_file: Path) -> list[str]:
    return re.findall(rf"^{KEY}=(.*)$", env_file.read_text(), flags=re.M)


def test_admin_api_and_terminal_get_the_same_secret():
    for service in ("admin-api", "terminal"):
        assert _env(_service(service), KEY) == "${VEXA_TERMINAL_SESSION_SECRET:-}"


def test_mint_dev_env_mints_it_once_and_adds_it_to_an_older_env(tmp_path):
    env_file = tmp_path / ".env"
    subprocess.run(["bash", str(MINT), str(env_file)], check=True, capture_output=True)
    (minted,) = _values(env_file)
    assert re.fullmatch(r"[0-9a-f]{64}", minted)

    subprocess.run(["bash", str(MINT), str(env_file)], check=True, capture_output=True)
    assert _values(env_file) == [minted], "a minted secret is kept on the next run"

    env_file.write_text(env_file.read_text().replace(f"{KEY}={minted}\n", ""))
    subprocess.run(["bash", str(MINT), str(env_file)], check=True, capture_output=True)
    (added,) = _values(env_file)
    assert re.fullmatch(r"[0-9a-f]{64}", added), "an .env from before the key existed gets one"
