"""Atomic plugin writes must be readable by the game, including during rollback."""

import os
import stat
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from mc_manager.config import FileManagerConfig
from mc_manager.file_manager import FileAccessDenied, ServerFileManager


@pytest.fixture
def server(tmp_path, monkeypatch):
    (tmp_path / "plugins" / "Geyser-Velocity" / "extensions").mkdir(parents=True)
    manager = ServerFileManager(FileManagerConfig(root=tmp_path))
    monkeypatch.setattr(manager, "_is_managed_plugin", lambda p: p.is_relative_to(tmp_path / "plugins"))
    monkeypatch.setattr(manager, "_minecraft_group", lambda: 1234)
    return manager


def simulate_posix(monkeypatch, *, wrong_group=False):
    # Exercise the same write path on Windows, with real temp files and replace.
    original = os.fstat
    metadata = {}

    def chown(fd, uid, gid):
        assert uid == -1 and gid == 1234
        metadata[fd] = [gid, None]

    def chmod(fd, mode):
        metadata[fd][1] = mode

    def fstat(fd):
        actual = original(fd)
        if fd not in metadata:
            return actual
        gid, mode = metadata[fd]
        return SimpleNamespace(st_gid=99 if wrong_group else gid, st_mode=stat.S_IFREG | mode,
                               st_dev=actual.st_dev, st_ino=actual.st_ino)

    monkeypatch.setattr(os, "fchown", chown, raising=False)
    monkeypatch.setattr(os, "fchmod", chmod, raising=False)
    monkeypatch.setattr(os, "fstat", fstat)
    return metadata


@pytest.mark.parametrize("path", ["plugins/Test.jar", "plugins/Geyser-Velocity/extensions/Addon.JAR"])
def test_install_upgrade_and_rollback_are_checked_before_replace(server, monkeypatch, path):
    target = server.root / path
    metadata = simulate_posix(monkeypatch)
    checks = []

    def probe(args, **kw):
        assert args[:5] == ["/usr/bin/sudo", "-n", "-u", "minecraft", "/usr/local/sbin/read-minecraft-file"]
        assert args[5] == server.root.name and kw["check"] and kw["timeout"] > 0
        temp = server.root / args[6]
        assert temp.parent == target.parent and temp.name.startswith(".mc-manager-")
        assert all(mode == 0o640 for _, mode in metadata.values())
        checks.append((target.read_bytes() if target.exists() else None, temp.read_bytes()))

    monkeypatch.setattr(subprocess, "run", probe)
    for data in (b"old", b"new", b"old"):
        server.upload(path, data, overwrite=True)
        assert target.read_bytes() == data
    assert checks == [(None, b"old"), (b"old", b"new"), (b"new", b"old")]


@pytest.mark.parametrize("failure", ["chown", "wrong-group", "denied", "missing", "timeout"])
@pytest.mark.parametrize("existing", [True, False])
def test_no_partial_or_unreadable_install(server, monkeypatch, failure, existing):
    path = server.root / "plugins" / "Old.jar"
    if existing:
        path.write_bytes(b"good")
    simulate_posix(monkeypatch, wrong_group=failure == "wrong-group")

    def reject(*args, **kwargs):
        if failure == "denied":
            raise subprocess.CalledProcessError(1, "sudo")
        if failure == "timeout":
            raise subprocess.TimeoutExpired("sudo", 30)
        if failure == "missing":
            raise FileNotFoundError()
        raise AssertionError("plugin access check ran after failed permission setup")

    if failure == "chown":
        def denied(*args):
            raise PermissionError()
        monkeypatch.setattr(os, "fchown", denied)
    monkeypatch.setattr(subprocess, "run", reject)
    with pytest.raises(FileAccessDenied):
        server.upload("plugins/Old.jar", b"broken", overwrite=True)
    assert not list(path.parent.glob(".mc-manager-*"))
    assert (path.read_bytes() if path.exists() else None) == (b"good" if existing else None)


def test_plugin_config_is_shared_and_other_files_do_not_invoke_sudo(server, monkeypatch):
    server.upload("other.jar", b"normal", overwrite=False)
    metadata = simulate_posix(monkeypatch)
    calls = []
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: calls.append(a))
    server.write_text("plugins/config.yml", "test: true", None)
    assert len(calls) == 1 and list(metadata.values()) == [[1234, 0o660]]


def test_unexpected_acl_failure_keeps_original(server, monkeypatch):
    target = server.root / "plugins" / "original.jar"
    target.write_bytes(b"safe")
    simulate_posix(monkeypatch)

    def fail(fd, attribute):
        assert isinstance(fd, int) and attribute == "system.posix_acl_access"
        raise PermissionError()

    monkeypatch.setattr(os, "removexattr", fail, raising=False)
    with pytest.raises(FileAccessDenied):
        server.upload("plugins/original.jar", b"new", overwrite=True)
    assert target.read_bytes() == b"safe"
    assert not list(target.parent.glob(".mc-manager-*"))


@pytest.mark.skipif(os.name != "posix", reason="Linux directory descriptor")
def test_failed_directory_group_assignment_is_cleaned_up(server, monkeypatch):
    def fail(*args):
        raise PermissionError()
    monkeypatch.setattr(os, "fchown", fail)
    with pytest.raises(FileAccessDenied):
        server.create_directory("plugins/addon")
    assert not (server.root / "plugins/addon").exists()


@pytest.mark.skipif(os.name != "posix", reason="Linux managed server layout")
def test_only_managed_plugin_paths_are_checked():
    manager = ServerFileManager(FileManagerConfig(root=Path("/srv/minecraft/demo")))
    assert manager._is_managed_plugin(manager.root / "plugins" / "a.jar")
    assert not manager._is_managed_plugin(manager.root / "plugins-old" / "a.jar")
    assert not manager._is_managed_plugin(manager.root / "world" / "region" / "file.mca")
