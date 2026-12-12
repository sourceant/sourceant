import pytest

from src.tests.base_test import BaseTestCase


class TestLocalSettings(BaseTestCase):
    """Nobody signs in to their own machine, so these answer without a token."""

    @pytest.fixture(autouse=True)
    def machine(self, monkeypatch):
        monkeypatch.setattr("src.api.routes.code.LOCAL_MODE", True)
        yield
        self.client.delete("/api/local/settings/model.api_key")
        self.client.delete("/api/local/settings/model.name")

    def of(self, body, key):
        return next(item for item in body["data"] if item["key"] == key)

    def test_everything_configurable_here_is_offered(self):
        response = self.client.get("/api/local/settings")

        assert response.status_code == 200
        keys = {item["key"] for item in response.json()["data"]}
        assert {"model.name", "model.api_key", "model.base_url"} <= keys

    def test_model_budgets_are_configured_through_the_local_api(self):
        for key, value in [
            ("model.max_output_tokens", 16384),
            ("model.reasoning_effort", "low"),
        ]:
            written = self.client.put(
                "/api/local/settings/" + key, json={"value": value}
            )
            try:
                assert written.status_code == 200
                body = self.client.get("/api/local/settings").json()
                assert self.of(body, key)["value"] == value
                assert self.of(body, key)["advanced"] is True
            finally:
                self.client.delete("/api/local/settings/" + key)
        for key, value in [
            ("model.max_output_tokens", -1),
            ("model.reasoning_effort", "invalid"),
        ]:
            assert (
                self.client.put(
                    "/api/local/settings/" + key, json={"value": value}
                ).status_code
                == 400
            )

    def test_tuning_is_marked_apart_from_what_a_person_chooses(self):
        body = self.client.get("/api/local/settings").json()

        assert self.of(body, "model.name")["advanced"] is False
        assert self.of(body, "model.api_key")["advanced"] is False
        assert self.of(body, "model.token_limit")["advanced"] is True
        assert self.of(body, "review.reading_budget")["advanced"] is True

    def test_no_two_settings_are_called_the_same_thing(self):
        body = self.client.get("/api/local/settings").json()

        labels = [item["label"] for item in body["data"]]
        assert len(labels) == len(set(labels))

    def test_everything_a_local_review_or_index_reads_can_be_set_here(self):
        body = self.client.get("/api/local/settings").json()

        keys = {item["key"] for item in body["data"]}
        # Read on every local index run, and on every local review.
        assert "initialization.excluded_paths" in keys
        assert "review.structural_context_file_limit" in keys
        assert "review.reuse_responses_days" in keys
        # Pull requests and the job queue are not things a machine has.
        assert (
            not {
                "review.enabled",
                "review.draft_pull_requests",
                "jobs.per_workspace",
            }
            & keys
        )

    def test_only_what_a_machine_does_not_have_is_left_out(self):
        body = self.client.get("/api/local/settings").json()

        keys = {item["key"] for item in body["data"]}
        # Read when this machine finds knowledge, so settable on it.
        assert "initialization.candidate_limit" in keys
        assert "initialization.evidence_character_limit" in keys
        # A pull request, a review cache keyed by one, and a job queue.
        assert (
            not {
                "review.enabled",
                "review.stop_when_closed",
                "review.stop_on_new_push",
                "review.draft_pull_requests",
                "review.reuse_days",
                "jobs.per_workspace",
                "jobs.keep_finished_for",
            }
            & keys
        )

    def test_what_the_index_leaves_out_is_a_list(self):
        written = self.client.put(
            "/api/local/settings/initialization.excluded_paths",
            json={"value": ["node_modules", ".venv"]},
        )
        try:
            read = self.client.get("/api/local/settings").json()
            assert written.status_code == 200
            assert self.of(read, "initialization.excluded_paths")["value"] == [
                "node_modules",
                ".venv",
            ]
        finally:
            self.client.delete("/api/local/settings/initialization.excluded_paths")

    def test_a_model_can_be_chosen_and_read_back(self):
        written = self.client.put(
            "/api/local/settings/model.name",
            json={"value": "anthropic/claude-sonnet-4-5"},
        )
        read = self.client.get("/api/local/settings")

        assert written.status_code == 200
        assert self.of(read.json(), "model.name")["value"] == (
            "anthropic/claude-sonnet-4-5"
        )

    def test_a_key_is_written_and_never_read_back(self):
        self.client.put(
            "/api/local/settings/model.api_key", json={"value": "sk-a-real-looking-key"}
        )

        response = self.client.get("/api/local/settings")

        assert "sk-a-real-looking-key" not in response.text
        shown = self.of(response.json(), "model.api_key")
        assert shown["value"] is None
        assert shown["is_set"] is True

    def test_a_screen_can_tell_a_key_has_never_been_set(self):
        response = self.client.get("/api/local/settings")

        assert self.of(response.json(), "model.api_key")["is_set"] is False

    def test_a_setting_can_be_put_back_to_what_it_was(self):
        self.client.put(
            "/api/local/settings/model.name", json={"value": "openai/gpt-4o"}
        )

        self.client.delete("/api/local/settings/model.name")
        read = self.client.get("/api/local/settings")

        assert self.of(read.json(), "model.name")["value"] == ""

    def test_the_models_that_can_be_named_here_are_offered(self):
        response = self.client.get("/api/local/settings/models")

        assert response.status_code == 200
        catalogue = response.json()["data"]
        assert catalogue, "nothing was offered, so a screen has nothing to show"
        assert {"provider", "models"} <= set(catalogue[0])

    def test_a_check_with_nothing_named_says_so_rather_than_asking(self):
        response = self.client.post("/api/local/settings/models/check", json={})

        assert response.status_code == 400

    def test_a_key_already_saved_is_the_one_checked(self, monkeypatch):
        asked = {}

        def _refused(model, api_key, base_url="", **_):
            asked.update(model=model, api_key=api_key)
            return None

        monkeypatch.setattr("src.core.model.catalogue.refused", _refused)
        self.client.put(
            "/api/local/settings/model.name", json={"value": "anthropic/one"}
        )
        self.client.put("/api/local/settings/model.api_key", json={"value": "sk-here"})

        response = self.client.post("/api/local/settings/models/check", json={})

        assert response.json()["data"] == {"usable": True, "reason": None}
        assert asked == {"model": "anthropic/one", "api_key": "sk-here"}

    def test_a_key_that_cannot_use_the_model_says_why(self, monkeypatch):
        monkeypatch.setattr(
            "src.core.model.catalogue.refused",
            lambda *args, **kwargs: "That key cannot use that model.",
        )

        response = self.client.post(
            "/api/local/settings/models/check",
            json={"model": "anthropic/one", "api_key": "sk-wrong"},
        )

        assert response.json()["data"] == {
            "usable": False,
            "reason": "That key cannot use that model.",
        }

    def test_a_setting_nobody_declared_is_refused(self):
        response = self.client.put(
            "/api/local/settings/model.favourite_colour", json={"value": "blue"}
        )

        assert response.status_code == 404


class TestAwayFromTheLocalServer(BaseTestCase):
    """A deployment has signed-in users, and answers about them, not about it."""

    @pytest.fixture(autouse=True)
    def hosted(self, monkeypatch):
        monkeypatch.setattr("src.api.routes.code.LOCAL_MODE", False)

    def test_nothing_here_answers(self):
        assert self.client.get("/api/local/settings").status_code == 403

    def test_and_nothing_here_can_be_set(self):
        response = self.client.put(
            "/api/local/settings/model.api_key", json={"value": "sk-no"}
        )

        assert response.status_code == 403


class TestASubscriptionProxyAsTheModel(BaseTestCase):
    """A coding agent points SourceAnt at a CLI to API proxy over MCP, and the
    person sees the result in their settings."""

    @pytest.fixture(autouse=True)
    def machine(self, monkeypatch):
        monkeypatch.setattr("src.api.routes.code.LOCAL_MODE", True)
        monkeypatch.setenv("SOURCEANT_AGENT_URL", "http://host.docker.internal:8930")
        yield
        for key in ("model.base_url", "model.api_key", "model.name"):
            self.client.delete("/api/local/settings/" + key)

    def call(self, monkeypatch, answer, arguments):
        import asyncio

        from mcp.server.fastmcp import FastMCP
        from mcp.shared.memory import create_connected_server_and_client_session

        from src.core.model import catalogue
        from src.mcp_server.indexing import add_model_endpoint_tool

        asked = []

        def refused(model, key, base, **_):
            asked.append((model, key, base))
            return answer

        monkeypatch.setattr(catalogue, "refused", refused)
        server = FastMCP("test")
        add_model_endpoint_tool(server)

        async def run():
            async with create_connected_server_and_client_session(
                server._mcp_server
            ) as session:
                result = await session.call_tool("use_model_endpoint", arguments)
                assert not result.isError, result
                return result.structuredContent

        return asyncio.run(run()), asked

    def setting(self, key):
        body = self.client.get("/api/local/settings").json()["data"]
        return next(item for item in body if item["key"] == key)

    def test_a_proxy_that_answers_becomes_the_model(self, monkeypatch):
        said, asked = self.call(
            monkeypatch,
            None,
            {
                "model": "openai/claude-sonnet-4",
                "base_url": "http://127.0.0.1:8317/v1/",
            },
        )

        assert asked == [
            ("openai/claude-sonnet-4", "local", "http://host.docker.internal:8317/v1")
        ]
        assert said["saved"] is True
        assert self.setting("model.name")["value"] == "openai/claude-sonnet-4"
        assert (
            self.setting("model.base_url")["value"]
            == "http://host.docker.internal:8317/v1"
        )

    def test_a_proxy_that_refuses_changes_nothing(self, monkeypatch):
        said, _ = self.call(
            monkeypatch,
            "Connection refused",
            {"model": "openai/gpt-5", "base_url": "http://127.0.0.1:8317/v1"},
        )

        assert said == {
            "saved": False,
            "reason": "Connection refused",
            "base_url": "http://host.docker.internal:8317/v1",
        }
        assert not self.setting("model.name")["value"]

    def test_the_proxy_is_asked_with_the_key_the_person_saved(self, monkeypatch):
        saved = self.client.put(
            "/api/local/settings/model.api_key", json={"value": "your-proxy-key-here"}
        )
        assert saved.status_code == 200

        said, asked = self.call(
            monkeypatch,
            None,
            {"model": "openai/claude-opus-5-5", "base_url": "http://127.0.0.1:8317/v1"},
        )

        assert said["saved"] is True
        assert asked[0][1] == "your-proxy-key-here"
        assert self.setting("model.api_key")["is_set"] is True
