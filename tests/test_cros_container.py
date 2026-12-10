import os
import sys
import tempfile
import unittest

LIB_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "lib",
    "cros-container",
)
sys.path.insert(0, LIB_DIR)

import container_mgr  # noqa: E402
import pb  # noqa: E402


class TestProtobufHelper(unittest.TestCase):
    def test_roundtrip_fields(self):
        msg = (
            pb.f_varint(1, 42)
            + pb.f_bytes(2, "debian13")
            + pb.f_bool_always(3, False)
            + pb.f_fixed32(4, 0x64735C02)
            + pb.f_bytes(5, "app-a")
            + pb.f_bytes(5, "app-b")
        )
        decoded = pb.decode_fields(msg)
        self.assertEqual(pb.get_int(decoded, 1), 42)
        self.assertEqual(pb.get_str(decoded, 2), "debian13")
        self.assertEqual(pb.get_int(decoded, 3), 0)
        self.assertEqual(pb.get_strs(decoded, 5), ["app-a", "app-b"])


class TestContainerManagerPortability(unittest.TestCase):
    def test_detect_host_groups(self):
        mgr = container_mgr.ContainerManager()
        grps = mgr._detect_host_groups().split(",")
        self.assertEqual(grps[0], "1000")
        self.assertTrue(all(g.isdigit() for g in grps))

    def test_detect_vulkan_icds_prefers_64bit(self):
        mgr = container_mgr.ContainerManager()
        with tempfile.TemporaryDirectory() as td:
            local_icd = os.path.join(td, "usr/local/share/vulkan/icd.d")
            sys_icd = os.path.join(td, "usr/share/vulkan/icd.d")
            os.makedirs(local_icd)
            os.makedirs(sys_icd)
            for path in (
                os.path.join(local_icd, "panfrost_icd.aarch64.json"),
                os.path.join(local_icd, "freedreno_icd.armv7.json"),
                os.path.join(sys_icd, "lvp_icd.aarch64.json"),
            ):
                with open(path, "w", encoding="utf-8") as f:
                    f.write("{}")

            icds = mgr._detect_vulkan_icds(td)
            self.assertEqual(
                icds,
                [
                    "/usr/local/share/vulkan/icd.d/panfrost_icd.aarch64.json",
                    "/usr/share/vulkan/icd.d/lvp_icd.aarch64.json",
                ],
            )

    def test_scan_desktop_apps_and_icon(self):
        mgr = container_mgr.ContainerManager()
        orig_mnt = container_mgr.ROOT_MNT
        try:
            with tempfile.TemporaryDirectory() as td:
                container_mgr.ROOT_MNT = td
                app_dir = os.path.join(td, "usr/share/applications")
                icon_dir = os.path.join(td, "usr/share/icons/hicolor/128x128/apps")
                os.makedirs(app_dir)
                os.makedirs(icon_dir)
                with open(os.path.join(app_dir, "demo.desktop"), "w", encoding="utf-8") as f:
                    f.write(
                        "[Desktop Entry]\n"
                        "Type=Application\n"
                        "Name=Demo App\n"
                        "Exec=/usr/bin/demo %U\n"
                        "Icon=demo\n"
                        "Categories=Utility;\n"
                    )
                with open(os.path.join(icon_dir, "demo.png"), "wb") as f:
                    f.write(b"\x89PNG\r\n\x1a\n")

                apps = mgr.scan_desktop_apps()
                self.assertEqual(len(apps), 1)
                self.assertEqual(apps[0]["desktop_file_id"], "demo")
                self.assertEqual(mgr.find_icon_png("demo"), b"\x89PNG\r\n\x1a\n")
        finally:
            container_mgr.ROOT_MNT = orig_mnt

    def test_install_guest_helpers_copies_xwayland_run(self):
        with tempfile.TemporaryDirectory() as td:
            container_mgr.ContainerManager._install_guest_helpers(td)
            installed = os.path.join(td, "usr/local/bin/xwayland-run")
            self.assertTrue(os.path.isfile(installed))
            self.assertTrue(os.access(installed, os.X_OK))


if __name__ == "__main__":
    unittest.main()
