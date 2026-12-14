import unittest

from progress_chart import render_line_chart


class ProgressChartTests(unittest.TestCase):
    def test_render_returns_png_bytes_for_enough_points(self):
        buf = render_line_chart([("2026-03-01", 90.0), ("2026-03-02", 89.5), ("2026-03-03", 89.0)], "Peso", "kg")
        self.assertIsNotNone(buf)
        data = buf.getvalue()
        self.assertTrue(data.startswith(b"\x89PNG"))

    def test_render_none_for_insufficient_points(self):
        self.assertIsNone(render_line_chart([("2026-03-01", 90.0)], "Peso", "kg"))


if __name__ == "__main__":
    unittest.main()
