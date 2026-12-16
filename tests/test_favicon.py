from __future__ import annotations

import io
import re
from pathlib import Path

from fastapi.testclient import TestClient
from PIL import Image

from tests.test_routes_files import setup_file_project


def test_favicon_and_icon_links(tmp_path: Path) -> None:
    app, _project, _path = setup_file_project(tmp_path)
    with TestClient(app, base_url="http://localhost") as client:
        icon = client.get("/favicon.ico")
        assert icon.status_code == 200 and icon.headers["content-type"] == "image/x-icon"
        assert set(Image.open(io.BytesIO(icon.content)).info["sizes"]) == {(16, 16), (32, 32), (48, 48)}
        page = client.get("/")
        links = dict(re.findall(r'<link rel="(icon|apple-touch-icon)" href="([^"]+)"', page.text))
        assert set(links) == {"icon", "apple-touch-icon"}
        assert client.get(links["icon"]).status_code == 200
        touch = client.get(links["apple-touch-icon"])
        assert touch.headers["content-type"] == "image/png"
        assert Image.open(io.BytesIO(touch.content)).size == (180, 180)
