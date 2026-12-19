import unittest
from unittest.mock import patch
from xml.etree.ElementTree import Element

from scripts import smoke_ui


class SmokeTapTest(unittest.TestCase):
    @patch.object(smoke_ui.time, 'sleep')
    @patch.object(smoke_ui, 'run')
    @patch.object(smoke_ui, 'stable')
    def test_scroll_switch_above_bottom_navigation(self, stable, run, sleep):
        covered = Element('node', bounds='[44,2190][1036,2300]')
        visible = Element('node', bounds='[44,1590][1036,1700]')
        stable.side_effect = [covered, visible]
        smoke_ui.tap('后台提醒', bottom=2167)
        self.assertEqual([c.args[2] for c in run.call_args_list], ['swipe', 'tap'])
        run.assert_called_with('shell', 'input', 'tap', '540', '1645')

    @patch.object(smoke_ui.time, 'sleep')
    @patch.object(smoke_ui, 'run')
    @patch.object(smoke_ui, 'stable')
    def test_scroll_before_single_save_tap(self, stable, run, sleep):
        covered = Element('node', bounds='[543,2067][1036,1520]')
        visible = Element('node', bounds='[543,1300][1036,1420]')
        stable.side_effect = [covered, visible]
        self.assertIs(smoke_ui.tap('保存并连接'), visible)
        self.assertEqual([c.args[2] for c in run.call_args_list], ['swipe', 'tap'])
        run.assert_called_with('shell', 'input', 'tap', '789', '1360')

    @patch.object(smoke_ui, 'on_screen', return_value='')
    @patch.object(smoke_ui.time, 'sleep')
    @patch.object(smoke_ui, 'run')
    @patch.object(smoke_ui, 'stable')
    def test_never_tap_invisible_button(self, stable, run, sleep, on_screen):
        stable.return_value = Element('node', bounds='[543,2067][1036,1520]')
        with self.assertRaisesRegex(AssertionError, '保存并连接'):
            smoke_ui.tap('保存并连接')
        self.assertFalse(any(c.args[2] == 'tap' for c in run.call_args_list))
