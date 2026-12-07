from unittest.mock import Mock, call

import pytest

from framework import graph_sync_metrics


class Clock:
    def __init__(self):
        self.now = 100.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


@pytest.fixture
def clock(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(graph_sync_metrics, "time", clock)
    return clock


def make_client():
    client = Mock(spec=["node_info", "graph_channels", "graph_nodes", "list_peers"])
    client.node_info.return_value = {"version": "0.11.0", "commit_hash": "b6f722f"}
    client.graph_channels.return_value = {"channels": [{}]}
    client.graph_nodes.return_value = {"nodes": [{}]}
    client.list_peers.return_value = {"peers": [{"pubkey": "peer-key"}]}
    return client


def watch_testnet(client, **target_options):
    return graph_sync_metrics.sample_nodes_graph_sync_until_stable(
        [
            {
                "client": client,
                "label": "test_net",
                "wait_for_initial_sync": True,
                **target_options,
            }
        ],
        sample_interval_seconds=1,
        stable_seconds=1,
        max_duration_seconds=5,
    )["test_net"]


@pytest.mark.parametrize(
    ("version", "expected"),
    [
        ("0.10.1", False),
        ("0.10.10", False),
        ("0.11.0-rc2", False),
        ("0.11.0", True),
        ("0.11.0+build.1", True),
        ("0.11.1", True),
        ("1.0.0", True),
    ],
)
def test_initial_sync_requires_at_least_0_11_0(version, expected):
    version_output = f"fnn Fiber v{version} (d9b6bbd 2026-11-14)\n"

    assert graph_sync_metrics.supports_initial_graph_sync(version_output) is expected


def test_unknown_fnn_version_cannot_choose_initial_sync_mode():
    with pytest.raises(ValueError, match="Cannot read FNN version"):
        graph_sync_metrics.supports_initial_graph_sync("fnn Fiber dev")


def test_pending_sync_uses_its_start_time_and_keeps_waiting_past_stable_window(clock):
    client = make_client()
    client.node_info.return_value["synced_to_graph"] = False

    summary = watch_testnet(client, started_at=98.0)

    assert summary["reason"] == "max_duration_reached"
    assert summary["elapsed_seconds"] == 5.0
    assert summary["first_synced_seconds"] is None
    assert summary["final_synced_to_graph"] is False
    assert summary["graph_diagnostics_available"]
    assert summary["peer_diagnostics_available"]
    assert summary["final_graph_channels_count"] == 1
    assert client.method_calls == [
        call.node_info(),
        call.node_info(),
        call.node_info(),
        call.graph_channels({"limit": "0xffff"}),
        call.graph_nodes({"limit": "0xffff"}),
        call.list_peers(),
    ]


def test_readiness_time_and_version_survive_later_graph_rpc_failure(clock):
    client = make_client()
    node_info = client.node_info.return_value
    client.node_info.side_effect = [
        {**node_info, "synced_to_graph": False},
        {**node_info, "synced_to_graph": True},
    ]

    def fail_graph_channels(_params):
        clock.sleep(2)
        raise TimeoutError("graph_channels timed out")

    client.graph_channels.side_effect = fail_graph_channels

    summary = watch_testnet(client, started_at=99.0)

    assert summary["reason"] == "initial_graph_sync_completed"
    assert summary["first_synced_seconds"] == 2.0
    assert summary["elapsed_seconds"] == 4.0
    assert summary["final_synced_to_graph"] is True
    assert summary["node_version"] == "0.11.0"
    assert summary["node_commit_hash"] == "b6f722f"
    assert summary["query_failure_count"] == 1
    assert summary["rpc_stats"]["graph_channels"]["errors"] == 1
    assert not summary["graph_diagnostics_available"]
    assert not summary["samples"]
    assert summary["peer_diagnostics_available"]
    assert summary["final_peer_keys"] == ["peer-key"]
    assert client.node_info.call_count == 2
    client.graph_channels.assert_called_once()


@pytest.mark.parametrize(
    ("result", "reason"),
    [
        ({"synced_to_graph": None}, "graph_sync_disabled"),
        ({}, "graph_sync_status_unavailable"),
        ({"synced_to_graph": "true"}, "invalid_graph_sync_status"),
        ({"synced_to_graph": 1}, "invalid_graph_sync_status"),
    ],
)
def test_successful_status_response_reports_disabled_missing_and_invalid_separately(
    clock, result, reason
):
    client = make_client()
    client.node_info.return_value.update(result)

    summary = watch_testnet(client)

    assert summary["reason"] == reason
    assert summary["first_synced_seconds"] is None
    assert summary["query_failure_count"] == 0
    client.node_info.assert_called_once()
    client.graph_nodes.assert_called_once()


def test_node_info_errors_reach_deadline_without_claiming_status(clock):
    client = make_client()
    client.node_info.side_effect = TimeoutError("node_info timed out")

    summary = watch_testnet(client, started_at=97.0)

    assert summary["reason"] == "max_duration_reached"
    assert summary["first_synced_seconds"] is None
    assert summary["final_synced_to_graph"] is None
    assert summary["query_failure_count"] == 2
    assert summary["rpc_stats"]["node_info"]["errors"] == 2
    assert all(
        "node_info" in failure["errors"] for failure in summary["query_failures"]
    )
    client.graph_nodes.assert_called_once()


def test_legacy_and_ready_targets_finish_independently(clock):
    mainnet = make_client()
    testnet = make_client()
    testnet.node_info.return_value["synced_to_graph"] = True

    summaries = graph_sync_metrics.sample_nodes_graph_sync_until_stable(
        [
            {"client": mainnet, "label": "main_net"},
            {"client": testnet, "label": "test_net", "wait_for_initial_sync": True},
        ],
        sample_interval_seconds=1,
        stable_seconds=3,
        max_duration_seconds=5,
    )

    assert summaries["main_net"]["reason"] == "graph_stable"
    assert summaries["main_net"]["elapsed_seconds"] == 3.0
    assert len(summaries["main_net"]["samples"]) == 4
    assert summaries["test_net"]["reason"] == "initial_graph_sync_completed"
    assert summaries["test_net"]["first_synced_seconds"] == 0.0
    assert mainnet.node_info.call_count == 4
    testnet.node_info.assert_called_once()
    testnet.graph_nodes.assert_called_once()
