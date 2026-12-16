import pytest

from notifications_utils.flask import reject_dot_segments


@pytest.fixture
def example_app(app):
    app.before_request(reject_dot_segments)

    @app.route("/important")
    def important_page():
        return "An important page", 200

    @app.route("/files/<filename>")
    def files(filename):
        return f"File: {filename}", 200

    yield app


@pytest.mark.parametrize(
    "path",
    (
        "/boring/../important",
        "/../important",
        "/boring/./important",
        "/important/..",
        "/important/.",
        "/boring/../../etc/passwd",
    ),
)
def test_reject_dot_segments_rejection(caplog, example_app, path):
    response = example_app.test_client().get("/", environ_overrides={"PATH_INFO": path})
    assert response.status_code == 400
    assert "Rejecting request: original path_info included path traversal segment" in caplog.messages


@pytest.mark.parametrize(
    "path",
    (
        "/important",
        "/files/report..v2.pdf",
        "/files/.env.example",
        "/files/archive.tar.gz",
        "/files/%2e%2e",
    ),
)
def test_reject_dot_segments_acceptance(caplog, example_app, path):
    response = example_app.test_client().get("/", environ_overrides={"PATH_INFO": path})
    assert response.status_code == 200
    assert "Rejecting request: original path_info included path traversal segment" not in caplog.messages
