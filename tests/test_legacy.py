"""Exercise legacy installs without a live ChromeOS session or mounts."""
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

LIB = Path(__file__).resolve().parents[1] / "lib/cros-container"
sys.path.insert(0, str(LIB))
import container_mgr
import mapped


class LegacyInstall(unittest.TestCase):
    def test_existing_bash_guest_without_mapped_helpers(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "bin").mkdir()
            with patch.object(container_mgr, "ROOT_SRC", directory):
                manager = container_mgr.make_manager()
                self.assertIs(type(manager), container_mgr.ContainerManager)
                self.assertFalse(manager.is_installed())
                (root / "bin/bash").touch()
                self.assertTrue(manager.is_installed())
                self.assertFalse(mapped.ready(root))

    def test_use_public_fallback_for_empty_invalid_and_stub_only_resolvers(self):
        for config in (b"", b"search my.lan\n# nameserver 10.0.0.1\n",
                       b"nameserver 127.0.0.53\nnameserver ::1\n",
                       b"nameserver ::ffff:127.0.0.1", b"nameserver bad",
                       b"nameserver 0.0.0.0", b"nameserver ::"):
            with self.subTest(config=config):
                self.assertEqual(container_mgr.resolver_config(config),
                                 b"nameserver 223.5.5.5\nnameserver 114.114.114.114\nnameserver 1.1.1.1\n")

    def test_preserve_host_resolver(self):
        for server in (b"10.20.30.1", b"2001:db8::123"):
            config = b"search lan\nnameserver 127.0.0.53\nnameserver\t" + server + b" # VPN\n"
            self.assertEqual(container_mgr.resolver_config(config), config)
