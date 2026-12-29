import hashlib
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib/cros-container"))
import container_mgr
import files
import mapped


class TestMappedContainer(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.root = self.base / "state/rootfs"
        self.root.parent.mkdir()
        config = patch.multiple(mapped, ROOT=self.root, LIB=self.base, RUNTIME=self.base / "run",
                                ROOT_UID=os.getuid(), SHARED=self.base / "shared")
        config.start()
        self.addCleanup(config.stop)
        self.manager = mapped.MappedContainerManager()

    def test_device_policy_is_opt_in(self):
        self.assertEqual(mapped.mapped_devices(), ("", []))
        config = self.base / "mapped-devices.json"
        config.write_text(json.dumps({"render_node": "renderD130", "groups": [201, 200]}))
        self.assertEqual(mapped.mapped_devices(), ("renderD130", [200, 201]))
        for spec in ([], {"render_node": "../card0"}, {"render_node": "card0"}, {"groups": [0]},
                     {"groups": [True]}, {"groups": [2, 2]}, {"groups": [1000]}, {"gid": 4}):
            config.write_text(json.dumps(spec))
            with self.subTest(spec=spec), self.assertRaises(ValueError):
                mapped.mapped_devices()

    def test_only_requested_groups_are_shared(self):
        for shared in ([], [1, 2, 999], [101, 205]):
            args = mapped.namespace_maps(shared)
            for kind in ("users", "groups"):
                actual = []
                for entry in args:
                    if entry.startswith(f"--map-{kind}="):
                        start, host, size = map(int, entry.split("=")[1].split(":"))
                        self.assertEqual(start, len(actual))
                        self.assertGreater(size, 0)
                        actual.extend(range(host, host + size))
                direct = (shared if kind == "groups" else []) + [1000]
                self.assertEqual(actual, [i if i in direct else i + mapped.ROOT_UID for i in range(65536)])

    def populate(self):
        (self.root / "etc").mkdir(parents=True)
        (self.root / "etc/passwd").write_text("root:x:0:0:root:/root:/bin/bash\n")
        (self.root / "usr/bin").mkdir(parents=True)
        for name in mapped.PROGRAMS:
            (self.root / "usr/bin" / name).touch()
        (self.root / ".cros-mapped").touch()

    def test_only_complete_mapped_install_counts(self):
        self.populate()
        self.assertTrue(self.manager.is_installed())
        for name in (".cros-mapped", "usr/bin/python3", "usr/bin/dbus-daemon", "usr/bin/sudo"):
            path = self.root / name
            path.unlink()
            self.assertFalse(self.manager.is_installed())
            path.touch()
        self.root.rename(self.base / "other")
        self.root.symlink_to(self.base / "other")
        self.assertFalse(self.manager.is_installed())

    def test_incomplete_rootfs_not_overwritten(self):
        self.root.mkdir()
        data = self.root / "keep"
        data.write_text("user data")
        with self.assertRaisesRegex(RuntimeError, "manual recovery"):
            self.manager.bootstrap_rootfs()
        self.assertEqual(data.read_text(), "user data")

    def test_invalid_archive_does_not_publish(self):
        (self.base / "mapped.conf").write_text(hashlib.sha256(b"expected").hexdigest())
        (self.base / "debian13-arm64.tar.zst").write_bytes(b"not the seed")
        with patch("mapped.shutil.disk_usage") as usage, patch("mapped.run") as execute:
            usage.return_value.free = 2 * 1024**3
            with self.assertRaisesRegex(RuntimeError, "checksum"):
                self.manager.bootstrap_rootfs()
            usage.return_value.free = 512 * 1024**2
            with self.assertRaisesRegex(RuntimeError, "free space"):
                self.manager.bootstrap_rootfs()
            execute.assert_not_called()
        self.assertFalse(self.root.exists())

    def test_stop_does_not_install_or_restart(self):
        cli = Path(__file__).resolve().parents[1] / "bin/cros-container-bootstrap"
        with patch.object(sys, "path", sys.path.copy()), patch.object(sys, "argv", [str(cli), "--stop"]), \
                patch.object(container_mgr, "make_manager") as make_manager:
            manager = make_manager.return_value
            manager.is_installed.return_value = False
            runpy.run_path(str(cli), run_name="__main__")
            manager.stop.assert_called_once_with()
            manager.bootstrap_rootfs.assert_not_called()
            manager.start.assert_not_called()

    def test_existing_uid_and_reserved_names(self):
        self.populate()
        for name in ("root", "", "tester:dev", "123", "a b", "a\nb", "-root", "a" * 33):
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.manager.ensure_user(name)
        self.assertEqual(self.manager.ensure_user("test_user-01"), "test_user-01")
        with (self.root / "etc/passwd").open("a") as passwd:
            passwd.write("original:x:1000:1000::/home/original:/bin/bash\n")
        self.assertEqual(self.manager.ensure_user("new"), "original")
        self.assertEqual(self.manager.ensure_user("123"), "original")
        self.assertEqual(mapped.MappedContainerManager().username, "original")

    def test_dns_stub_link_not_followed(self):
        self.populate()
        stub = self.base / "stub-resolv.conf"
        stub.write_bytes(b"original")
        target = self.root / "etc/resolv.conf"
        target.symlink_to(stub)
        container_mgr.update_resolver(self.root)
        self.assertFalse(target.is_symlink())
        self.assertEqual(stub.read_bytes(), b"original")
        self.assertTrue(target.is_file())

    def test_resolver_changes_keep_the_mounted_inode(self):
        mapped.RUNTIME.mkdir()
        host = self.base / "host-resolver"
        target = mapped.RUNTIME / "resolv.conf"
        with patch.object(mapped, "Path", return_value=host):
            self.manager.refresh_resolver()
            self.assertEqual(target.read_bytes(), b"")
            with target.open("rb") as mounted:
                for server in ("192.0.2.10", "192.0.2.20", None):
                    if server:
                        host.write_text(f"nameserver {server}\n")
                    else:
                        host.unlink()
                    self.manager.refresh_resolver()
                    mounted.seek(0)
                    self.assertEqual(mounted.read(), host.read_bytes() if server else b"")

    def test_reject_symlinks_and_special_files(self):
        directory = self.base / "Demo"
        directory.mkdir()
        sample = directory / "a file"
        sample.write_text("value")
        link = self.base / "link"
        link.symlink_to(directory)
        for target in (link, link / sample.name, Path("/dev/null"), self.base / "../unrelated"):
            with self.subTest(target=target), self.assertRaises((OSError, ValueError)):
                with files.pinned(target):
                    self.fail("unexpected file type")
        with files.pinned(sample) as descriptor:
            sample.rename(directory / "new name")
            self.assertEqual(os.fstat(descriptor).st_ino, (directory / "new name").stat().st_ino)

    def test_share_validation(self):
        for path in ("../folder", "a//b", "a/.", "foo/../bar", "/root", "abc\0def", "name/"):
            self.assertFalse(files.valid_path(path))
        self.assertTrue(files.valid_path("MyFiles/内容/ok.txt"))
        self.manager.shares[mapped.SHARED / "MyFiles/Documents"] = (self.base, False)
        with patch.object(self.manager, "is_running", return_value=True):
            for target in ("MyFiles", "MyFiles/Documents", "MyFiles/Documents/secret"):
                with self.assertRaisesRegex(ValueError, "Overlapping"):
                    self.manager.share_host_path(self.base, target, writable=True)

    def test_desktop_cache_and_retry_after_timeout(self):
        directory = self.root / "usr/share/applications"
        directory.mkdir(parents=True)
        timeout = subprocess.TimeoutExpired("desktop.py", mapped.DESKTOP_TIMEOUT)
        with patch.object(self.manager, "_command", return_value=["desktop.py"]), \
                patch("mapped.subprocess.check_output", side_effect=[b"[]", timeout, b'[{"name":"test"}]']) as scan:
            self.assertEqual(self.manager.scan_desktop_apps(), [])
            self.assertEqual(self.manager.scan_desktop_apps(), [])
            self.assertEqual(scan.call_count, 1)
            (directory / "test.desktop").touch()
            with self.assertRaises(subprocess.TimeoutExpired):
                self.manager.scan_desktop_apps()
            self.assertEqual(self.manager.scan_desktop_apps(), [{"name": "test"}])
            self.assertEqual(self.manager.find_icon_png(""), b"")
            self.assertEqual(scan.call_count, 3)


if __name__ == "__main__":
    unittest.main()
