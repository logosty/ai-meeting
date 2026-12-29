"""桌面桥接服务启停与协议协商。"""

import importlib.util
from pathlib import Path
from unittest.mock import Mock, call

import pytest


@pytest.fixture
def bridge():
    path = Path(__file__).resolve().parents[2] / "macos" / "bridge.py"
    spec = importlib.util.spec_from_file_location("ai_meeting_bridge", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.request = Mock()
    module.time = Mock()
    return module


def test_ping_timeout_does_not_stop_running_service(bridge, tmp_path):
    (tmp_path / "am.sock").touch()
    bridge.request.side_effect = ValueError("连接中断")
    with pytest.raises(ValueError, match="连接中断"):
        bridge.dispatch(tmp_path, "snapshot", {"channel_id": "lobby", "start": True})
    bridge.request.assert_called_once_with(tmp_path, "ping", {})


def test_legacy_service_and_compatible_protocol_keep_running(bridge, tmp_path):
    (tmp_path / "am.sock").touch()
    for fields in ({}, {"protocol_version": bridge.PROTOCOL_VERSION}):
        bridge.request.return_value = {"ok": True, "server_version": "3.13.2", **fields}
        assert bridge.dispatch(tmp_path, "start-service", {})["started"]
    assert bridge.request.call_args_list == [call(tmp_path, "ping", {})] * 2


def test_incompatible_service_restarts_and_checks_new_protocol(bridge, tmp_path):
    socket = tmp_path / "am.sock"
    socket.touch()
    bridge.request.side_effect = [
        {"ok": True, "protocol_version": bridge.PROTOCOL_VERSION + 1},
        {"ok": True},
        {"ok": True, "protocol_version": bridge.PROTOCOL_VERSION},
    ]
    bridge.time.sleep.side_effect = lambda _: socket.unlink()
    bridge.dispatch(tmp_path, "start-service", {})
    assert bridge.request.call_args_list == [
        call(tmp_path, "ping", {}),
        call(tmp_path, "stop", {}, start=False),
        call(tmp_path, "ping", {}),
    ]


def test_stop_reports_timeout_and_failed_request(bridge, tmp_path):
    (tmp_path / "am.sock").touch()
    bridge.request.return_value = {"ok": True}
    with pytest.raises(ValueError, match="停止超时"):
        bridge.dispatch(tmp_path, "stop-service", {})
    bridge.request.side_effect = ValueError("连接中断")
    with pytest.raises(ValueError, match="连接中断"):
        bridge.dispatch(tmp_path, "stop-service", {})


def test_poll_never_starts_server_and_explicit_start_still_works(bridge, tmp_path):
    with pytest.raises(ValueError, match="服务已停止"):
        bridge.dispatch(tmp_path, "snapshot", {"channel_id": "lobby"})
    bridge.request.assert_not_called()
    bridge.request.return_value = {"ok": True, "protocol_version": bridge.PROTOCOL_VERSION}
    assert bridge.dispatch(tmp_path, "start-service", {})["started"]
    bridge.request.assert_called_once_with(tmp_path, "ping", {})

    (tmp_path / "am.sock").touch()
    bridge.request.reset_mock()
    bridge.request.side_effect = [[{"channel_id": "lobby"}], {"online_members": []}, {"messages": []}]
    bridge.dispatch(tmp_path, "snapshot", {"channel_id": "lobby"})
    assert all(item.kwargs["start"] is False for item in bridge.request.call_args_list)
