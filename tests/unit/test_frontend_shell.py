"""The SPA shell must be revalidated after a deploy."""

import httpx

from app.config import get_settings
from app.main import create_app


async def test_the_frontend_shell_is_never_served_from_cache(tmp_path, monkeypatch):
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<!doctype html><div id='root'></div>")
    monkeypatch.setattr(get_settings(), "web_dist", dist)

    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/")

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-cache"
