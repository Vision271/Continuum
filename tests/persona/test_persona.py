from pathlib import Path
from tests.workspace import make_workspace
import unittest

from pa.core.paths import WorkspaceLayout
from pa.persona.assets import read_asset, validate_draft


LOCKED = "<!-- PA:LOCKED:START -->\r\nKeep this.\r\n<!-- PA:LOCKED:END -->"


class PersonaTests(unittest.TestCase):
    def setUp(self):
        folder = make_workspace(prefix="persona-")
        self.addCleanup(folder.cleanup)
        root = Path(folder.name).resolve()
        self.layout = WorkspaceLayout(root / "workspace")
        self.target = self.layout.persona_dir / "style.md"
        self.target.parent.mkdir(parents=True)

    def test_asset_bytes_and_locked_blocks(self):
        self.target.write_bytes(b"x" * 32768)
        self.assertEqual(len(read_asset(self.layout, self.target)), 32768)
        self.target.write_bytes(b"x" * 32769)
        with self.assertRaisesRegex(ValueError, "32,768"):
            read_asset(self.layout, self.target)
        self.target.write_bytes(b"\xff")
        with self.assertRaises(UnicodeDecodeError):
            read_asset(self.layout, self.target)
        validate_draft((LOCKED + "\nEdited outside.").encode(), LOCKED.encode())
        for draft in (LOCKED.replace("Keep this.", "Altered."), LOCKED.replace("\r\n", "\n"),
                      LOCKED.replace("PA:LOCKED:END", "PA:LOCKED:START"), "Removed"):
            with self.assertRaises(ValueError):
                validate_draft(draft.encode(), LOCKED.encode())
