"""lan_client launch args from the control room: an empty token must not produce `-p auth_token:=`."""
import pytest

admin_node = pytest.importorskip("project_a_llm.admin_node")


def test_empty_token_is_omitted():
    args = admin_node.lan_client_ros_args("http://192.168.50.20:8769", "")
    assert args == ["--ros-args", "-p", "remote_url:=http://192.168.50.20:8769"]
    assert not any(a.startswith("auth_token:=") for a in args)
    assert admin_node.lan_client_ros_args("http://h:8769", "   ") == args[:2] + ["remote_url:=http://h:8769"]


def test_token_is_passed():
    args = admin_node.lan_client_ros_args("http://h:8769", "arm-jarvis-demo")
    assert args[-2:] == ["-p", "auth_token:=arm-jarvis-demo"]
