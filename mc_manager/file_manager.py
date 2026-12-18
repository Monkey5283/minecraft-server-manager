from __future__ import annotations

import errno
import hashlib
import os
import stat
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import BinaryIO, Iterator

from .config import FileManagerConfig


class FileManagerError(RuntimeError):
    status_code = 400


class InvalidFilePath(FileManagerError):
    status_code = 400


class ManagedFileNotFound(FileManagerError):
    status_code = 404


class FileAccessDenied(FileManagerError):
    status_code = 403


class FileConflict(FileManagerError):
    status_code = 409


class FileTooLarge(FileManagerError):
    status_code = 413


class FileNotEditable(FileManagerError):
    status_code = 415


def _version(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


@dataclass
class ManagedDownload:
    path: str
    name: str
    size: int
    handle: BinaryIO
    process: subprocess.Popen | None = None

    def iter_chunks(self, chunk_size: int = 1024 * 1024) -> Iterator[bytes]:
        try:
            while chunk := self.handle.read(chunk_size):
                yield chunk
        finally:
            self.close()

    def close(self) -> None:
        if not self.handle.closed:
            self.handle.close()
        if self.process is not None:
            if self.process.poll() is None:
                self.process.terminate()
            self.process.wait()


class ServerFileManager:
    def __init__(self, config: FileManagerConfig):
        self.config = config
        self.root = config.root.resolve()

    @staticmethod
    def normalize_path(raw_path: str, *, allow_root: bool = True) -> str:
        if "\\" in raw_path or any(
            ord(character) < 32 or ord(character) == 127 for character in raw_path
        ):
            raise InvalidFilePath("File path contains unsupported characters")
        if raw_path in {"", ".", "/"}:
            if allow_root:
                return ""
            raise InvalidFilePath("A file or directory name is required")
        path = PurePosixPath(raw_path)
        if path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
            raise InvalidFilePath("File path must stay inside the configured server root")
        return "/".join(path.parts)

    def _resolve(self, raw_path: str, *, allow_root: bool = True) -> tuple[str, Path]:
        normalized = self.normalize_path(raw_path, allow_root=allow_root)
        target = (self.root / normalized).resolve(strict=False)
        try:
            target.relative_to(self.root)
        except ValueError as exc:
            raise InvalidFilePath(
                "File path must stay inside the configured server root"
            ) from exc
        return normalized, target

    @staticmethod
    def _translate_os_error(exc: OSError, action: str) -> FileManagerError:
        if isinstance(exc, FileNotFoundError):
            return ManagedFileNotFound(f"{action}: file or directory not found")
        if isinstance(exc, PermissionError):
            return FileAccessDenied(f"{action}: permission denied")
        return FileManagerError(f"{action}: {exc}")

    def list_directory(self, raw_path: str) -> dict:
        normalized, directory = self._resolve(raw_path)
        if not directory.exists():
            raise ManagedFileNotFound("Directory not found")
        if not directory.is_dir():
            raise FileConflict("Requested path is not a directory")
        entries: list[dict] = []
        try:
            children = list(directory.iterdir())
        except OSError as exc:
            raise self._translate_os_error(exc, "Could not list directory") from exc
        for child in children:
            child_path = f"{normalized}/{child.name}" if normalized else child.name
            try:
                _, resolved_child = self._resolve(child_path, allow_root=False)
                child_stat = resolved_child.stat()
            except (FileManagerError, OSError):
                # Do not expose broken links or links that resolve outside the root.
                continue
            is_directory = stat.S_ISDIR(child_stat.st_mode)
            is_file = stat.S_ISREG(child_stat.st_mode)
            if not (is_directory or is_file):
                continue
            entries.append(
                {
                    "name": child.name,
                    "path": child_path,
                    "kind": "directory" if is_directory else "file",
                    "size": None if is_directory else child_stat.st_size,
                    "modified_ms": round(child_stat.st_mtime * 1000),
                    "editable": is_file
                    and child_stat.st_size <= self.config.max_edit_size_bytes,
                }
            )
        entries.sort(key=lambda item: (item["kind"] != "directory", item["name"].casefold()))
        return {
            "path": normalized,
            "entries": entries,
            "max_edit_size_bytes": self.config.max_edit_size_bytes,
            "max_upload_size_bytes": self.config.max_upload_size_bytes,
        }

    def read_text(self, raw_path: str) -> dict:
        normalized, target = self._resolve(raw_path, allow_root=False)
        if not target.exists():
            raise ManagedFileNotFound("File not found")
        if not target.is_file():
            raise FileConflict("Requested path is not a file")
        try:
            size = target.stat().st_size
            if size > self.config.max_edit_size_bytes:
                raise FileTooLarge(
                    f"File is too large to edit ({size} bytes; limit is "
                    f"{self.config.max_edit_size_bytes})"
                )
            content = target.read_bytes()
        except FileManagerError:
            raise
        except OSError as exc:
            raise self._translate_os_error(exc, "Could not read file") from exc
        if b"\x00" in content:
            raise FileNotEditable("Binary files cannot be opened in the text editor")
        try:
            text = content.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise FileNotEditable("File is not valid UTF-8 text") from exc
        return {
            "path": normalized,
            "content": text,
            "size": len(content),
            "version": _version(content),
        }

    def open_download(self, raw_path: str) -> ManagedDownload:
        normalized, target = self._resolve(raw_path, allow_root=False)
        file_descriptor = -1
        try:
            flags = os.O_RDONLY
            if hasattr(os, "O_NOFOLLOW"):
                flags |= os.O_NOFOLLOW
            file_descriptor = os.open(target, flags)
            opened_stat = os.fstat(file_descriptor)
            if not stat.S_ISREG(opened_stat.st_mode):
                raise FileConflict("Requested path is not a regular file")
            handle = os.fdopen(file_descriptor, "rb")
            file_descriptor = -1
        except FileManagerError:
            raise
        except PermissionError as exc:
            # Minecraft creates replacement level.dat files with mode 0600.
            # A narrowly scoped helper reads as their owner without changing modes.
            if self.root.parent != Path("/srv/minecraft") or not Path("/usr/local/sbin/read-minecraft-file").is_file():
                raise self._translate_os_error(exc, "Could not download file") from exc
            process = subprocess.Popen(
                ["sudo", "-n", "-u", "minecraft", "/usr/local/sbin/read-minecraft-file", self.root.name, normalized],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            )
            header = process.stdout.readline(32)
            if not header.endswith(b"\n") or not header.strip().isdigit():
                process.stdout.close()
                if process.poll() is None:
                    process.terminate()
                process.wait()
                raise FileAccessDenied("Could not download file: permission denied") from exc
            return ManagedDownload(normalized, PurePosixPath(normalized).name, int(header), process.stdout, process)
        except OSError as exc:
            raise self._translate_os_error(exc, "Could not download file") from exc
        finally:
            if file_descriptor >= 0:
                os.close(file_descriptor)
        return ManagedDownload(
            path=normalized,
            name=PurePosixPath(normalized).name,
            size=opened_stat.st_size,
            handle=handle,
        )

    def _is_managed_plugin(self, target: Path) -> bool:
        return (
            os.name == "posix"
            and self.root.parent == Path("/srv/minecraft")
            and target.is_relative_to(self.root / "plugins")
        )

    @staticmethod
    def _minecraft_group() -> int:
        import grp

        try:
            return grp.getgrnam("minecraft").gr_gid
        except KeyError as exc:
            raise FileAccessDenied("Missing Minecraft service group. Nothing installed.") from exc

    @staticmethod
    def _set_plugin_access(fd: int, gid: int, mode: int) -> None:
        os.fchown(fd, -1, gid)
        # On Linux chmod changes the ACL mask, not the owning group's entry.
        # Only normalize this newly created inode, never a live file or its parent.
        if hasattr(os, "removexattr"):
            try:
                os.removexattr(fd, "system.posix_acl_access")
            except OSError as exc:
                if exc.errno not in (errno.ENODATA, errno.ENOTSUP):
                    raise
        os.fchmod(fd, mode)
        info = os.fstat(fd)
        if info.st_gid != gid or stat.S_IMODE(info.st_mode) != mode:
            raise PermissionError("Incorrect plugin permissions")

    def _check_plugin_file(self, target: Path, staged: Path, fd: int) -> None:
        # The Manager user can read its own upload even if Paper cannot. Never
        # inherit a stale group from a previous upload or expose the file to others.
        gid = self._minecraft_group()
        mode = 0o640 if target.suffix.lower() == ".jar" else 0o660
        try:
            self._set_plugin_access(fd, gid, mode)
            info = os.fstat(fd)
            # Use the existing read-only, no-symlink helper. POSIX ACLs and
            # directory search permissions can defeat a mode-bit check.
            subprocess.run(
                [
                    "/usr/bin/sudo", "-n", "-u", "minecraft", "/usr/local/sbin/read-minecraft-file",
                    self.root.name, staged.relative_to(self.root).as_posix(),
                ],
                check=True, timeout=30, stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            if not os.path.samestat(info, staged.lstat()):
                raise PermissionError("Staged file changed during verification")
        except (OSError, subprocess.SubprocessError) as exc:
            raise FileAccessDenied(
                "Could not verify plugin access as minecraft. Original file unchanged. "
                "Check the agent's minecraft group, directory permissions and read helper."
            ) from exc

    def _atomic_write(self, target: Path, content: bytes, existing_stat: os.stat_result | None) -> None:
        file_descriptor = -1
        temporary_path: Path | None = None
        try:
            file_descriptor, raw_temporary_path = tempfile.mkstemp(
                prefix=".mc-manager-", dir=target.parent
            )
            temporary_path = Path(raw_temporary_path)
            plugin = self._is_managed_plugin(target)
            if not plugin:
                mode = (
                    stat.S_IMODE(existing_stat.st_mode) | stat.S_IRGRP | stat.S_IWGRP
                    if existing_stat
                    else 0o660
                )
                if hasattr(os, "fchmod"):
                    os.fchmod(file_descriptor, mode)
                else:
                    os.chmod(temporary_path, mode)
                if hasattr(os, "fchown"):
                    desired_uid = existing_stat.st_uid if existing_stat is not None else -1
                    desired_gid = (
                        existing_stat.st_gid
                        if existing_stat is not None
                        else target.parent.stat().st_gid
                    )
                    try:
                        os.fchown(file_descriptor, desired_uid, desired_gid)
                    except PermissionError:
                        try:
                            # A non-root manager can still select a group it belongs to.
                            os.fchown(file_descriptor, -1, desired_gid)
                        except PermissionError:
                            # Set-group-ID server directories remain the final fallback.
                            pass
            with os.fdopen(file_descriptor, "wb") as handle:
                file_descriptor = -1
                handle.write(content)
                handle.flush()
                if plugin:
                    self._check_plugin_file(target, temporary_path, handle.fileno())
                os.fsync(handle.fileno())
            os.replace(temporary_path, target)
            temporary_path = None
        finally:
            if file_descriptor >= 0:
                os.close(file_descriptor)
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)

    def write_text(
        self,
        raw_path: str,
        text: str,
        expected_version: str | None,
    ) -> dict:
        normalized, target = self._resolve(raw_path, allow_root=False)
        content = text.encode("utf-8")
        if len(content) > self.config.max_edit_size_bytes:
            raise FileTooLarge(
                f"File is too large to save ({len(content)} bytes; limit is "
                f"{self.config.max_edit_size_bytes})"
            )
        if not target.parent.is_dir():
            raise ManagedFileNotFound("Parent directory not found")

        existing_stat: os.stat_result | None = None
        try:
            if target.exists():
                if not target.is_file():
                    raise FileConflict("Requested path is not a file")
                existing_stat = target.stat()
                current = target.read_bytes()
                if expected_version is None:
                    raise FileConflict("File already exists; reopen it before saving")
                if not isinstance(expected_version, str) or not expected_version:
                    raise FileConflict("A valid file version is required")
                if not hashlib.sha256(current).hexdigest() == expected_version:
                    raise FileConflict(
                        "File changed on disk; reopen it before saving your changes"
                    )
            elif expected_version is not None:
                raise FileConflict("File no longer exists; refresh the directory")
            self._atomic_write(target, content, existing_stat)
        except FileManagerError:
            raise
        except OSError as exc:
            raise self._translate_os_error(exc, "Could not save file") from exc
        return {
            "path": normalized,
            "size": len(content),
            "version": _version(content),
        }

    def create_directory(self, raw_path: str) -> dict:
        normalized, target = self._resolve(raw_path, allow_root=False)
        if not target.parent.is_dir():
            raise ManagedFileNotFound("Parent directory not found")
        try:
            if self._is_managed_plugin(target):
                gid = self._minecraft_group()
                target.mkdir(mode=0o700)
                try:
                    fd = os.open(target, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                    try:
                        self._set_plugin_access(fd, gid, 0o2770)
                    finally:
                        os.close(fd)
                except OSError:
                    target.rmdir()
                    raise
            else:
                target.mkdir(mode=0o2770)
                os.chmod(target, 0o2770)
                if hasattr(os, "chown"):
                    try:
                        os.chown(target, -1, target.parent.stat().st_gid)
                    except PermissionError:
                        pass
        except FileExistsError as exc:
            raise FileConflict("A file or directory already exists at that path") from exc
        except OSError as exc:
            raise self._translate_os_error(exc, "Could not create directory") from exc
        return {"path": normalized, "created": True}

    def delete(self, raw_path: str) -> dict:
        normalized = self.normalize_path(raw_path, allow_root=False)
        lexical_target = self.root / normalized
        resolved_target = lexical_target.resolve(strict=False)
        try:
            resolved_target.relative_to(self.root)
        except ValueError as exc:
            raise InvalidFilePath(
                "File path must stay inside the configured server root"
            ) from exc
        if lexical_target.is_symlink():
            raise FileAccessDenied("Symbolic links cannot be deleted from the dashboard")
        try:
            if not lexical_target.exists():
                raise ManagedFileNotFound("File or directory not found")
            if lexical_target.is_dir():
                lexical_target.rmdir()
                kind = "directory"
            elif lexical_target.is_file():
                lexical_target.unlink()
                kind = "file"
            else:
                raise FileAccessDenied("Only regular files and empty directories can be deleted")
        except FileManagerError:
            raise
        except OSError as exc:
            if exc.errno in {errno.ENOTEMPTY, errno.EEXIST}:
                raise FileConflict("Directory is not empty") from exc
            raise self._translate_os_error(exc, "Could not delete path") from exc
        return {"path": normalized, "kind": kind, "deleted": True}

    def upload(self, raw_path: str, content: bytes, *, overwrite: bool) -> dict:
        normalized, target = self._resolve(raw_path, allow_root=False)
        if len(content) > self.config.max_upload_size_bytes:
            raise FileTooLarge(
                f"Upload is too large ({len(content)} bytes; limit is "
                f"{self.config.max_upload_size_bytes})"
            )
        if not target.parent.is_dir():
            raise ManagedFileNotFound("Parent directory not found")

        existing_stat: os.stat_result | None = None
        try:
            if target.exists():
                if not target.is_file():
                    raise FileConflict("A directory already exists at that path")
                if not overwrite:
                    raise FileConflict("File already exists; confirm overwrite to replace it")
                existing_stat = target.stat()
            self._atomic_write(target, content, existing_stat)
        except FileManagerError:
            raise
        except OSError as exc:
            raise self._translate_os_error(exc, "Could not upload file") from exc
        return {
            "path": normalized,
            "size": len(content),
            "version": _version(content),
        }
