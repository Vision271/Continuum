"""The example is usable offline without inheriting an identity."""

from pathlib import Path
import shutil
import unittest

from pa.context.situation import guidance_steps
from pa.core.paths import WorkspaceLayout
from pa.core.profile import load_profile
from pa.persona.assets import PROMPT_ASSETS
from tests.workspace import make_workspace


class WorkspaceExampleTests(unittest.TestCase):
    def test_blank_identity_and_functional_guidance(self):
        template = Path(__file__).resolve().parents[1] / 'workspace-example'
        with make_workspace() as tmp:
            ws = Path(tmp) / 'example'
            shutil.copytree(template, ws)
            pa = ws / 'pa'
            self.assertFalse((pa / 'profile.json').exists())
            (pa / 'profile.json.example').rename(pa / 'profile.json')
            load_profile(ws)
            for key, (path, limit, _) in PROMPT_ASSETS.items():
                with self.subTest(key=key):
                    data = (pa / path).read_bytes()
                    if key.startswith('guidance/'):
                        self.assertTrue(data.decode('utf-8').strip())
                        self.assertLessEqual(len(data), limit)
                    else:
                        self.assertEqual(data, b'')
            for event in ('handoff', 'flush', 'wake', 'wake_tick'):
                self.assertTrue(guidance_steps(WorkspaceLayout(ws), event), event)
            for folder in (pa / 'memory', pa / 'runtime', ws / 'work'):
                self.assertEqual(list(folder.iterdir()), [folder / '.gitkeep'])
