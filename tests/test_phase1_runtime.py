"""Black-box Phase 1 checks against a running Docker Compose stack.

Run after enabling the hook with: pytest tests/test_phase1_runtime.py
"""
import re
import os
import subprocess

import httpx
from app.config import Settings

BASE_URL = os.environ.get("TOMATO_BASE_URL", "http://localhost:8000")
DOCKER = "/Applications/Docker.app/Contents/Resources/bin/docker"
COMPOSE_ENV = {**os.environ, "DOCKER_CLI_PLUGIN_EXTRA_DIRS":
               "/Applications/Docker.app/Contents/Resources/cli-plugins"}


def _admin_identity():
    result = subprocess.run(
        [DOCKER, "compose", "exec", "-T", "api", "python", "-m", "app.bootstrap_admin"],
        env=COMPOSE_ENV, check=True, capture_output=True, text=True)
    actor_id = re.search(r"Admin ID: ([\w-]+)", result.stdout).group(1)
    token = re.search(r"Bearer token: (\S+)", result.stdout).group(1)
    return actor_id, token


def test_eval_hook_configuration_defaults_off(monkeypatch):
    monkeypatch.delenv("ENABLE_EVAL_HOOKS", raising=False)
    monkeypatch.delenv("EVAL_ACTORS_ENABLED", raising=False)
    assert Settings(_env_file=None).enable_eval_hooks is False
    monkeypatch.setenv("ENABLE_EVAL_HOOKS", "true")
    assert Settings(_env_file=None).enable_eval_hooks is True
    monkeypatch.delenv("ENABLE_EVAL_HOOKS")
    monkeypatch.setenv("EVAL_ACTORS_ENABLED", "true")
    assert Settings(_env_file=None).enable_eval_hooks is True


def test_eval_actor_contract_tokens_rbac_and_rider_location():
    with httpx.Client(base_url=BASE_URL, timeout=10) as client:
        response = client.post("/api/eval/actors", json={
            "riders": 1, "restaurants": 1, "customers": 1,
            "near": {"lat": 12.9716, "lng": 77.5946}, "rider_capacity": 2,
        })
        assert response.status_code == 200, response.text
        data = response.json()
        assert set(data) == {"riders", "restaurants", "customers"}
        rider = data["riders"][0]
        restaurant = data["restaurants"][0]
        customer = data["customers"][0]
        assert set(rider) == {"id", "token", "capacity"}
        assert set(restaurant) == {"id", "token"}
        assert set(customer) == {"id", "token"}
        assert rider["capacity"] == 2

        # Database confirms capacity and Redis GEO confirms the evaluator's
        # supplied starting coordinate before any rider ping is sent.
        sql = subprocess.run(
            [DOCKER, "compose", "exec", "-T", "postgres", "psql", "-U", "tomato",
             "-d", "tomato", "-Atc",
             f"SELECT role || ':' || capacity FROM actors WHERE id='{rider['id']}'"],
            env=COMPOSE_ENV, check=True, capture_output=True, text=True)
        assert sql.stdout.strip() == "rider:2"
        geo = subprocess.run(
            [DOCKER, "compose", "exec", "-T", "redis", "redis-cli", "--raw", "GEOPOS",
             "tomato:riders:geo", rider["id"]],
            env=COMPOSE_ENV, check=True, capture_output=True, text=True)
        longitude, latitude = map(float, geo.stdout.splitlines())
        assert abs(latitude - 12.9716) < 0.00001
        assert abs(longitude - 77.5946) < 0.00001

        # A valid rider JWT is accepted for its own location update.
        headers = {"Authorization": f"Bearer {rider['token']}"}
        location = client.post(f"/api/riders/{rider['id']}/location", headers=headers,
                               json={"lat": 12.9716, "lng": 77.5946})
        assert location.status_code == 200, location.text

        # JWTs are valid but role authorization rejects non-riders on this route.
        for actor in (restaurant, customer):
            denied = client.post(
                f"/api/riders/{rider['id']}/location",
                headers={"Authorization": f"Bearer {actor['token']}"},
                json={"lat": 12.9716, "lng": 77.5946},
            )
            assert denied.status_code == 403, denied.text

        _admin_id, admin_token = _admin_identity()
        admin_denied = client.post(
            f"/api/riders/{rider['id']}/location",
            headers={"Authorization": f"Bearer {admin_token}"},
            json={"lat": 12.9716, "lng": 77.5946},
        )
        assert admin_denied.status_code == 403, admin_denied.text



def test_eval_input_validation_has_consistent_error_shape():
    with httpx.Client(base_url=BASE_URL, timeout=10) as client:
        response = client.post("/api/eval/actors", json={
            "riders": 1, "restaurants": 1, "customers": 1,
            "near": {"lat": 100, "lng": 181}, "rider_capacity": 2,
        })
        assert response.status_code == 422, response.text
        body = response.json()
        assert set(body) == {"error"}
        assert body["error"]["code"] == "validation_error"
        assert body["error"]["message"] == "Request validation failed"
        assert body["error"]["details"]
