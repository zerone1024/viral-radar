from __future__ import annotations

from pathlib import Path
from typing import Callable

from fastapi.testclient import TestClient
import pytest

from app.core.clock import ManualClock
from app.core.config import AppConfig
from app.core.safe_media import SafeMediaFetcher
from app.main import ServiceContainer, create_app

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def manual_clock() -> ManualClock:
    return ManualClock("2026-12-09T19:00:00.000000+08:00")


@pytest.fixture
def make_container(tmp_path: Path, manual_clock: ManualClock) -> Callable[..., ServiceContainer]:
    created: list[ServiceContainer] = []

    def _factory(
        *,
        sub_dir: str = "default",
        clock: ManualClock | None = None,
        media_fetcher: SafeMediaFetcher | None = None,
        enable_background_workers: bool = False,
        enable_scheduler: bool = False,
        enable_lease_reaper: bool = True,
        **cfg_overrides,
    ) -> ServiceContainer:
        data_dir = tmp_path / sub_dir
        cfg = AppConfig(
            data_dir=data_dir,
            worker_api_token="test_worker_token_secret_123",
            collector_mode="mock",
            l1_mode="mock",
            transcript_mode="mock",
            enable_background_workers=enable_background_workers,
            enable_scheduler=enable_scheduler,
            enable_lease_reaper=enable_lease_reaper,
        )
        for k, v in cfg_overrides.items():
            setattr(cfg, k, v)
        c = ServiceContainer(config=cfg, clock=clock or manual_clock, media_fetcher=media_fetcher)
        c.startup()
        created.append(c)
        return c

    yield _factory

    for c in created:
        c.shutdown()


@pytest.fixture
def make_client(tmp_path: Path, manual_clock: ManualClock):
    clients: list[TestClient] = []

    def _factory(
        *,
        sub_dir: str = "api",
        clock: ManualClock | None = None,
        media_fetcher: SafeMediaFetcher | None = None,
        enable_background_workers: bool = False,
        enable_scheduler: bool = False,
        enable_lease_reaper: bool = True,
        **cfg_overrides,
    ) -> tuple[TestClient, ServiceContainer]:
        data_dir = tmp_path / sub_dir
        cfg = AppConfig(
            data_dir=data_dir,
            worker_api_token="test_worker_token_secret_123",
            collector_mode="mock",
            l1_mode="mock",
            transcript_mode="mock",
            enable_background_workers=enable_background_workers,
            enable_scheduler=enable_scheduler,
            enable_lease_reaper=enable_lease_reaper,
        )
        for k, v in cfg_overrides.items():
            setattr(cfg, k, v)
        app = create_app(config=cfg, clock=clock or manual_clock, media_fetcher=media_fetcher)
        tc = TestClient(app)
        tc.__enter__()
        clients.append(tc)
        return tc, app.state.container

    yield _factory

    for tc in clients:
        tc.__exit__(None, None, None)
