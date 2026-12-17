"""Split tests between isolated CI runners and share private servers."""

import os
import subprocess
from collections.abc import Iterator
from typing import cast

import pytest


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption("--test-shards", type=int, default=1)
    parser.addoption("--test-shard", type=int, default=1)


def pytest_configure(config: pytest.Config) -> None:
    shards = cast(int, config.getoption("test_shards"))
    shard = cast(int, config.getoption("test_shard"))
    if not 1 <= shard <= shards:
        raise pytest.UsageError("Require 1 <= --test-shard <= --test-shards")


def pytest_collection_modifyitems(
    config: pytest.Config, items: list[pytest.Item]
) -> None:
    shards = cast(int, config.getoption("test_shards"))
    shard = cast(int, config.getoption("test_shard"))
    if shards == 1:
        return
    selected: list[pytest.Item] = []
    deselected: list[pytest.Item] = []
    for index, item in enumerate(items):
        (selected if index % shards == shard - 1 else deselected).append(item)
    items[:] = selected
    config.hook.pytest_deselected(items=deselected)


@pytest.fixture
def xvfb_server(monkeypatch: pytest.MonkeyPatch) -> Iterator[subprocess.Popen[bytes]]:
    """A private X server with Xorg's input handling and XTEST, as $DISPLAY."""
    read, write = os.pipe()
    server = subprocess.Popen(
        ["Xvfb", "-displayfd", str(write), "-nolisten", "tcp"],
        pass_fds=[write],
        stderr=subprocess.DEVNULL,
    )
    os.close(write)
    try:
        with os.fdopen(read) as numbers:
            display = ":" + numbers.readline().strip()
        assert display != ":", "Xvfb did not report its display"
        monkeypatch.setenv("DISPLAY", display)
        monkeypatch.delenv("XAUTHORITY", raising=False)
        yield server
    finally:
        server.terminate()
        server.wait(timeout=5)


@pytest.fixture
def xvfb_display(xvfb_server: subprocess.Popen[bytes]) -> str:
    return os.environ["DISPLAY"]
