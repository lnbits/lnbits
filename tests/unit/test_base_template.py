import json
import re

import pytest
from starlette.requests import Request

from lnbits.helpers import template_renderer


def test_extension_template_response_accepts_legacy_calls(tmp_path):
    name = "extension.vue"
    (tmp_path / name).write_text("{{ request.url.path }} {{ label }}")
    renderer = template_renderer([str(tmp_path)])
    request = Request({"type": "http", "path": "/ext", "headers": []})
    context = {"request": request, "label": "<label>"}
    headers = {"X-Extension": "demo"}

    responses = (
        renderer.TemplateResponse(name, context, 201, headers),
        renderer.TemplateResponse(
            name=name, context=context, status_code=201, headers=headers
        ),
        renderer.TemplateResponse(request, name, context, 201, headers),
    )
    for response in responses:
        assert response.body == b"/ext &lt;label&gt;"
        assert response.status_code == 201
        assert response.headers["X-Extension"] == "demo"


def test_extension_settings_follow_authenticated_request_only(tmp_path):
    name = "settings.vue"
    (tmp_path / name).write_text("{{ SETTINGS | tojson }}")
    renderer = template_renderer([str(tmp_path)])
    request = Request({"type": "http", "path": "/ext", "headers": []})
    context = {"request": request, "user": '{"admin": true}'}
    request.state.ui_role = "admin"
    admin = renderer.TemplateResponse(name, context)
    assert "extensions" in json.loads(bytes(admin.body))
    assert "no-store" in admin.headers["cache-control"]
    assert "SETTINGS" not in context

    public = renderer.TemplateResponse(request, name, {**context, "public": True})
    assert "version" not in json.loads(bytes(public.body))
    assert "no-store" in public.headers["cache-control"]
    request.state.ui_role = "user"
    user = renderer.TemplateResponse(name=name, context=context)
    assert "version" in json.loads(bytes(user.body))
    assert "extensions" not in json.loads(bytes(user.body))

    # A wallet-key request can have a user_id without authenticating an account.
    wallet = Request({"type": "http", "path": "/ext", "user_id": "wallet-owner"})
    unprivileged = renderer.TemplateResponse(wallet, name, {"user": context["user"]})
    assert unprivileged.body == public.body


@pytest.mark.parametrize("template", ["base.html", "print.html"])
@pytest.mark.parametrize(
    "path",
    [
        "/",
        "/wallet/example",
        "/extension/",
        "/wallet/quotes'\"\\&<>",
        "/wallet/</script><script>example</script>",
    ],
)
def test_base_template_preserves_rendered_route(path, template):
    request = Request(
        {
            "type": "http",
            "path": path,
            "headers": [],
            "scheme": "http",
            "server": ("testserver", 80),
            "query_string": b"",
        }
    )

    response = template_renderer().TemplateResponse(request, template, {"public": True})
    html = bytes(response.body).decode()
    route = re.search(r"const RENDERED_ROUTE = (.+)\n", html)

    assert route is not None
    assert json.loads(route[1]) == "/" + path.strip("/")
    assert "<" not in route[1]
    if template == "base.html":
        assert 'v-if="$route.path.startsWith(RENDERED_ROUTE)"' in html
