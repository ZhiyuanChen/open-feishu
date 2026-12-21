from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path
from typing import Any

import httpx

from feishu.agent.bundles import BundleContext, build_tool_registry
from feishu.agent.context import ToolContext, use_tool_context
from feishu.agent.result import ToolOutcome
from feishu.integrations import SlurmWebGatewayClient, register_bundled_integrations


def test_slurmweb_gateway_client(tmp_path: Path) -> None:
    key = tmp_path / "jwt.key"
    key.write_text("gateway-key", encoding="utf-8")
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert request.headers["authorization"].startswith("Bearer ")
        if request.url.path == "/api/agents/a800-1/ping":
            return httpx.Response(200, json={"versions": {"api": "0.0.44"}})
        if request.url.path == "/api/agents/a800-1/nodes":
            return httpx.Response(200, json=[{"name": "gpu-1", "state": ["DOWN"], "reason": "maintenance"}])
        if request.url.path == "/api/agents/a800-1/partitions":
            return httpx.Response(200, json=[{"name": "gpu", "state": ["UP"], "total_nodes": 1}])
        if request.url.path == "/api/agents/a800-1/jobs":
            return httpx.Response(
                200,
                json=[
                    {"job_id": 1, "user_name": "qinghanw313", "job_state": ["RUNNING"]},
                    {"job_id": 2, "user_name": "other", "job_state": ["RUNNING"]},
                ],
            )
        raise AssertionError(request.url.path)

    async def run() -> dict[str, Any]:
        client = SlurmWebGatewayClient(
            "http://slurm-web-gateway:5011",
            cluster="a800-1",
            jwt_key_file=str(key),
            groups=("cluster.a800-1.user",),
            transport=httpx.MockTransport(handler),
        )
        with use_tool_context(ToolContext(user={"user_id": "qinghanw313"})):
            status = await client.cluster_status(max_jobs=10, max_unhealthy_nodes=10)
            jobs = await client.jobs(max_results=10)
        return {"status": status, "jobs": jobs}

    result = asyncio.run(run())

    assert result["status"]["jobs"]["items"] == [
        {"job_id": 1, "user": "qinghanw313", "states": ["running"], "cluster": "a800-1"}
    ]
    assert result["jobs"]["jobs"] == [{"job_id": 1, "user": "qinghanw313", "states": ["running"], "cluster": "a800-1"}]
    token = requests[0].headers["authorization"].removeprefix("Bearer ")
    payload = json.loads(_decode_segment(token.split(".")[1]))
    assert payload["aud"] == "slurm-web"
    assert payload["sub"] == "qinghanw313"
    assert payload["groups"] == ["cluster.a800-1.user"]


def test_slurmweb_gateway_client_with_user(tmp_path: Path) -> None:
    key = tmp_path / "jwt.key"
    key.write_text("gateway-key", encoding="utf-8")
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"versions": {"api": "0.0.44"}})

    async def run() -> None:
        client = SlurmWebGatewayClient(
            "http://slurm-web-gateway:5011",
            cluster="a800-1",
            jwt_key_file=str(key),
            transport=httpx.MockTransport(handler),
        ).with_user("qinghanw313")
        with use_tool_context(ToolContext(user={"open_id": "ou_qing"})):
            await client.ping()

    asyncio.run(run())

    token = requests[0].headers["authorization"].removeprefix("Bearer ")
    payload = json.loads(_decode_segment(token.split(".")[1]))
    assert payload["sub"] == "qinghanw313"


def test_slurmweb_gateway_client_multiple_clusters(tmp_path: Path) -> None:
    key = tmp_path / "jwt.key"
    key.write_text("gateway-key", encoding="utf-8")
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        path = request.url.path
        if path == "/api/agents/a800-1/ping":
            return httpx.Response(200, json={"versions": {"slurm": "25.11.2"}})
        if path == "/api/agents/4090-3/ping":
            return httpx.Response(200, json={"versions": {"slurm": "25.11.2"}})
        if path == "/api/agents/a800-1/nodes":
            return httpx.Response(200, json=[{"name": "a800-node", "state": ["ALLOCATED"]}])
        if path == "/api/agents/4090-3/nodes":
            return httpx.Response(200, json=[{"name": "4090-node", "state": ["IDLE"]}])
        if path == "/api/agents/a800-1/partitions":
            return httpx.Response(200, json=[{"name": "gpu", "state": ["UP"]}])
        if path == "/api/agents/4090-3/partitions":
            return httpx.Response(200, json=[{"name": "gpu", "state": ["UP"]}])
        if path == "/api/agents/a800-1/jobs":
            return httpx.Response(200, json=[{"job_id": 1, "user_name": "qinghanw313"}])
        if path == "/api/agents/4090-3/jobs":
            return httpx.Response(200, json=[{"job_id": 2, "user_name": "other"}])
        raise AssertionError(path)

    async def run() -> dict[str, Any]:
        client = SlurmWebGatewayClient(
            "http://slurm-web-gateway:5011",
            cluster=("a800-1", "4090-3"),
            jwt_key_file=str(key),
            transport=httpx.MockTransport(handler),
        )
        with use_tool_context(ToolContext(user={"user_id": "qinghanw313"})):
            status = await client.cluster_status(max_jobs=10, max_unhealthy_nodes=10)
            nodes = await client.nodes(max_results=10)
            partitions = await client.partitions(max_results=10)
        return {"client": client, "status": status, "nodes": nodes, "partitions": partitions}

    result = asyncio.run(run())

    assert result["client"].groups == ("cluster.a800-1.user", "cluster.4090-3.user")
    assert result["status"]["nodes"]["count"] == 2
    assert result["status"]["jobs"]["items"] == [{"job_id": 1, "user": "qinghanw313", "cluster": "a800-1"}]
    assert {node["cluster"] for node in result["nodes"]["nodes"]} == {"a800-1", "4090-3"}
    assert {partition["cluster"] for partition in result["partitions"]["partitions"]} == {"a800-1", "4090-3"}
    token = requests[0].headers["authorization"].removeprefix("Bearer ")
    payload = json.loads(_decode_segment(token.split(".")[1]))
    assert payload["groups"] == ["cluster.a800-1.user", "cluster.4090-3.user"]


def test_slurmweb_gateway_config_registers_client(tmp_path: Path) -> None:
    key = tmp_path / "jwt.key"
    key.write_text("gateway-key", encoding="utf-8")
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert request.url.path == "/api/agents/a800-1/jobs"
        return httpx.Response(200, json=[{"job_id": 7, "user_name": "qinghanw313", "job_state": "RUNNING"}])

    async def run():
        register_bundled_integrations()
        registry = build_tool_registry(
            ["slurm"],
            BundleContext(
                extra={
                    "slurm": {
                        "gateway_url": "http://slurm-web-gateway:5011",
                        "cluster": "a800-1",
                        "jwt_key_file": str(key),
                        "groups": ("cluster.a800-1.user",),
                        "transport": httpx.MockTransport(handler),
                    }
                }
            ),
        )
        with use_tool_context(ToolContext(user={"user_id": "qinghanw313"})):
            return await registry.dispatch("list_slurm_jobs", {"max_results": 5})

    result = asyncio.run(run())

    assert result.outcome is ToolOutcome.COMPLETED
    assert result.content["jobs"] == [{"job_id": 7, "user": "qinghanw313", "states": ["running"], "cluster": "a800-1"}]
    token = requests[0].headers["authorization"].removeprefix("Bearer ")
    payload = json.loads(_decode_segment(token.split(".")[1]))
    assert payload["sub"] == "qinghanw313"


def test_slurmweb_gateway_job_detail(tmp_path: Path) -> None:
    key = tmp_path / "jwt.key"
    key.write_text("gateway-key", encoding="utf-8")
    # Job ids are per cluster: 7 is someone else's old job on a800-1 and the requester's job on 4090-3.
    jobs = {
        ("a800-1", 7): {"job_id": 7, "user": "other", "state": {"current": ["COMPLETED"]}},
        ("4090-3", 7): {
            "job_id": 7,
            "user": "qinghanw313",
            "state": {"current": ["COMPLETED"], "reason": "None"},
            "time": {
                "submission": 1766300000,
                "start": 1766300060,
                "end": 1766303660,
                "elapsed": 3600,
                "limit": {"set": True, "infinite": False, "number": 120},
            },
            "tres": {"allocated": [{"type": "cpu", "count": 8}, {"type": "gres", "name": "gpu", "count": 2}]},
            "exit_code": {"status": ["SUCCESS"], "return_code": {"set": True, "infinite": False, "number": 0}},
            "working_directory": "/home/qinghanw313/run",
            "script": "export TOKEN=secret",
        },
        ("a800-1", 8): {"job_id": 8, "user": "other", "state": {"current": ["RUNNING"]}},
        # slurmctld fills end_time with the planned end for running jobs.
        ("a800-1", 9): {
            "job_id": 9,
            "user": "qinghanw313",
            "job_state": ["RUNNING"],
            "start_time": 1766300060,
            "end_time": 1766307260,
        },
    }
    requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.path)
        _, _, _, cluster, _, job_id = request.url.path.split("/")
        job = jobs.get((cluster, int(job_id)))
        return httpx.Response(200, json=job) if job else httpx.Response(404)

    async def run() -> tuple[Any, Any, Any, Any]:
        register_bundled_integrations()
        config = {
            "gateway_url": "http://slurm-web-gateway:5011",
            "cluster": "a800-1,4090-3",
            "jwt_key_file": str(key),
            "transport": httpx.MockTransport(handler),
        }
        registry = build_tool_registry(["slurm"], BundleContext(extra={"slurm": config}))
        with use_tool_context(ToolContext(user={"user_id": "qinghanw313"})):
            own = await registry.dispatch("get_slurm_job", {"job_id": 7})
            other = await registry.dispatch("get_slurm_job", {"job_id": 8})
            running = await registry.dispatch("get_slurm_job", {"job_id": 9})
            requests.clear()
            unknown = await registry.dispatch("get_slurm_job", {"job_id": 7, "cluster": "../../api/users"})
        return own, other, running, unknown

    own, other, running, unknown = asyncio.run(run())

    assert own.content == {
        "jobs": [
            {
                "job_id": 7,
                "user": "qinghanw313",
                "states": ["completed"],
                "reason": "None",
                "submit_time": "2025-12-21 14:53",
                "start_time": "2025-12-21 14:54",
                "end_time": "2025-12-21 15:54",
                "elapsed_seconds": 3600,
                "time_limit_minutes": 120,
                "tres_alloc": "cpu=8,gres/gpu=2",
                "exit_code": 0,
                "exit_status": ["success"],
                "working_directory": "/home/qinghanw313/run",
                "cluster": "4090-3",
            }
        ],
        "timezone": "Asia/Shanghai",
    }
    assert other.outcome is ToolOutcome.FAILED
    assert other.content == "没有找到你名下的这个 Slurm 作业"
    assert running.content["jobs"][0]["start_time"] == "2025-12-21 14:54"
    assert "end_time" not in running.content["jobs"][0]
    assert unknown.outcome is ToolOutcome.FAILED
    assert requests == []


def _decode_segment(segment: str) -> bytes:
    return base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4))
