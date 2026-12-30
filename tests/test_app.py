from __future__ import annotations

import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.support import (
    ENCRYPTION_SECRET,
    SESSION_SECRET,
    make_symlink,
    valid_environment,
)


class WebConfigTests(unittest.TestCase):
    def test_config_rejects_missing_session_and_encryption_keys(self):
        from comic_sol_web.config import WebConfig

        for variable in (
            "COMIC_SOL_WEB_SESSION_SECRET",
            "COMIC_SOL_WEB_ENCRYPTION_SECRET",
        ):
            environment = valid_environment()
            environment.pop(variable)
            with self.subTest(variable=variable), self.assertRaises(ValueError) as caught:
                WebConfig.from_env(environment)
            self.assertIn(variable, str(caught.exception))

    def test_config_rejects_empty_and_control_character_secrets(self):
        from comic_sol_web.config import WebConfig

        for variable in (
            "COMIC_SOL_WEB_SESSION_SECRET",
            "COMIC_SOL_WEB_ENCRYPTION_SECRET",
        ):
            for value in ("", "secret\nvalue", "secret\x00value"):
                environment = valid_environment()
                environment[variable] = value
                with self.subTest(variable=variable, value=repr(value)):
                    with self.assertRaises(ValueError):
                        WebConfig.from_env(environment)

    def test_config_errors_never_include_secret_values(self):
        from comic_sol_web.config import WebConfig

        environment = valid_environment()
        environment["COMIC_SOL_WEB_SESSION_SECRET"] = "not-valid\n" + SESSION_SECRET
        with self.assertRaises(ValueError) as caught:
            WebConfig.from_env(environment)
        message = str(caught.exception)
        self.assertNotIn(SESSION_SECRET, message)
        self.assertNotIn(ENCRYPTION_SECRET, message)

    def test_config_accepts_whitespace_in_absolute_data_root(self):
        # A Windows profile / macOS home path legitimately contains spaces;
        # only secrets must reject whitespace and control characters.
        from comic_sol_web.config import WebConfig

        data_root_arg = Path("/tmp/Comic Sol projects")
        expected_root = data_root_arg.resolve()
        # Secrets reject whitespace and control characters even when the
        # data-root path legitimately contains spaces.
        for variable in (
            "COMIC_SOL_WEB_SESSION_SECRET",
            "COMIC_SOL_WEB_ENCRYPTION_SECRET",
        ):
            with self.subTest(variable=variable):
                environment = valid_environment(data_root_arg)
                environment[variable] = "has space-secret-value-000000000000000000000"
                with self.assertRaises(ValueError):
                    WebConfig.from_env(environment)
        config = WebConfig.from_env(valid_environment(data_root_arg))
        self.assertEqual(expected_root, config.data_root)

    def test_configuration_is_immutable_and_does_not_create_data_root(self):
        from comic_sol_web.config import WebConfig

        data_root = Path(tempfile.gettempdir()) / "comic-sol-web-config-test" / "not-created"
        environment = valid_environment(data_root)
        with patch("pathlib.Path.mkdir") as mkdir:
            config = WebConfig.from_env(environment)
        mkdir.assert_not_called()
        self.assertFalse(data_root.exists())
        with self.assertRaises((AttributeError, TypeError)):
            config.data_root = Path("/tmp/other")  # type: ignore[misc]
        self.assertNotIn(SESSION_SECRET, repr(config))
        self.assertNotIn(ENCRYPTION_SECRET, repr(config))

    def test_provider_model_defaults_and_are_bounded(self):
        from comic_sol_web.config import WebConfig

        defaults = WebConfig.from_env(valid_environment())
        self.assertEqual("gpt-image-2", defaults.openai_image_model)
        self.assertEqual("gpt-5.4-mini", defaults.openai_planning_model)
        self.assertEqual("claude-sonnet-4-6", defaults.anthropic_planning_model)
        environment = valid_environment()
        environment["COMIC_SOL_WEB_OPENAI_IMAGE_MODEL"] = "gpt-image-2-custom"
        self.assertEqual("gpt-image-2-custom", WebConfig.from_env(environment).openai_image_model)
        environment["COMIC_SOL_WEB_ANTHROPIC_PLANNING_MODEL"] = "invalid model"
        with self.assertRaises(ValueError) as caught:
            WebConfig.from_env(environment)
        self.assertNotIn("invalid model", str(caught.exception))


def registered_api_routes(app):
    """Flatten FastAPI's `app.routes`, which on FastAPI >= 0.121 wraps included
    routers in `_IncludedRouter` objects that have no `.path` of their own.

    Yield every concrete route's `(path, methods)` so route-registration
    contract tests remain behavior-focused rather than coupled to a specific
    internal route representation.
    """
    stack = list(app.routes)
    while stack:
        route = stack.pop()
        path = getattr(route, "path", None)
        router = getattr(route, "original_router", None)
        if path is not None and router is None:
            yield path, frozenset(getattr(route, "methods", None) or ())
        if router is not None and hasattr(router, "routes"):
            stack.extend(router.routes)


class WebApplicationTests(unittest.TestCase):
    def test_local_generation_exposes_openai_only_when_server_key_is_declared(self):
        from comic_sol_web.app import create_app
        from comic_sol_web.config import WebConfig
        from fastapi.testclient import TestClient

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "comic-sol-data"
            environment = {
                "COMIC_SOL_WEB_DATA_ROOT": str(root),
                "OPENAI_API_KEY": "test-openai-key",
            }
            environment["COMIC_SOL_WEB_OPENAI_IMAGE_MODEL"] = "gpt-image-2-custom"
            app = create_app(WebConfig.local_from_env(environment))
            with TestClient(app, client=("127.0.0.1", 50000)) as client:
                bootstrap = client.post("/api/auth/local-session")
                self.assertEqual(200, bootstrap.status_code)
                options = client.get("/api/generation/options")
            self.assertEqual(200, options.status_code)
            self.assertEqual(["openai"], [item["provider"] for item in options.json()["options"]])
            self.assertEqual("gpt-image-2-custom", options.json()["options"][0]["model"])
            self.assertEqual(["hosted"], options.json()["options"][0]["auth_modes"])
            self.assertNotIn("credential", options.text)
            self.assertNotIn("test-openai-key", options.text)

            no_key_config = WebConfig.local_from_env(
                {"COMIC_SOL_WEB_DATA_ROOT": str(root / "no-key")}
            )
            no_key_app = create_app(no_key_config)
            with TestClient(no_key_app, client=("127.0.0.1", 50001)) as client:
                self.assertEqual(200, client.post("/api/auth/local-session").status_code)
                no_key_options = client.get("/api/generation/options")
            self.assertEqual([], no_key_options.json()["options"])
            for built_app in (app, no_key_app):
                service = getattr(built_app.state, "projects", None)
                gateway = getattr(service, "gateway", None)
                if gateway is not None:
                    gateway.close()

    def test_health_does_not_import_provider_or_engine_network_code(self):
        from comic_sol_web.app import create_app
        from comic_sol_web.config import WebConfig

        before = set(sys.modules)
        config = WebConfig.from_env(valid_environment())
        app = create_app(config)
        forbidden = {
            name
            for name in set(sys.modules) - before
            if name.startswith(("scripts", "comic_sol_product", "PIL", "provider", "providers"))
        }
        self.assertEqual(set(), forbidden)

        # The /healthz handler must not resolve names. Patch getaddrinfo (DNS),
        # which is what any external connect would need, rather than
        # socket.socket.connect: on Windows ProactorEventLoop opens an internal
        # socketpair during TestClient setup, so a blanket connect mock would
        # assert even though the handler itself never connects.
        with patch("socket.getaddrinfo", side_effect=AssertionError("network access")):
            from fastapi.testclient import TestClient

            with TestClient(app) as client:
                response = client.get("/healthz")
        self.assertEqual(200, response.status_code)
        self.assertEqual({"status": "ok"}, response.json())

    def test_health_is_deterministic(self):
        from comic_sol_web.app import create_app
        from comic_sol_web.config import WebConfig
        from fastapi.testclient import TestClient

        with TestClient(create_app(WebConfig.from_env(valid_environment()))) as client:
            first = client.get("/healthz")
            second = client.get("/healthz")
        self.assertEqual(first.status_code, second.status_code)
        self.assertEqual(first.content, second.content)

    def test_static_mount_is_present(self):
        from comic_sol_web.app import create_app
        from comic_sol_web.config import WebConfig
        from fastapi.testclient import TestClient

        app = create_app(WebConfig.from_env(valid_environment()))
        static_routes = [route for route in app.routes if getattr(route, "path", "") == "/static"]
        self.assertEqual(1, len(static_routes))

        # The static surface must return a deterministic 404 for unknown
        # assets rather than surfacing Starlette's missing-directory error.
        with TestClient(app) as client:
            missing = client.get("/static/this-asset-does-not-exist")
        self.assertEqual(404, missing.status_code)

    def test_webmcp_asset_is_source_packaged_and_http_served(self):
        from comic_sol_web.app import create_app
        from comic_sol_web.config import WebConfig
        from fastapi.testclient import TestClient

        static_root = Path(__file__).resolve().parents[1] / "comic_sol_web" / "static"
        self.assertTrue((static_root / "webmcp.js").is_file())
        project = tomllib.loads(
            (Path(__file__).resolve().parents[1] / "pyproject.toml").read_text(encoding="utf-8")
        )
        package_data = project["tool"]["setuptools"]["package-data"]["comic_sol_web"]
        self.assertIn("static/webmcp.js", package_data)

        with TestClient(create_app(WebConfig.from_env(valid_environment()))) as client:
            served = client.get("/static/webmcp.js")
        self.assertEqual(200, served.status_code)
        self.assertIn("registerWebMcp", served.text)

    def test_create_app_has_no_startup_background_or_network_work(self):
        from comic_sol_web.app import create_app
        from comic_sol_web.config import WebConfig

        with (
            patch("socket.socket.connect", side_effect=AssertionError("network access")),
            patch("asyncio.create_task", side_effect=AssertionError("background task")),
        ):
            app = create_app(WebConfig.from_env(valid_environment()))
        self.assertIsNotNone(app)

    def test_project_routes_are_registered_without_creating_application_state(self):
        from comic_sol_web.app import create_app
        from comic_sol_web.config import WebConfig

        with tempfile.TemporaryDirectory() as temporary:
            data_root = Path(temporary) / "not-created"
            app = create_app(WebConfig.from_env(valid_environment(data_root)))
            routes = {
                (route_path, methods)
                for route_path, methods in registered_api_routes(app)
                if route_path.startswith("/api/projects")
            }
        self.assertEqual(
            {
                ("/api/projects", frozenset({"POST"})),
                ("/api/projects/import", frozenset({"POST"})),
                ("/api/projects/current", frozenset({"GET"})),
                (
                    "/api/projects/{project_id}/accepted-raster/{job_id}",
                    frozenset({"GET"}),
                ),
                ("/api/projects/{project_id}/qa", frozenset({"POST"})),
                ("/api/projects/{project_id}/export", frozenset({"POST"})),
                ("/api/projects/{project_id}", frozenset({"GET"})),
            },
            routes,
        )
        self.assertFalse(data_root.exists())
        self.assertFalse(hasattr(app.state, "projects"))

    def test_generation_routes_are_registered_without_constructing_queue_state(self):
        from comic_sol_web.app import create_app
        from comic_sol_web.config import WebConfig

        with tempfile.TemporaryDirectory() as temporary:
            data_root = Path(temporary) / "not-created"
            app = create_app(WebConfig.from_env(valid_environment(data_root)))
            routes = {
                (route_path, methods)
                for route_path, methods in registered_api_routes(app)
                if route_path.startswith("/api/generation")
            }
            self.assertEqual(
                {
                    ("/api/generation/options", frozenset({"GET"})),
                    ("/api/generation/recommendations", frozenset({"GET"})),
                    ("/api/generation/jobs", frozenset({"GET"})),
                    ("/api/generation/queue", frozenset({"POST"})),
                    ("/api/generation/{job_id}", frozenset({"GET"})),
                    ("/api/generation/{job_id}/retry", frozenset({"POST"})),
                    ("/api/generation/{job_id}/cancel", frozenset({"POST"})),
                    (
                        "/api/generation/{job_id}/pause-for-switch",
                        frozenset({"POST"}),
                    ),
                    (
                        "/api/generation/{job_id}/submit-staged",
                        frozenset({"POST"}),
                    ),
                },
                routes,
            )
            self.assertFalse(data_root.exists())
            self.assertFalse(hasattr(app.state, "generation"))
            self.assertFalse(hasattr(app.state, "assets"))

            from fastapi.testclient import TestClient

            with TestClient(app) as client:
                response = client.get(f"/api/generation/{'a' * 64}")
            self.assertEqual(401, response.status_code)
            self.assertFalse(data_root.exists())
            self.assertFalse(hasattr(app.state, "generation"))
            self.assertFalse(hasattr(app.state, "assets"))

    def test_asset_and_agent_routes_are_registered_without_constructing_state(self):
        from comic_sol_web.app import create_app
        from comic_sol_web.config import WebConfig

        with tempfile.TemporaryDirectory() as temporary:
            data_root = Path(temporary) / "not-created"
            app = create_app(WebConfig.from_env(valid_environment(data_root)))
            routes = {
                (route_path, methods)
                for route_path, methods in registered_api_routes(app)
                if route_path.startswith("/api/assets")
            }
            self.assertEqual(
                {
                    ("/api/assets", frozenset({"POST"})),
                    ("/api/assets/{asset_id}", frozenset({"GET"})),
                    (
                        "/api/assets/agent-handoff/{job_id}",
                        frozenset({"GET"}),
                    ),
                    (
                        "/api/assets/{asset_id}/submit-agent",
                        frozenset({"POST"}),
                    ),
                },
                routes,
            )
            self.assertFalse(data_root.exists())
            self.assertFalse(hasattr(app.state, "assets"))
            self.assertFalse(hasattr(app.state, "generation"))

            from fastapi.testclient import TestClient

            with TestClient(app) as client:
                response = client.get(f"/api/assets/{'A' * 32}")
            self.assertEqual(401, response.status_code)
            self.assertFalse(data_root.exists())
            self.assertFalse(hasattr(app.state, "assets"))
            self.assertFalse(hasattr(app.state, "generation"))

    def test_trusted_agent_capabilities_are_explicit_disabled_and_validated(self):
        from types import SimpleNamespace

        from comic_sol_web.app import _generation_service, create_app
        from comic_sol_web.config import WebConfig
        from comic_sol_web.database import Database

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config = WebConfig.from_env(valid_environment(root / "data"))
            disabled = create_app(config)
            self.assertEqual(frozenset(), disabled.state.agent_image_capabilities)

            with self.assertRaises(ValueError):
                create_app(
                    config,
                    active_agent_image_capabilities=frozenset({"not-an-image-capability"}),
                )
            with self.assertRaises(ValueError):
                create_app(
                    config,
                    active_agent_image_capabilities=frozenset({"reference_images"}),
                )

            enabled = create_app(
                config,
                active_agent_image_capabilities=frozenset({"text_to_image", "custom_dimensions"}),
            )
            self.assertEqual(
                frozenset({"text_to_image", "custom_dimensions"}),
                enabled.state.agent_image_capabilities,
            )
            staging_root = root / "staging"
            staging_root.mkdir()
            projects = SimpleNamespace(
                gateway=SimpleNamespace(
                    database=Database(root / "application.sqlite3"),
                    staging_root=staging_root,
                ),
                engine_limits=lambda: {
                    "max_encoded_raster_bytes": 128 * 1024 * 1024,
                    "max_decoded_pixels": 1600 * 2400 * 16,
                    "max_json_bytes": 2 * 1024 * 1024,
                    "max_source_bytes": 200 * 1024,
                    "max_total_compressed_bytes": 512 * 1024 * 1024,
                },
            )
            request = SimpleNamespace(app=enabled)
            with patch("comic_sol_web.app._project_service", return_value=projects):
                service = _generation_service(request)
            provider = service._providers.get("agent")
            self.assertEqual(
                frozenset({"text_to_image", "custom_dimensions"}),
                provider.active_capabilities,
            )

    def test_approval_routes_are_registered_without_constructing_proposal_state(self):
        from comic_sol_web.app import create_app
        from comic_sol_web.config import WebConfig

        with tempfile.TemporaryDirectory() as temporary:
            data_root = Path(temporary) / "not-created"
            app = create_app(WebConfig.from_env(valid_environment(data_root)))
            routes = {
                (route_path, methods)
                for route_path, methods in registered_api_routes(app)
                if route_path.startswith("/api/approvals")
            }
            self.assertEqual(
                {
                    (
                        "/api/approvals/{proposal_id}/approve",
                        frozenset({"POST"}),
                    ),
                    (
                        "/api/approvals/{proposal_id}/reject",
                        frozenset({"POST"}),
                    ),
                },
                routes,
            )
            self.assertFalse(data_root.exists())
            self.assertFalse(hasattr(app.state, "approvals"))

            from fastapi.testclient import TestClient

            with TestClient(app) as client:
                response = client.post(
                    "/api/approvals/not-a-proposal/approve",
                    json={},
                )
            self.assertEqual(401, response.status_code)
            self.assertFalse(data_root.exists())
            self.assertFalse(hasattr(app.state, "approvals"))

    def test_health_remains_isolated_after_approval_route_registration(self):
        from comic_sol_web.app import create_app
        from comic_sol_web.config import WebConfig
        from fastapi.testclient import TestClient

        with tempfile.TemporaryDirectory() as temporary:
            data_root = Path(temporary) / "approval-health-must-not-create"
            app = create_app(WebConfig.from_env(valid_environment(data_root)))
            with (
                patch(
                    "comic_sol_web.database.Database._connect",
                    side_effect=AssertionError("database access"),
                ),
                patch("pathlib.Path.mkdir", side_effect=AssertionError("filesystem write")),
                patch("socket.getaddrinfo", side_effect=AssertionError("network access")),
                patch("asyncio.create_task", side_effect=AssertionError("background task")),
            ):
                with TestClient(app) as client:
                    response = client.get("/healthz")
            self.assertEqual(200, response.status_code)
            self.assertEqual({"status": "ok"}, response.json())
            self.assertFalse(data_root.exists())
            self.assertFalse(hasattr(app.state, "approvals"))

    def test_application_does_not_enable_the_test_fake_provider(self):
        from types import SimpleNamespace

        from comic_sol_web.app import _generation_service
        from comic_sol_web.auth import SessionPrincipal
        from comic_sol_web.config import WebConfig
        from comic_sol_web.database import Database
        from comic_sol_web.generation.types import AuthMode

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            staging_root = root / "staging"
            staging_root.mkdir()
            config = WebConfig.from_env(valid_environment(root / "data"))
            projects = SimpleNamespace(
                gateway=SimpleNamespace(
                    database=Database(root / "application.sqlite3"),
                    staging_root=staging_root,
                ),
                engine_limits=lambda: {
                    "max_encoded_raster_bytes": 128 * 1024 * 1024,
                    "max_decoded_pixels": 1600 * 2400 * 16,
                    "max_json_bytes": 2 * 1024 * 1024,
                    "max_source_bytes": 200 * 1024,
                    "max_total_compressed_bytes": 512 * 1024 * 1024,
                },
            )
            state = SimpleNamespace(
                web_config=config,
                agent_image_capabilities=frozenset(),
            )
            request = SimpleNamespace(app=SimpleNamespace(state=state))
            with patch("comic_sol_web.app._project_service", return_value=projects):
                service = _generation_service(request)

            self.assertEqual("agent", service._providers.get("agent").provider_id)
            with self.assertRaisesRegex(ValueError, "not currently executable"):
                service.queue(
                    SessionPrincipal("owner-id", "owner"),
                    "project-id",
                    1,
                    provider="fake",
                    model="fake-raster-v1",
                    auth_mode=AuthMode.AGENT,
                )

    def test_health_remains_database_filesystem_and_background_free_with_generation_routes(self):
        from comic_sol_web.app import create_app
        from comic_sol_web.config import WebConfig
        from fastapi.testclient import TestClient

        with tempfile.TemporaryDirectory() as temporary:
            data_root = Path(temporary) / "health-must-not-create"
            app = create_app(WebConfig.from_env(valid_environment(data_root)))
            with (
                patch(
                    "comic_sol_web.database.Database._connect",
                    side_effect=AssertionError("database access"),
                ),
                patch("pathlib.Path.mkdir", side_effect=AssertionError("filesystem write")),
                patch("socket.getaddrinfo", side_effect=AssertionError("network access")),
            ):
                with TestClient(app) as client:
                    response = client.get("/healthz")
            self.assertEqual(200, response.status_code)
            self.assertEqual({"status": "ok"}, response.json())
            self.assertFalse(data_root.exists())
            self.assertFalse(hasattr(app.state, "generation"))
            self.assertFalse(hasattr(app.state, "assets"))

    def test_anonymous_project_request_fails_before_lazy_storage_initialization(self):
        from comic_sol_web.app import create_app
        from comic_sol_web.config import WebConfig
        from fastapi.testclient import TestClient

        with tempfile.TemporaryDirectory() as temporary:
            data_root = Path(temporary) / "anonymous-data"
            app = create_app(WebConfig.from_env(valid_environment(data_root)))
            with TestClient(app) as client:
                response = client.get(f"/api/projects/{'A' * 32}")
            self.assertEqual(401, response.status_code)
            self.assertEqual({"detail": "authentication required"}, response.json())
            self.assertFalse(data_root.exists())
            self.assertFalse(hasattr(app.state, "projects"))

    def test_project_endpoint_rejects_a_symlinked_data_root_parent(self):
        from comic_sol_web.app import create_app
        from comic_sol_web.auth import SessionPrincipal, require_principal
        from comic_sol_web.config import WebConfig
        from fastapi.testclient import TestClient

        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            external = base / "external"
            external.mkdir()
            alias = base / "alias"
            make_symlink(self, alias, external, directory=True)
            data_root = alias / "web-data"
            environment = valid_environment(base / "ordinary-data")
            environment["COMIC_SOL_WEB_DATA_ROOT"] = str(data_root)
            app = create_app(WebConfig.from_env(environment))
            app.dependency_overrides[require_principal] = lambda: SessionPrincipal(
                "linked-user", "linked"
            )
            with TestClient(app, raise_server_exceptions=False) as client:
                response = client.get(f"/api/projects/{'A' * 32}")
            self.assertEqual(400, response.status_code)
            self.assertEqual({"detail": "project request rejected"}, response.json())
            self.assertFalse((external / "web-data").exists())
            self.assertFalse(hasattr(app.state, "projects"))

    def test_project_endpoint_constructs_the_real_gateway_lazily(self):
        from fastapi.testclient import TestClient

        from comic_sol_web.app import create_app
        from comic_sol_web.auth import SessionPrincipal, require_principal
        from comic_sol_web.config import WebConfig

        with tempfile.TemporaryDirectory() as temporary:
            data_root = Path(temporary) / "lazy-data"
            app = create_app(WebConfig.from_env(valid_environment(data_root)))
            app.dependency_overrides[require_principal] = lambda: SessionPrincipal(
                "lazy-user", "lazy"
            )
            self.assertFalse(data_root.exists())
            self.assertFalse(hasattr(app.state, "projects"))
            with TestClient(app) as client:
                response = client.get("/api/projects/not-an-opaque-project-id")
            self.assertEqual(404, response.status_code)
            self.assertEqual({"detail": "project unavailable"}, response.json())
            self.assertTrue(data_root.is_dir())
            self.assertEqual(
                "ProjectService",
                app.state.projects.__class__.__name__,
            )
            from comic_sol_web import engine_gateway

            self.assertIs(
                engine_gateway.EngineGateway,
                app.state.projects.gateway.__class__,
            )
            self.assertIs(
                engine_gateway.NativeClient,
                app.state.projects.gateway.client.__class__,
            )
            app.state.projects.gateway.close()

    def test_web_pins_the_native_engine_commit_without_a_wheel_dependency(self):
        web_project = Path(__file__).resolve().parents[1]
        pinned = (web_project / "ENGINE_COMMIT").read_text(encoding="utf-8").strip()
        self.assertRegex(pinned, r"^[0-9a-f]{40}$")
        metadata = tomllib.loads((web_project / "pyproject.toml").read_text(encoding="utf-8"))[
            "project"
        ]
        self.assertFalse(
            any(dependency.startswith("comic-sol==") for dependency in metadata["dependencies"])
        )

    def test_clean_installed_wheels_resolve_the_bundled_engine_outside_checkout(self):
        code = """
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory
import sys
from fastapi.testclient import TestClient
from comic_sol_web.app import create_app
from comic_sol_web.config import WebConfig
from importlib.resources import files
assert files("comic_sol_web").joinpath("static", "webmcp.js").is_file()
with TemporaryDirectory() as temporary:
    root = Path(temporary) / "data"
    config = WebConfig(
        session_secret="s" * 32,
        encryption_secret="e" * 32,
        data_root=root,
        hosted_secret_references={},
        master_key_references={},
        active_credential_key_id=None,
    )
    before = set(sys.modules)
    app = create_app(config)
    with TestClient(app) as client:
        response = client.get("/healthz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    assert not root.exists()
    forbidden = {
        name for name in set(sys.modules) - before
        if name.startswith(("scripts", "comic_sol_product", "PIL", "provider", "providers"))
    }
    assert forbidden == set(), forbidden
import comic_sol_web.engine_gateway as gateway
assert gateway.NativeClient is not None
assert version("comic-sol-web") == "0.1.0"
print(gateway.NativeClient.__name__)
"""
        with tempfile.TemporaryDirectory() as temporary:
            completed = subprocess.run(
                [sys.executable, "-I", "-c", code],
                cwd=temporary,
                capture_output=True,
                text=True,
                check=False,
            )
        self.assertEqual(
            0,
            completed.returncode,
            f"stdout={completed.stdout!r}\nstderr={completed.stderr!r}",
        )
        self.assertEqual(
            "NativeClient",
            completed.stdout.strip(),
        )

    def test_web_ci_builds_and_installs_pinned_engine_before_the_web_wheel(self):
        repository = Path(__file__).resolve().parents[1]
        workflow = (repository / ".github/workflows/tests.yml").read_text(encoding="utf-8")
        pinned = (repository / "ENGINE_COMMIT").read_text(encoding="utf-8").strip()
        self.assertRegex(pinned, r"^[0-9a-f]{40}$")
        required = (
            "ENGINE_COMMIT",
            "repository: wenn-id/comicsol",
            "ref: ${{ steps.engine.outputs.sha }}",
            "rustup toolchain install 1.101.0",
            "cargo build --locked --bin comic-sol",
            "COMIC_SOL_BIN=",
            "requirements/locks/web-${{ matrix.lock }}-x86_64.txt",
            "python -m build --no-isolation --wheel -o dist",
            "python -m pip install --no-deps --force-reinstall dist/comic_sol_web-*.whl",
            "rm -rf .engine",
            'python -m unittest discover -s tests -p "test_*.py" -v',
            "python -m unittest tests.test_projects -v",
        )
        cursor = 0
        for expected in required:
            with self.subTest(expected=expected):
                cursor = workflow.index(expected, cursor) + len(expected)

    def test_web_distribution_depends_on_the_engine_only_as_a_wheel(self):
        web = Path(__file__).resolve().parents[1]
        web_project = tomllib.loads((web / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertEqual("comic-sol-web", web_project["project"]["name"])
        self.assertEqual(
            ["comic_sol_web*"], web_project["tool"]["setuptools"]["packages"]["find"]["include"]
        )
        self.assertFalse((web / "comic_sol_product").exists())
        self.assertFalse((web / "scripts").exists())


if __name__ == "__main__":
    unittest.main()
