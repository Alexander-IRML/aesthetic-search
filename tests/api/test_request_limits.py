import asyncio

import httpx
import pytest

from artsearch.api.app import create_app
from artsearch.api.config import SearchApiConfig
from .test_app import _Service, _image_bytes


def test_chunked_oversize_is_rejected_before_parser(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_spool(*args, **kwargs):
        pytest.fail("oversized request reached the multipart parser")

    monkeypatch.setattr("starlette.formparsers.SpooledTemporaryFile", no_spool)
    app = create_app(api_config=SearchApiConfig(max_upload_bytes=1000), service=_Service())

    async def scenario():
        async def chunks():
            for _ in range(40):
                yield b"x" * 1024

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            return await client.post(
                "/api/search-by-image", content=chunks(),
                headers={"Content-Type": "multipart/form-data; boundary=test"},
            )

    assert asyncio.run(scenario()).status_code == 413


@pytest.mark.parametrize("extra", ["image", "unused", "session_key"])
def test_extra_files_and_duplicate_fields_are_rejected(extra: str) -> None:
    app = create_app(api_config=SearchApiConfig(), service=_Service())

    async def scenario():
        files = [("image", ("query.png", _image_bytes(), "image/png"))]
        files.append((extra, (None, "duplicate") if extra == "session_key" else (
            "extra.png", _image_bytes(), "image/png"
        )))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            return await client.post(
                "/api/search-by-image", files=files, data={"session_key": "test-session-1234"}
            )

    assert asyncio.run(scenario()).status_code == 400


def test_upload_admission_releases_after_timeout() -> None:
    config = SearchApiConfig(max_concurrent_uploads=1, upload_timeout_seconds=0.05)
    app = create_app(api_config=config, service=_Service())

    async def scenario():
        entered = asyncio.Event()

        async def slow_upload():
            entered.set()
            await asyncio.sleep(10)
            yield b"x"

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            first = asyncio.create_task(client.post("/api/search-by-image", content=slow_upload()))
            await entered.wait()
            busy = await client.post("/api/search-by-image", content=b"x")
            timed_out = await first
            good = await client.post(
                "/api/search-by-image", files={"image": ("q.png", _image_bytes(), "image/png")},
                data={"session_key": "test-session-1234"},
            )
            return busy, timed_out, good

    busy, timed_out, good = asyncio.run(scenario())
    assert busy.status_code == 503
    assert timed_out.status_code == 408
    assert good.status_code == 200
