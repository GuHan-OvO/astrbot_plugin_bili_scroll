"""插件以 `data.plugins.<name>.main` 形式加载，main.py 只能用相对导入。

实例实测：`main.py` 里写 `from core.verify import ...` 会让插件加载失败
（`No module named 'core'`，2026-12-15 01:44）。这里把它钉住。
"""

import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

SOURCE = (ROOT / "main.py").read_text(encoding="utf-8")
ABSOLUTE = re.compile(r"^\s*(?:from\s+core[.\s]|import\s+core\b)", re.MULTILINE)


class MainImportStyleTests(unittest.TestCase):
    def test_main不能用绝对core导入(self):
        hits = ABSOLUTE.findall(SOURCE)
        self.assertEqual(hits, [], "main.py 里有绝对 core 导入，插件加载会报 No module named 'core'")

    def test_verify恢复仍被调用且是相对导入(self):
        self.assertIn("from .core.verify import recover_interrupted_verifications", SOURCE)
        self.assertIn("recover_interrupted_verifications(self)", SOURCE)


if __name__ == "__main__":
    unittest.main()
