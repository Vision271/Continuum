"""Per-test PA workspaces. Callers use with or register cleanup immediately."""
from pathlib import Path
from tempfile import TemporaryDirectory


def make_workspace(*, prefix="pa-"):
    parent = Path(__file__).resolve().parent / ".work"
    parent.mkdir(exist_ok=True)
    return TemporaryDirectory(dir=parent, prefix=prefix)
