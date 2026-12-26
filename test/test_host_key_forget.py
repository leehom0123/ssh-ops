"""Host-key rotation tooling and config hot-reload regressions.

Offline: known_hosts and the servers dir are redirected into a temp file /
directory, and connections are never opened. Covers the module-level
forget_host_key, its pool wrapper (cached vs uncached server), the mtime
fingerprint that rebuilds cached connections after external YAML edits,
the insecure-direct key-store fix, and both CLI/MCP entry points.
"""
import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest
import paramiko
import yaml

import cli
import mcp_server
import ssh_client
from ssh_client import ConnectionPool, SSHConnection, forget_host_key
from mcp_server import handle_message


@pytest.fixture
def kh_path(tmp_path, monkeypatch):
    """Redirect known_hosts into an empty temp file."""
    path = tmp_path / "known_hosts"
    monkeypatch.setattr("ssh_client.config.KNOWN_HOSTS_PATH", path)
    return path


@pytest.fixture
def servers_dir(tmp_path, monkeypatch):
    dir_path = tmp_path / "servers"
    dir_path.mkdir()
    monkeypatch.setattr("ssh_client.config.SERVERS_DIR", dir_path)
    return dir_path


@pytest.fixture
def pool(servers_dir):
    conn_pool = ConnectionPool()
    yield conn_pool
    conn_pool.close_all()


@pytest.fixture
def key1():
    return paramiko.RSAKey.generate(1024)


@pytest.fixture
def key2():
    return paramiko.RSAKey.generate(1024)


def _seed(path, host, key, extra=""):
    path.write_text(f"{host} {key.get_name()} {key.get_base64()}\n{extra}",
                    encoding="utf-8")


def _entry(host, key):
    return f"{host} {key.get_name()} {key.get_base64()}"


# ── module function ──────────────────────────────────────────────
def test_forget_removes_every_key_type_for_the_endpoint(kh_path, key1, key2):
    kh_path.write_text(
        _entry("10.0.0.8", key1) + "\n"
        + _entry("10.0.0.8", key2) + "\n"
        + _entry("10.0.0.9", key1) + "\n", encoding="utf-8")
    result = forget_host_key("10.0.0.8")
    assert result == {"host": "10.0.0.8", "removed": True}
    remaining = kh_path.read_text(encoding="utf-8")
    assert "10.0.0.8" not in remaining
    assert "10.0.0.9" in remaining  # unrelated entries survive


def test_forget_uses_bracketed_display_for_nondefault_port(kh_path, key1):
    _seed(kh_path, "[10.0.0.8]:2222", key1)
    assert forget_host_key("10.0.0.8", 2222)["removed"] is True
    assert "[10.0.0.8]:2222" not in kh_path.read_text(encoding="utf-8")


def test_forget_is_idempotent_and_leaves_the_file_alone_when_nothing_matches(kh_path, key1):
    _seed(kh_path, "10.0.0.9", key1)
    before = kh_path.read_bytes()
    assert forget_host_key("10.0.0.8") == {"host": "10.0.0.8", "removed": False}
    assert kh_path.read_bytes() == before  # untouched file
    # A missing file is also not an error and stays absent.
    kh_path.unlink()
    assert forget_host_key("10.0.0.8")["removed"] is False
    assert not kh_path.exists()


def test_forget_rejects_out_of_range_ports(kh_path):
    for port in (0, 70000, -1):
        with pytest.raises(ValueError, match="port"):
            forget_host_key("10.0.0.8", port)


def test_forget_survives_a_malformed_known_hosts_by_rewriting(kh_path, key1):
    # Lines are filtered textually, so unparseable or comment lines survive
    # and only the target endpoint's rows are removed.
    kh_path.write_text("# a comment\n"
                       + _entry("10.0.0.8", key1) + "\n", encoding="utf-8")
    assert forget_host_key("10.0.0.8")["removed"] is True
    remaining = kh_path.read_text(encoding="utf-8")
    assert "10.0.0.8" not in remaining
    assert "# a comment" in remaining


# ── pool wrapper ────────────────────────────────────────────────
class StubConn:
    """Stand-in for a live cached connection (close() only toggles a flag)."""

    def __init__(self, host, port):
        self.host, self.port = host, port
        self.closed = False

    def close(self):
        self.closed = True


def test_pool_forget_by_server_uses_live_endpoint_and_discards_cache(pool, servers_dir, kh_path, key1):
    (servers_dir / "demo.yml").write_text(yaml.safe_dump(
        {"server": {"host": "10.0.0.8", "user": "u"}}), encoding="utf-8")
    _seed(kh_path, "[10.0.0.8]:2222", key1)
    stub = StubConn("10.0.0.8", 2222)  # live port differs from the YAML default
    pool._pool["demo"] = stub
    result = pool.forget_host_key(server_name="demo")
    assert result == {"host": "[10.0.0.8]:2222", "removed": True, "server": "demo"}
    assert stub.closed is True and "demo" not in pool._pool


def test_pool_forget_reads_yaml_when_never_connected(pool, servers_dir, kh_path, key1):
    (servers_dir / "demo.yml").write_text(yaml.safe_dump(
        {"server": {"host": "10.0.0.8", "user": "u", "port": 2222}}), encoding="utf-8")
    _seed(kh_path, "[10.0.0.8]:2222", key1)
    result = pool.forget_host_key(server_name="demo")
    assert result["host"] == "[10.0.0.8]:2222" and result["removed"] is True


def test_pool_forget_resolves_host_through_extends(pool, servers_dir, kh_path, key1):
    (servers_dir / "base.yml").write_text(yaml.safe_dump(
        {"server": {"host": "10.9.9.9", "user": "shared"}}), encoding="utf-8")
    (servers_dir / "demo.yml").write_text(yaml.safe_dump(
        {"extends": ["base.yml"], "server": {"user": "u"}}), encoding="utf-8")
    _seed(kh_path, "10.9.9.9", key1)
    result = pool.forget_host_key(server_name="demo")
    assert result["host"] == "10.9.9.9" and result["removed"] is True


def test_pool_forget_requires_exactly_one_of_server_and_host(pool):
    with pytest.raises(ValueError, match="not both"):
        pool.forget_host_key(server_name="demo", host="10.0.0.8")
    with pytest.raises(ValueError, match="server_name"):
        pool.forget_host_key()
    with pytest.raises(ValueError, match="server_name"):
        pool.forget_host_key(host="   ")


# ── external-edit hot reload ────────────────────────────────────
def _write_server(servers_dir, host="10.0.0.8"):
    (servers_dir / "demo.yml").write_text(yaml.safe_dump(
        {"server": {"host": host, "user": "u"}}), encoding="utf-8")


def _bump_mtime(path):
    stat = path.stat()
    os.utime(path, (stat.st_atime, stat.st_mtime + 2))


def test_get_rebuilds_connection_after_external_yaml_edit(pool, servers_dir):
    _write_server(servers_dir)
    first = pool.get("demo")
    assert pool.get("demo") is first  # unchanged file reuses the cache
    _write_server(servers_dir, host="10.0.0.9")
    _bump_mtime(servers_dir / "demo.yml")  # external edit, no pool tool call
    second = pool.get("demo")
    assert second is not first
    assert second.host == "10.0.0.9"


def test_get_rebuilds_connection_after_extends_base_edit(pool, servers_dir):
    (servers_dir / "base.yml").write_text(yaml.safe_dump(
        {"server": {"host": "10.0.0.8", "user": "shared"}}), encoding="utf-8")
    (servers_dir / "demo.yml").write_text(yaml.safe_dump(
        {"extends": ["base.yml"], "server": {"user": "u"}}), encoding="utf-8")
    first = pool.get("demo")
    _bump_mtime(servers_dir / "base.yml")  # only the base changes
    assert pool.get("demo") is not first


def test_get_recovers_when_the_yml_is_deleted_then_restored(pool, servers_dir):
    _write_server(servers_dir)
    first = pool.get("demo")
    (servers_dir / "demo.yml").unlink()
    with pytest.raises(FileNotFoundError):
        pool.get("demo")
    _write_server(servers_dir, host="10.0.0.9")
    third = pool.get("demo")  # the failed lookup must not poison the cache
    assert third is not first
    assert third.host == "10.0.0.9"


# ── insecure direct path accepts changed keys ───────────────────
def test_insecure_direct_client_starts_from_empty_key_store(tmp_path, key1):
    known = tmp_path / "known_hosts"
    known.write_text(_entry("10.0.0.8", key1), encoding="utf-8")
    conn = SSHConnection({"host": "10.0.0.8", "user": "u",
                          "host_key_checking": "insecure"})
    with patch.object(ssh_client.config, "KNOWN_HOSTS_PATH", known):
        client = conn._make_client()
        # The endpoint is in the file but absent from the client's store:
        # Paramiko only raises BadHostKeyException for keys it has already
        # loaded, so an empty store plus AutoAddPolicy accepts a rotated key.
        assert client.get_host_keys().lookup("10.0.0.8") is None
        assert isinstance(client._policy, paramiko.AutoAddPolicy)


def test_tofu_direct_client_still_loads_known_hosts(tmp_path, key1):
    known = tmp_path / "known_hosts"
    known.write_text(_entry("10.0.0.8", key1), encoding="utf-8")
    conn = SSHConnection({"host": "10.0.0.8", "user": "u"})
    with patch.object(ssh_client.config, "KNOWN_HOSTS_PATH", known):
        client = conn._make_client()
        assert client.get_host_keys().lookup("10.0.0.8") is not None
        assert isinstance(client._policy, paramiko.RejectPolicy)


def test_insecure_still_rejects_nothing_on_the_probe_path(tmp_path, key1, key2):
    # insecure skips the probe entirely: a changed key never reaches a check.
    conn = SSHConnection({"host": "10.0.0.8", "user": "u",
                          "host_key_checking": "insecure"})
    known = tmp_path / "known_hosts"
    with patch.object(ssh_client.config, "KNOWN_HOSTS_PATH", known):
        conn._probe_host_key(proxy=None)  # returns without touching the file
        assert not known.exists()


# ── mismatch error points at the sanctioned fix ─────────────────
def test_mismatch_error_names_forget_tool(tmp_path):
    conn = SSHConnection({"host": "10.0.0.8", "user": "u"})
    known = tmp_path / "known_hosts"
    with patch.object(ssh_client.config, "KNOWN_HOSTS_PATH", known):
        conn._check_or_record_host_key(paramiko.RSAKey.generate(1024))
        message = ""
        try:
            conn._check_or_record_host_key(paramiko.RSAKey.generate(1024))
        except paramiko.SSHException as exc:
            message = str(exc)
        assert "forget-host-key" in message and "ssh_forget_host_key" in message


# ── MCP tool ───────────────────────────────────────────────────
def _mcp_call(request_id, name, arguments):
    response = handle_message({"jsonrpc": "2.0", "id": request_id,
                               "method": "tools/call",
                               "params": {"name": name, "arguments": arguments}})
    result = response["result"]
    if result.get("isError"):
        raise AssertionError(result["content"][0]["text"])
    return json.loads(result["content"][0]["text"])


def _mcp_error(request_id, name, arguments):
    response = handle_message({"jsonrpc": "2.0", "id": request_id,
                               "method": "tools/call",
                               "params": {"name": name, "arguments": arguments}})
    result = response["result"]
    assert result["isError"] is True
    return result["content"][0]["text"]


def test_mcp_forget_host_key_by_server_and_by_host(pool, servers_dir, kh_path, key1, monkeypatch):
    (servers_dir / "demo.yml").write_text(yaml.safe_dump(
        {"server": {"host": "10.0.0.8", "user": "u"}}), encoding="utf-8")
    _seed(kh_path, "10.0.0.8", key1)
    monkeypatch.setattr(mcp_server, "pool", pool)
    assert _mcp_call(1, "ssh_forget_host_key", {"server": "demo"}) == {
        "host": "10.0.0.8", "removed": True, "server": "demo"}
    _seed(kh_path, "10.0.0.9", key1)
    assert _mcp_call(2, "ssh_forget_host_key",
                     {"host": "10.0.0.9", "port": 22})["removed"] is True


def test_mcp_forget_host_key_rejects_schema_violations(monkeypatch):
    monkeypatch.setattr(mcp_server, "pool", ConnectionPool())
    assert "server_name or" in _mcp_error(1, "ssh_forget_host_key", {})
    assert "not both" in _mcp_error(2, "ssh_forget_host_key",
                                    {"server": "a", "host": "b"})


def test_mcp_static_registry_grew_to_23():
    assert len(mcp_server.STATIC_TOOLS) == 23
    spec = mcp_server.STATIC_TOOLS["ssh_forget_host_key"]
    assert spec.annotations == {"readOnlyHint": False, "destructiveHint": True}
    assert "Exactly one of" in spec.description
    tool = spec.tool()
    names = sorted(tool["inputSchema"]["properties"])
    assert names == ["host", "port", "server"]


# ── CLI ────────────────────────────────────────────────────────
def _main(monkeypatch, *args):
    monkeypatch.setattr("sys.argv", ["cli.py", *(str(a) for a in args)])
    cli.main()


def test_cli_forget_by_server_and_raw_host(monkeypatch, pool, servers_dir, kh_path, key1, capsys):
    monkeypatch.setattr(cli, "pool", pool)
    (servers_dir / "demo.yml").write_text(yaml.safe_dump(
        {"server": {"host": "10.0.0.8", "user": "u"}}), encoding="utf-8")
    _seed(kh_path, "10.0.0.8", key1)
    _main(monkeypatch, "forget-host-key", "demo")
    assert json.loads(capsys.readouterr().out) == {
        "host": "10.0.0.8", "removed": True, "server": "demo"}
    _seed(kh_path, "10.0.0.9", key1)
    _main(monkeypatch, "forget-host-key", "--host", "10.0.0.9")
    assert json.loads(capsys.readouterr().out)["removed"] is True


def test_cli_forget_argument_errors(monkeypatch, servers_dir, capsys):
    monkeypatch.setattr(cli, "pool", ConnectionPool())
    with pytest.raises(SystemExit) as excinfo:
        _main(monkeypatch, "forget-host-key")
    assert excinfo.value.code == 1
    assert capsys.readouterr().err.startswith("Usage:")
    with pytest.raises(SystemExit) as excinfo:
        _main(monkeypatch, "forget-host-key", "demo", "--port", "2222")
    assert excinfo.value.code == 2
    assert "--port" in capsys.readouterr().err
