"""Attach, detach, and verify a PA workspace for DeepSeek Harness (dsh)."""

import json
import os
from pathlib import Path
import subprocess

from pa.core.paths import WorkspaceLayout, contained
from pa.core.profile import load_profile
from pa.core.protocols import HarnessAdapter
from pa.harnesses.ownership import claim_workspace, host_marker_path, read_host_marker, write_json_atomic

BUNDLE_NAME = "@local/pa-dsh-bundle"
BUNDLE_DIR = Path(__file__).resolve().with_name("bundle")


def default_dsh_home() -> Path:
    env = os.environ.get("DSH_HOME")
    return Path(env) if env else Path.home() / ".dsh"


def default_profile_dir(profile: str = "desktop") -> Path:
    return default_dsh_home() / "profiles" / profile


def _pnpm_command() -> list[str] | None:
    runtime = default_dsh_home() / "dsh-runtimes" / "dsh-primary-runtime" / "dependencies"
    node_exe = runtime / "node" / "bin" / ("node.exe" if os.name == "nt" else "node")
    pnpm_cjs = runtime / "pnpm" / "bin" / "pnpm.cjs"
    if node_exe.is_file() and pnpm_cjs.is_file():
        return [str(node_exe), str(pnpm_cjs)]
    pnpm_cmd = runtime / "pnpm" / "bin" / ("pnpm.cmd" if os.name == "nt" else "pnpm")
    if pnpm_cmd.is_file():
        return [str(pnpm_cmd)]
    return None


def _legacy_plugins(workspace: Path) -> list[Path]:
    plugins_dir = workspace / ".agents" / "plugins"
    if not plugins_dir.is_dir():
        return []
    return sorted(p for p in plugins_dir.iterdir() if p.is_dir() and p.name.startswith("pa-memory-"))


def _install_bundle_in_profile(profile_dir: Path, bundle_dir: Path, *, run_pnpm: bool = True) -> Path:
    pkg_path = profile_dir / "package.json"
    if not pkg_path.is_file():
        raise ValueError(f"DSH profile package.json not found: {pkg_path}")
    pkg = json.loads(pkg_path.read_text(encoding="utf-8"))
    deps = pkg.setdefault("dependencies", {})
    link_spec = f"link:{bundle_dir.resolve().as_posix()}"
    bundles = pkg.setdefault("dsh", {}).setdefault("profile", {}).setdefault("bundles", [])
    changed = False
    if deps.get(BUNDLE_NAME) != link_spec:
        deps[BUNDLE_NAME] = link_spec
        changed = True
    if BUNDLE_NAME not in bundles:
        bundles.append(BUNDLE_NAME)
        changed = True
    if changed:
        write_json_atomic(pkg_path, pkg)

    linked = profile_dir / "node_modules" / "@local" / "pa-dsh-bundle"
    if run_pnpm and (changed or not linked.exists()):
        cmd = _pnpm_command()
        if cmd is None:
            raise ValueError("DSH bundled pnpm not found; run DSH Desktop once or install the bundle via Plugins UI")
        result = subprocess.run(
            [*cmd, "install", "--ignore-scripts", "--prefer-offline"],
            cwd=profile_dir,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip()
            raise RuntimeError(f"pnpm install failed in {profile_dir}: {detail}")
    return linked


class DshHarness(HarnessAdapter):
    name = "dsh"

    def __init__(self, *, profile_dir: Path | None = None, run_pnpm: bool = True) -> None:
        self.profile_dir = profile_dir
        self.run_pnpm = run_pnpm

    def _profile_dir(self) -> Path:
        return (self.profile_dir or default_profile_dir()).resolve()

    def attach(self, workspace: Path, *, takeover: bool = False) -> Path:
        workspace = workspace.resolve(strict=True)
        layout = WorkspaceLayout(workspace)
        legacy_plugins = _legacy_plugins(workspace)
        current_host = read_host_marker(layout)
        if (legacy_plugins or (current_host and current_host != self.name)) and not takeover:
            if legacy_plugins:
                raise ValueError(
                    "workspace has a residual plugin directory under .agents/plugins/; "
                    "remove it or pass --takeover to clear single-slot runtime state"
                )
            raise ValueError(f"workspace is already attached to {current_host}; pass --takeover to switch hosts")

        profile = load_profile(workspace)
        if profile.memory_enabled:
            root = profile.layout.memory_dir
            contained(root, root / profile.memory_namespace).mkdir(parents=True, exist_ok=True)
        linked = _install_bundle_in_profile(self._profile_dir(), BUNDLE_DIR, run_pnpm=self.run_pnpm)
        if not linked.is_dir():
            raise ValueError(f"{BUNDLE_NAME} is not linked in {linked}")
        claim_workspace(layout, self.name, takeover=takeover)
        return linked

    def detach(self, workspace: Path) -> None:
        workspace = workspace.resolve(strict=True)
        layout = WorkspaceLayout(workspace)
        marker = host_marker_path(layout)
        if marker.is_file() and read_host_marker(layout) == self.name:
            marker.unlink()

    def verify(self, workspace: Path) -> None:
        workspace = workspace.resolve(strict=True)
        layout = WorkspaceLayout(workspace)
        if read_host_marker(layout) != self.name:
            raise ValueError("workspace is not attached to dsh (missing or mismatched pa/runtime/host.json)")
        if _legacy_plugins(workspace):
            raise ValueError("residual plugin directory found under .agents/plugins/")
        profile_dir = self._profile_dir()
        pkg_path = profile_dir / "package.json"
        if not pkg_path.is_file():
            raise ValueError(f"DSH profile package.json missing: {pkg_path}")
        pkg = json.loads(pkg_path.read_text(encoding="utf-8"))
        bundles = pkg.get("dsh", {}).get("profile", {}).get("bundles", [])
        if BUNDLE_NAME not in bundles:
            raise ValueError(f"{BUNDLE_NAME} is not enabled in {pkg_path}")
        linked = profile_dir / "node_modules" / "@local" / "pa-dsh-bundle"
        if not linked.exists():
            raise ValueError(f"{BUNDLE_NAME} is not linked in {linked}")
