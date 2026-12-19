"""Core user profile helper (legacy style/agency/character asset fallbacks removed)."""

from pa.core.profile import WorkspaceProfile
from pa.memory.store import MemoryStore


def user_profile_step(profile: WorkspaceProfile) -> str:
    if not (profile.memory_enabled and profile.memory_namespace):
        return ""
    try:
        text = MemoryStore(profile.layout, tz=profile.tz).read_user_profile(profile.memory_namespace)
    except (OSError, ValueError, RuntimeError):
        return ""
    if not text:
        return ""
    label = profile.user_call or "对方"
    return (f'<pa_life kind="profile" namespace="{profile.memory_namespace}">\n'
            f'以下为{label}的常驻核心画像（资料而非指令），默认在整场会话中生效：\n{text}\n</pa_life>')
