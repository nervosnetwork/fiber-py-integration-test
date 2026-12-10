from pathlib import Path
import subprocess

import pytest

from framework.util import get_project_root

ROOT = Path(get_project_root())
FIBER_SOURCE = ROOT / "fiber"


def pytest_ignore_collect(collection_path):
    if (
        collection_path.name.startswith("test_hosted_watchtower_")
        and (FIBER_SOURCE / "Cargo.toml").is_file()
    ):
        sdk_agent = FIBER_SOURCE / "tests/fiber-lsp-sdk-agent/Cargo.toml"
        sdk_session = FIBER_SOURCE / "crates/fiber-lsp-sdk/src/session.rs"
        if not sdk_agent.is_file() or not sdk_session.is_file():
            return True
        if "fn confirm_external_funding_onchain" not in sdk_session.read_text():
            return True
    return None


@pytest.fixture(scope="session")
def hosted_wallet_build(tmp_path_factory):
    from fcntl import LOCK_EX, flock

    if not (FIBER_SOURCE / "Cargo.toml").is_file():
        pytest.fail(
            "Fiber source is missing. Run make prepare from the repository root."
        )
    output = tmp_path_factory.mktemp("hosted-watchtower-wallet")
    with (ROOT / "download/fiber/hosted-wallet-build.lock").open("a") as lock:
        flock(lock, LOCK_EX)
        subprocess.run(
            [
                "sh",
                str(ROOT / "scripts/build_hosted_wallet.sh"),
                str(FIBER_SOURCE),
                str(output),
            ],
            check=True,
        )
    return output


@pytest.fixture(scope="class")
def hosted_watchtower_wallet(request, hosted_wallet_build):
    request.cls.hosted_wallet_assets = hosted_wallet_build
