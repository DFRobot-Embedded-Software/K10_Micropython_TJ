import ast
from pathlib import Path
import unittest


MODULE = (
    Path(__file__).parents[1]
    / "ports/esp32/modules/k10_base/_k10_base.py"
)


class CameraPreviewPathTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tree = ast.parse(MODULE.read_text(encoding="utf-8"))
        screen_class = next(
            node
            for node in tree.body
            if isinstance(node, ast.ClassDef) and node.name == "Screen"
        )
        cls.methods = {
            node.name: node
            for node in screen_class.body
            if isinstance(node, ast.FunctionDef)
        }

    def test_show_camera_img_copy_defaults_to_true(self):
        method = self.methods["show_camera_img"]
        argument_names = [argument.arg for argument in method.args.args]
        self.assertIn("copy", argument_names)
        copy_index = argument_names.index("copy")
        first_default_index = len(argument_names) - len(method.args.defaults)
        default = method.args.defaults[copy_index - first_default_index]
        self.assertIsInstance(default, ast.Constant)
        self.assertIs(default.value, True)

    def test_preview_uses_no_copy_path(self):
        method = self.methods["_camera_preview_tick"]
        calls = [
            node
            for node in ast.walk(method)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "show_camera_img"
        ]
        self.assertEqual(len(calls), 1)
        copy_keyword = next(
            keyword for keyword in calls[0].keywords if keyword.arg == "copy"
        )
        self.assertIsInstance(copy_keyword.value, ast.Constant)
        self.assertIs(copy_keyword.value.value, False)

    def test_preview_timer_targets_fifteen_fps(self):
        method = self.methods["show_camera"]
        timer_call = next(
            node
            for node in ast.walk(method)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "timer_create"
        )
        self.assertIsInstance(timer_call.args[1], ast.Constant)
        self.assertEqual(timer_call.args[1].value, 33)


if __name__ == "__main__":
    unittest.main()
