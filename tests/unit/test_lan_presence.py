import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from hermes_compute.network import lan_presence as lan


class Announcement(unittest.TestCase):
    def test_publisher_targets_only_one_explicit_interface_and_releases_record(self):
        self.assertTrue(hasattr(lan, "publish"), "missing Linux announcement")
        group = Mock()
        group.GetState.return_value = 2
        with patch.object(lan.socket, "gethostname", return_value="lab-build"), \
                patch.object(lan.socket, "if_nametoindex", return_value=7), \
                patch.object(lan.time, "sleep", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                lan.publish(group, "eth0")
            group.AddService.assert_called_once_with(7, 0, 0, "HC1-linux-lab-build", lan.SERVICE,
                                                      "local", "", 22, [])
            group.Commit.assert_called_once()
            group.Free.assert_called_once()

    def test_publisher_refuses_implicit_scope_or_invalid_name(self):
        self.assertTrue(hasattr(lan, "publish"))
        group = Mock()
        for name in ("", "*", "lo", "--all", "eth0/../"):
            with self.assertRaises(ValueError):
                lan.publish(group, name)
        with patch.object(lan.socket, "gethostname", return_value="bad/name"), \
                patch.object(lan.socket, "if_nametoindex", return_value=7), self.assertRaises(ValueError):
            lan.publish(group, "eth0")
        group.AddService.assert_not_called()
