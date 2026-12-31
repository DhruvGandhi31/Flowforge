"""HTTP contract of the control API: endpoints, status codes, body shapes, error shapes."""

import pytest
from fastapi.testclient import TestClient

from jobpermit_api.app import create_app
from jobpermit_api.executor import LocalExecutor
from jobpermit_api.store import InMemoryStore
from jobpermit_schema import TERMINAL_RUN_STATUSES, RunRecord
from jobpermit_worker.tasks import BUILTIN_TASKS

EXPECTED_ROUTES = {
    ("POST", "/workflows"),
    ("GET", "/workflows"),
    ("GET", "/workflows/{name}/versions/{version}"),
    ("POST", "/runs"),
    ("GET", "/runs"),
    ("GET", "/runs/{run_id}"),
    ("POST", "/runs/{run_id}/steps/{step_id}/approval"),
}
WORKFLOW_KEYS = {"name", "version", "digest", "trigger_type", "registered_at", "spec", "spec_yaml"}


@pytest.fixture
def client() -> TestClient:
    return TestClient(create_app())


@pytest.fixture
def registered(client, example_yaml) -> dict:
    response = client.post("/workflows", json={"spec_yaml": example_yaml})
    assert response.status_code == 201
    return response.json()


def _submit(client, workflow="security-event-summary", version=1):
    return client.post("/runs", json={"workflow": workflow, "version": version})


# --- surface ------------------------------------------------------------------------------------


def test_openapi_exposes_exactly_the_contracted_routes(client):
    paths = client.get("/openapi.json").json()["paths"]
    routes = {(method.upper(), path) for path, ops in paths.items() for method in ops}
    assert routes == EXPECTED_ROUTES
    assert "202" in paths["/runs"]["post"]["responses"]
    assert {"200", "201", "409", "422"} <= set(paths["/workflows"]["post"]["responses"])


# --- workflow registration ----------------------------------------------------------------------


def test_register_returns_201_with_pinned_digest(registered, example_yaml):
    assert set(registered) == WORKFLOW_KEYS
    assert registered["name"] == "security-event-summary"
    assert registered["version"] == 1
    assert registered["digest"].startswith("sha256:")
    assert registered["trigger_type"] == "manual"
    assert registered["spec_yaml"] == example_yaml
    assert registered["spec"]["policy"]["allowed_tasks"] == ["read_fixture", "summarise_events"]


def test_reregistering_identical_content_is_a_200_noop(client, registered, example_yaml):
    response = client.post("/workflows", json={"spec_yaml": "# same, reformatted\n" + example_yaml})
    assert response.status_code == 200
    body = response.json()
    assert body["digest"] == registered["digest"]
    assert body["registered_at"] == registered["registered_at"]
    assert body["spec_yaml"] == example_yaml  # the stored original is kept


def test_registered_version_is_immutable(client, registered, example_yaml):
    changed = example_yaml.replace("max_model_calls: 3", "max_model_calls: 5")
    response = client.post("/workflows", json={"spec_yaml": changed})
    assert response.status_code == 409
    assert "already registered with different content" in response.json()["detail"]
    stored = client.get("/workflows/security-event-summary/versions/1").json()
    assert stored["digest"] == registered["digest"]


def test_new_version_registers_alongside_old(client, registered, example_yaml):
    v2 = example_yaml.replace("version: 1", "version: 2").replace(
        "max_model_calls: 3", "max_model_calls: 5"
    )
    assert client.post("/workflows", json={"spec_yaml": v2}).status_code == 201
    listed = client.get("/workflows").json()
    assert [(w["name"], w["version"]) for w in listed] == [
        ("security-event-summary", 1),
        ("security-event-summary", 2),
    ]
    assert set(listed[0]) == {"name", "version", "digest", "trigger_type", "registered_at"}


def test_invalid_spec_returns_422_with_every_issue(client, example_yaml):
    bad = example_yaml.replace("max_model_calls: 3", "max_model_calls: 0").replace(
        "depends_on: [collect]", "depends_on: [nowhere]"
    )
    response = client.post("/workflows", json={"spec_yaml": bad})
    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail["message"] == "invalid workflow spec"
    assert {"policy.max_model_calls", "steps.1.depends_on"} <= {i["loc"] for i in detail["issues"]}
    assert all(set(i) == {"loc", "msg"} for i in detail["issues"])


def test_unparseable_yaml_returns_422_root_issue(client):
    response = client.post("/workflows", json={"spec_yaml": "name: [unclosed\n"})
    assert response.status_code == 422
    assert response.json()["detail"]["issues"][0]["loc"] == ""


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"spec_yaml": ""},
        {"spec_yaml": "x" * (64 * 1024 + 1)},
        {"spec_yaml": "name: x", "approve": True},
    ],
)
def test_malformed_register_request_returns_422(client, body):
    assert client.post("/workflows", json=body).status_code == 422


def test_get_workflow_version(client, registered):
    response = client.get("/workflows/security-event-summary/versions/1")
    assert response.status_code == 200
    assert response.json() == registered


@pytest.mark.parametrize(
    ("path", "status"),
    [
        ("/workflows/security-event-summary/versions/9", 404),
        ("/workflows/unknown-flow/versions/1", 404),
        ("/workflows/Bad_Name/versions/1", 422),
        ("/workflows/security-event-summary/versions/0", 422),
    ],
)
def test_get_workflow_errors(client, registered, path, status):
    response = client.get(path)
    assert response.status_code == status
    if status == 404:
        assert response.json() == {"detail": "workflow version not found"}


# --- runs ---------------------------------------------------------------------------------------


def test_submit_run_returns_202_and_a_run_record(client, registered):
    response = _submit(client)
    assert response.status_code == 202
    run = RunRecord.model_validate(response.json())
    assert run.status in TERMINAL_RUN_STATUSES
    assert run.status == "succeeded"
    assert run.spec_digest == registered["digest"]
    assert (run.workflow_name, run.workflow_version) == ("security-event-summary", 1)
    assert client.get(f"/runs/{run.run_id}").json() == response.json()


@pytest.mark.parametrize(
    ("body", "status"),
    [
        ({"workflow": "security-event-summary", "version": 2}, 404),
        ({"workflow": "unknown-flow", "version": 1}, 404),
        ({"workflow": "security-event-summary", "version": "1"}, 422),
        ({"workflow": "security-event-summary"}, 422),
        ({"workflow": "security-event-summary", "version": 1, "spec_yaml": "x"}, 422),
    ],
)
def test_submit_run_errors(client, registered, body, status):
    assert client.post("/runs", json=body).status_code == status


def test_list_runs_filters_and_orders_newest_first(client, registered, workflows_dir):
    dq_yaml = (workflows_dir / "event-data-quality.yaml").read_text(encoding="utf-8")
    assert client.post("/workflows", json={"spec_yaml": dq_yaml}).status_code == 201
    first = _submit(client).json()["run_id"]
    second = _submit(client).json()["run_id"]
    _submit(client, workflow="event-data-quality")

    assert len(client.get("/runs").json()) == 3
    filtered = client.get("/runs", params={"workflow": "security-event-summary"}).json()
    assert [r["run_id"] for r in filtered] == [second, first]
    assert len(client.get("/runs", params={"limit": 1}).json()) == 1
    assert client.get("/runs", params={"limit": 0}).status_code == 422


def test_get_unknown_run_returns_404(client):
    response = client.get("/runs/does-not-exist")
    assert response.status_code == 404
    assert response.json() == {"detail": "run not found"}


def test_failed_run_exposes_failure_detail(example_yaml):
    def crash(ctx):
        raise RuntimeError("boom")

    store = InMemoryStore()
    executor = LocalExecutor(store, tasks={**BUILTIN_TASKS, "read_fixture": crash})
    client = TestClient(create_app(store=store, executor=executor))
    client.post("/workflows", json={"spec_yaml": example_yaml})
    response = _submit(client)
    assert response.status_code == 202
    body = response.json()
    assert body["status"] == "failed"
    assert body["error"] == {
        "type": "RuntimeError",
        "message": "unhandled error in task",
        "step_id": "collect",
    }
    assert [s["status"] for s in body["steps"]] == ["failed", "skipped"]
