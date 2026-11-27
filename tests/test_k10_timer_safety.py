import ast
from pathlib import Path
import unittest


MODULE = (
    Path(__file__).parents[1]
    / "ports/esp32/modules/k10_base/_k10_base.py"
)


class K10TimerSafetyTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tree = ast.parse(MODULE.read_text(encoding="utf-8"))
        timer_class = next(
            node
            for node in tree.body
            if isinstance(node, ast.ClassDef) and node.name == "_k10_timer"
        )
        cls.methods = {
            node.name: node
            for node in timer_class.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }

    def test_hardware_timer_only_schedules_soft_work(self):
        callback = self.methods["timer_callback"]
        called_names = {
            node.func.id
            for node in ast.walk(callback)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
        }
        self.assertIn("schedule", called_names)
        self.assertNotIn("dfrobot_global_extio_timer_handler", called_names)

    def test_i2c_polling_runs_in_separate_soft_callback(self):
        soft_callback = self.methods["_scheduled_callback"]
        called_names = {
            node.func.id
            for node in ast.walk(soft_callback)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
        }
        self.assertIn("dfrobot_global_extio_timer_handler", called_names)

    def test_temperature_measurement_is_non_blocking(self):
        soft_callback = self.methods["_scheduled_callback"]
        called_attributes = {
            node.func.attr
            for node in ast.walk(soft_callback)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
        }
        self.assertIn("start_measurement", called_attributes)
        self.assertIn("finish_measurement", called_attributes)
        self.assertNotIn("sleep", called_attributes)

    def test_temperature_state_is_initialized(self):
        initializer = self.methods["__init__"]
        assigned_attributes = {
            node.attr
            for node in ast.walk(initializer)
            if isinstance(node, ast.Attribute)
            and isinstance(node.ctx, ast.Store)
        }
        self.assertIn("_temp_measure_pending", assigned_attributes)
        self.assertIn("_temp_measure_started_ms", assigned_attributes)


if __name__ == "__main__":
    unittest.main()
