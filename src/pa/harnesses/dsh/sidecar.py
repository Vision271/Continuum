"""Long-lived stdio JSON-lines sidecar for DeepSeek Harness (dsh)."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from datetime import datetime
import json
from pathlib import Path
import sys
import threading
import time
from typing import Any
import uuid

from pa.context import handoff, recall, situation
from pa.context.activity import DEFAULT_CHAT_ACTIVITY_ID, ActivityStore, validate_activity_id
from pa.context.runs import DEFAULT_LIST_LIMIT as DEFAULT_RUN_LIST_LIMIT, RunStore
from pa.context.schedule import ScheduleStore
from pa.core.paths import WorkspaceLayout, contained
from pa.core.profile import WorkspaceProfile, load_profile, now_in
from pa.harnesses import mcp_server
from pa.memory.store import retrieval_store
from pa.harnesses.ownership import write_json_atomic
from pa.memory import maintenance as memory_maintenance
from pa.persona import assets as persona_assets

_WEEKDAYS = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")
_RECALL_DEADLINE = 1.5


def format_time_tag(tz) -> str:
    current = now_in(tz)
    minutes = int(current.utcoffset().total_seconds() / 60)
    hours, remainder = divmod(abs(minutes), 60)
    offset = f"UTC{'-' if minutes < 0 else '+'}{hours:02d}:{remainder:02d}"
    return f"<pa_time>{current:%Y-%m-%d %H:%M} ({offset}, {_WEEKDAYS[current.weekday()]})</pa_time>"


def _dispatch_tool(profile: WorkspaceProfile, name: str, args: dict) -> dict:
    if name == "memory_list":
        if set(args) - {"limit", "cursor", "include_superseded", "side"}:
            raise ValueError("unsupported arguments for memory_list")
        return memory_maintenance.list_entries(
            profile,
            limit=args.get("limit", 20),
            cursor=args.get("cursor"),
            include_superseded=args.get("include_superseded", False),
            side=args.get("side", "all"),
        )
    if name == "memory_get":
        if set(args) - {"ids", "max_chars", "char_offset"} or "ids" not in args:
            raise ValueError("unsupported or missing arguments for memory_get")
        return memory_maintenance.get_entries(
            profile,
            args["ids"],
            max_chars=args.get("max_chars", 16_000),
            char_offset=args.get("char_offset", 0),
        )
    if name == "memory_snapshot":
        if set(args) - {"label"}:
            raise ValueError("unsupported arguments for memory_snapshot")
        return memory_maintenance.create_snapshot(profile, label=args.get("label", ""))
    if name == "memory_search":
        side = args.get("side", "all")
        return mcp_server.search(profile, args["query"]) if side == "all" else mcp_server.search(profile, args["query"], side=side)
    if name == "memory_add":
        return mcp_server.add(
            profile, args["title"], args["content"], args.get("type"), args.get("decay_policy"),
            occurred_at=args.get("occurred_at"), entities=args.get("entities"),
            side=args.get("side", "person"), profile_id=args.get("profile_id") or "default",
        )
    if name == "memory_update":
        return mcp_server.update(
            profile, args["target_id"], args["replacement_content"],
            reason=args.get("reason", ""), action=args.get("action", "update"),
        )
    if name == "memory_delete":
        return mcp_server.delete(profile, args["target_id"], reason=args.get("reason", ""))
    if name == "memory_profile_get":
        return mcp_server.profile_get(profile, profile_id=args.get("profile_id") or "default")
    if name == "memory_profile_set":
        return mcp_server.profile_set(
            profile, args["content"], reason=args.get("reason", ""),
            profile_id=args.get("profile_id") or "default",
        )
    if name == "memory_daily_search":
        return mcp_server.daily_search(profile, query=args.get("query", ""), days=args.get("days"))
    if name == "self_get":
        return mcp_server.self_get(profile)
    if name == "self_set":
        return mcp_server.self_set(profile, args["content"], reason=args.get("reason", ""))
    raise ValueError(f"unknown PA tool: {name}")


class SidecarServer:
    """Multiplexed stdio JSON-lines server for one PA workspace."""

    def __init__(self, workspace: Path, *, stdin=None, stdout=None) -> None:
        self.workspace = workspace.resolve(strict=True)
        self.layout = WorkspaceLayout(self.workspace)
        self._activities = ActivityStore(self.layout)
        self._schedules = ScheduleStore(self.layout)
        self._runs = RunStore(self.layout)
        if stdin is None and hasattr(sys.stdin, "reconfigure"):
            sys.stdin.reconfigure(encoding="utf-8", errors="replace")
        if stdout is None and hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8")
        self._in = stdin or sys.stdin
        self._out = stdout or sys.stdout
        self._write_lock = threading.Lock()
        self._lease_lock = threading.Lock()
        self._executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="pa-dsh")

    def _send(self, payload: dict) -> None:
        line = json.dumps(payload, ensure_ascii=False) + "\n"
        with self._write_lock:
            self._out.write(line)
            self._out.flush()

    def _log(self, message: str) -> None:
        with suppress(OSError, ValueError):
            self.layout.runtime_dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().isoformat(timespec="seconds")
            with self.layout.worker_log_path.open("a", encoding="utf-8") as handle:
                handle.write(f"[{stamp}] [dsh] {message}\n")

    def _lease_path(self) -> Path:
        return contained(self.layout.runtime_dir, self.layout.runtime_dir / "dsh-sessions.json")

    def _load_lease_state(self) -> dict:
        path = self._lease_path()
        data: dict[str, Any] = {"active": None, "lease_id": None, "sessions": {}}
        if path.is_file():
            with suppress(OSError, ValueError):
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    data["active"] = loaded.get("active")
                    data["lease_id"] = loaded.get("lease_id")
                    if isinstance(loaded.get("sessions"), dict):
                        data["sessions"] = dict(loaded["sessions"])
        return data

    def _update_lease(self, session_id: str, *, legacy: bool = False) -> dict:
        with self._lease_lock:
            path = self._lease_path()
            data = self._load_lease_state()
            sessions = data["sessions"]
            if not legacy and session_id in sessions:
                if data.get("active") != session_id:
                    data["active"] = session_id
                    sessions[session_id] = time.time()
                    write_json_atomic(path, data)
                return {"ok": True, "claimed": False, "previous_session_id": None}
            prev = data.get("active")
            if not legacy and prev == session_id:
                return {"ok": True, "claimed": False, "previous_session_id": None}
            sessions[session_id] = time.time()
            # Keep lease map bounded to 64 recent sessions while never evicting the active session.
            protected = {data.get("active"), session_id} - {None}
            if len(sessions) > 64:
                removable = sorted(((k, ts) for k, ts in sessions.items() if k not in protected), key=lambda kv: kv[1])
                for k, _ in removable[:max(0, len(sessions) - 64)]:
                    sessions.pop(k, None)
            verify_legacy = not data.get("lease_id")
            data["active"] = session_id
            # A pre-upgrade bridge may start a fresh sidecar before Desktop restarts.
            # Keep its unversioned slot isolated; v2 will verify this predecessor.
            data["lease_id"] = None if legacy else uuid.uuid4().hex
            write_json_atomic(path, data)
            return {
                "ok": True,
                "claimed": True,
                "lease_id": data["lease_id"],
                "verify_legacy": verify_legacy,
                "previous_session_id": prev if isinstance(prev, str) and prev != session_id else None,
            }

    def _context_activity_id(self, params: dict) -> str | None:
        """An explicit target wins. Unbound roam/router sessions have no private scope."""
        if params.get("activity_id"):
            return validate_activity_id(str(params["activity_id"]))
        sid = str(params.get("session_id") or "").strip()
        cls = params.get("activity_class")
        if sid:
            bound = self._find_activity_for_session(sid)
            if bound is not None and cls in (None, bound.activity_class):
                return bound.id
            if cls in (None, "chat"):
                return DEFAULT_CHAT_ACTIVITY_ID
        return None

    def handle_zone_a(self, params: dict | None = None) -> dict:
        profile = load_profile(self.workspace)
        params = params or {}
        resolved_aid = self._context_activity_id(params)
        bound = self._activities.get(resolved_aid) if resolved_aid else None
        activity_class = bound.activity_class if bound else situation.validate_activity_class(
            str(params.get("activity_class") or "chat")
        )
        profile_ids = list(bound.profile_ids) if bound and bound.profile_ids else None
        manifest: list[dict] = []
        layer = params.get("layer", "combined")
        if layer not in ("combined", "stable", "materials"):
            raise ValueError("unknown context layer")
        if layer == "materials":
            from pa.context.resources import resource_catalog_step
            from pa.context.artifacts import artifacts_step
            modules = {
                "anchors": situation.life_anchor_step(profile, manifest=manifest),
                **dict(situation.counterpart_blocks(profile, activity_class, profile_ids or ["default"], manifest)),
                "recent": situation.recent_activity_step(profile, manifest=manifest),
                "alerts": situation.schedule_alerts_step(profile, manifest=manifest),
                "resources": resource_catalog_step(self.layout, activity_class, manifest=manifest),
                "artifacts": artifacts_step(self.layout, activity_id=resolved_aid, tz=profile.tz, manifest=manifest),
            }
            return {"modules": modules, "manifest": manifest, "activity_class": activity_class,
                    "activity_id": resolved_aid, "namespace": profile.memory_namespace or ""}
        if layer == "stable":
            parts = [*situation.self_steps(profile, manifest=manifest),
                     *situation.situation_steps(profile, activity_class, fixed_only=True, manifest=manifest)]
        else:
            parts = list(situation.assemble_layers(profile, activity_class, profile_ids=profile_ids, manifest=manifest))
        rules_path = Path(__file__).resolve().parents[1] / "templates" / "rules" / "AGENTS.md"
        if rules_path.is_file():
            rules_text = rules_path.read_text(encoding="utf-8").strip()
            if rules_text:
                parts.append(situation.record(manifest, "protocol", f'<pa_interface kind="protocol">\n{rules_text}\n</pa_interface>'))
            else:
                situation.record(manifest, "protocol")
        else:
            situation.record(manifest, "protocol", status="missing")
        prefs = situation.interface_preferences_step(self.layout, manifest=manifest)
        if prefs:
            parts.append(prefs)
        if layer == "combined":
            from pa.context.resources import resource_catalog_step
            catalog = resource_catalog_step(self.layout, activity_class, manifest=manifest)
            if catalog:
                parts.append(catalog)
            from pa.context.artifacts import artifacts_step
            arts = artifacts_step(self.layout, activity_id=resolved_aid, tz=profile.tz, manifest=manifest)
            if arts:
                parts.append(arts)
        elif any(row["status"] in ("error", "budget") or
                 (row["name"] == "protocol" and row["status"] != "included") for row in manifest):
            raise ValueError("required prompt assembly failed")
        return {
            "text": "\n\n".join(parts),
            "manifest": manifest,
            "activity_class": activity_class,
            "activity_id": resolved_aid,
            "memory_enabled": profile.memory_enabled,
            "namespace": profile.memory_namespace or "",
        }

    def _find_activity_for_session(self, session_id: str | None):
        if not session_id:
            return None
        for item in self._activities.list():
            if item.session_id == session_id:
                return item
        return None

    def _resolve_activity(self, session_id: str | None):
        found = self._find_activity_for_session(session_id)
        if found is not None:
            return found
        return self._activities.ensure_default_chat()

    def handle_session_start(self, params: dict) -> dict:
        sid = str(params["session_id"])
        res = self._update_lease(sid, legacy=params.get("routing_version") is None)
        activity = None
        has_situation = False
        with suppress(OSError, ValueError, KeyError):
            current = self._find_activity_for_session(sid)
            if current is not None:
                activity = current
            else:
                target = self._resolve_activity(res.get("previous_session_id"))
                if res.get("claimed"):
                    activity = self._activities.bind_session(target.id, sid)
                else:
                    activity = target
            res["activity_id"] = activity.id
            res["activity_class"] = activity.activity_class
            profile = load_profile(self.workspace)
            if profile.memory_enabled and profile.memory_namespace:
                has_situation = bool(self._activities.peek_situation(activity.id, profile.memory_namespace))
        res["has_manual_slot"] = self.layout.handoff_slot_path.exists() or has_situation
        with suppress(OSError, ValueError):
            res["handoff_auto"] = bool(load_profile(self.workspace).handoff.auto)
        return res

    def _touch_active_session(self, session_id: str) -> None:
        """Refresh active pointer when the user resumes an already-known main session."""
        with self._lease_lock, suppress(OSError, ValueError):
            path = self._lease_path()
            if not path.is_file():
                return
            data = self._load_lease_state()
            sessions = data["sessions"]
            if session_id not in sessions or data.get("active") == session_id:
                return
            data["active"] = session_id
            sessions[session_id] = time.time()
            write_json_atomic(path, data)

    def handle_pre_step(self, params: dict) -> dict:
        sid = str(params["session_id"])
        step = int(params.get("step", 1))
        query = str(params.get("query", ""))
        is_first = bool(params.get("is_first_step", False))
        is_user_turn = bool(params.get("is_user_turn", False))
        if is_user_turn and not is_first:
            self._touch_active_session(sid)
        profile = load_profile(self.workspace)
        blocks: list[str] = []
        handoff_consumed = False

        late = not is_first and bool(params.get("late_handoff") and params.get("inline_handoff"))
        handoff_status = "na"
        handoff_source = "handoff"
        late_token = None
        if (is_first or late) and profile.memory_enabled and profile.memory_namespace:
            handoff_status = "error"
            with self._lease_lock, suppress(OSError, ValueError, RuntimeError):
                data = self._load_lease_state()
                token = params.get("lease_id")
                legacy = is_first and "lease_id" not in params and not data.get("lease_id")
                if data.get("active") != sid or not (legacy or (token and data.get("lease_id") == token)):
                    handoff_status = "filtered"
                else:
                    # Fence retries as well as late results from superseded sessions.
                    if not legacy:
                        data["lease_id"] = uuid.uuid4().hex
                        write_json_atomic(self._lease_path(), data)
                    # Late delivery must never consume a newer manual handoff.
                    body, prev_active, handoff_class = None, None, "chat"
                    if not late:
                        bound = self._find_activity_for_session(sid)
                        if bound is not None:
                            handoff_source = "handoff.activity"
                            body, prev_active = self._activities.consume_situation(
                                bound.id, profile.memory_namespace
                            )
                            handoff_class = bound.activity_class
                        if not body:
                            handoff_source = "handoff.workspace"
                            body, prev_active = handoff.consume_with_time(
                                self.layout, profile.memory_namespace
                            )
                            handoff_class = "chat"
                    if body:
                        blocks.append(handoff.format_handoff(
                            body, previous_active=prev_active, tz=profile.tz, activity_class=handoff_class
                        ))
                        handoff_consumed = True
                    elif params.get("inline_handoff"):
                        handoff_source = "handoff.inline"
                        blocks.append(params["inline_handoff"])
                        handoff_consumed = True
                    elif is_first and not legacy and params.get("await_inline"):
                        # Return only the rotated capability, bound to this active claim.
                        late_token = data["lease_id"]
                    handoff_status = "included" if handoff_consumed else "empty"

        manifest = [{"name": handoff_source, "status": handoff_status, "chars": len(blocks[0]) if blocks else 0}]
        if step == 1 and profile.timezone:
            blocks.append(format_time_tag(profile.tz))
            manifest.append({"name": "time", "status": "included", "chars": len(blocks[-1])})
        else:
            manifest.append({"name": "time", "status": "na", "chars": 0})

        recall_status = "na"
        if profile.recall_enabled and query.strip():
            fragment = ""
            completed = False

            def _run_recall() -> None:
                nonlocal fragment, completed
                with suppress(Exception):
                    store = retrieval_store(
                        profile,
                        min_score=profile.recall.min_score,
                        min_cosine=profile.recall.min_cosine,
                    )
                    fragment = recall.recall(profile, sid, step, query, store=store)
                    completed = True

            t = threading.Thread(target=_run_recall, daemon=True)
            t.start()
            t.join(timeout=_RECALL_DEADLINE)
            if t.is_alive():
                recall_status = "timeout"
            elif fragment:
                blocks.append(fragment)
                recall_status = "included"
            else:
                recall_status = "empty" if completed else "error"

        manifest.append({"name": "recall", "status": recall_status,
                         "chars": len(blocks[-1]) if recall_status == "included" else 0})
        return {"blocks": blocks, "handoff_consumed": handoff_consumed, "late_token": late_token,
                "manifest": manifest}

    def handle_tool_call(self, params: dict) -> dict:
        profile = load_profile(self.workspace)
        return _dispatch_tool(profile, str(params["name"]), dict(params.get("arguments") or {}))

    def _log_guidance_failures(self, kind: str, manifest: list[dict]) -> None:
        for row in manifest:
            if row.get("status") in ("error", "budget"):
                self._log(f"guidance_{row['status']} kind={kind} asset={row.get('name', '')}")

    def handle_handoff_instruction(self, params: dict) -> dict:
        mode = str(params.get("mode") or "handoff")
        if mode not in ("handoff", "flush"):
            raise ValueError(f"unsupported handoff mode: {mode}")
        profile = load_profile(self.workspace)
        if not (profile.memory_enabled and profile.memory_namespace):
            raise ValueError("memory is not enabled in workspace profile")
        manifest: list[dict] = []
        prompt = (
            handoff.in_session_flush_prompt(self.layout, manifest=manifest)
            if mode == "flush"
            else handoff.in_session_prompt(self.layout, manifest=manifest)
        )
        self._log_guidance_failures(mode, manifest)
        return {
            "prompt": prompt,
            "mode": mode,
            "namespace": profile.memory_namespace,
            "guidance_manifest": manifest,
        }

    def handle_guidance_render(self, params: dict) -> dict:
        kind = str((params or {}).get("kind") or "").strip()
        manifest: list[dict] = []
        blocks = list(situation.guidance_steps(self.layout, kind, manifest=manifest))
        self._log_guidance_failures(kind, manifest)
        return {"kind": kind, "blocks": blocks, "text": "\n\n".join(blocks), "manifest": manifest}

    def handle_prompt_assets_list(self, _params: dict | None = None) -> dict:
        return {"assets": persona_assets.list_prompt_assets(self.layout)}

    def handle_prompt_assets_get(self, params: dict) -> dict:
        key = str((params or {}).get("key") or "").strip()
        canonical = persona_assets.normalize_prompt_asset_key(key)
        rel, max_bytes, desc = persona_assets.PROMPT_ASSETS[canonical]
        path = contained(self.layout.pa_dir, self.layout.pa_dir / rel)
        exists = path.is_file()
        content = ""
        status = "missing"
        error = ""
        if exists:
            try:
                content = persona_assets.read_prompt_asset(self.layout, canonical, strict=True)
                status = "included" if content else "empty"
            except persona_assets.AssetTooLarge as exc:
                status = "budget"
                error = str(exc)
            except (OSError, ValueError, RuntimeError) as exc:
                status = "error"
                error = str(exc)
        result = {
            "key": canonical,
            "path": f"pa/{rel}",
            "exists": exists,
            "status": status,
            "content": content,
            "max_bytes": max_bytes,
            "description": desc,
        }
        if error:
            result["error"] = error
        return result

    def handle_prompt_assets_set(self, params: dict) -> dict:
        key = str((params or {}).get("key") or "").strip()
        content = params.get("content") if isinstance(params, dict) else None
        if not isinstance(content, str):
            raise ValueError("content must be a string")
        canonical = persona_assets.normalize_prompt_asset_key(key)
        rel, _before, after = persona_assets.write_prompt_asset(self.layout, canonical, content)
        return {
            "ok": True,
            "key": canonical,
            "path": rel,
            "bytes": len(after.encode("utf-8")),
        }

    def _counterpart_store(self) -> tuple:
        from pa.context.counterpart import CounterpartSituationStore
        profile = load_profile(self.workspace)
        if not (profile.memory_enabled and profile.memory_namespace):
            raise ValueError("memory is not enabled in workspace profile")
        return profile, CounterpartSituationStore(self.layout, profile.memory_namespace, tz=profile.tz)

    def handle_counterpart_situation_list(self, params: dict | None = None) -> dict:
        params = params or {}
        _profile, store = self._counterpart_store()
        pid = str(params.get("profile_id") or "default").strip()
        include_archived = bool(params.get("include_archived", False))
        return {
            "profile_id": pid,
            "items": store.list(pid, include_archived=include_archived),
        }

    def handle_counterpart_situation_upsert(self, params: dict) -> dict:
        _profile, store = self._counterpart_store()
        pid = str(params.get("profile_id") or "default").strip()
        item = store.upsert(
            pid,
            topic=str(params.get("topic") or ""),
            summary=str(params.get("summary") or ""),
            confirmed_at=params.get("confirmed_at"),
            confirm=bool(params.get("confirm", False)),
        )
        return {"ok": True, "profile_id": pid, "item": item}

    def handle_counterpart_situation_archive(self, params: dict) -> dict:
        _profile, store = self._counterpart_store()
        pid = str(params.get("profile_id") or "default").strip()
        item = store.archive(pid, topic=str(params.get("topic") or ""))
        return {"ok": True, "profile_id": pid, "item": item}

    def _anchors_path(self) -> tuple[str, Path]:
        from pa.memory.markdown import validate_namespace
        profile = load_profile(self.workspace)
        if not (profile.memory_enabled and profile.memory_namespace):
            raise ValueError("memory is not enabled in workspace profile")
        ns = profile.memory_namespace
        validate_namespace(ns)
        return ns, contained(self.layout.memory_dir, self.layout.memory_dir / ns / "anchors.md")

    def handle_anchors_get(self, _params: dict | None = None) -> dict:
        ns, path = self._anchors_path()
        exists = path.is_file()
        content = ""
        status = "missing"
        error = ""
        omitted = 0
        if exists:
            try:
                with path.open("rb") as stream:
                    raw = stream.read(situation._MAX_ANCHOR_FILE_BYTES + 1)
                if len(raw) > situation._MAX_ANCHOR_FILE_BYTES:
                    status = "budget"
                    error = f"anchors.md exceeds {situation._MAX_ANCHOR_FILE_BYTES} bytes"
                else:
                    content = raw.decode("utf-8-sig").strip()
                    if not content:
                        status = "empty"
                    else:
                        entries = situation._split_anchor_entries(content)
                        kept, omitted = situation._pack_anchor_entries(entries, situation._MAX_ANCHOR_BYTES)
                        status = "included" if kept else "budget"
            except (OSError, ValueError, RuntimeError) as exc:
                status = "error"
                error = str(exc)
        result = {
            "namespace": ns,
            "path": f"pa/memory/{ns}/anchors.md",
            "exists": exists,
            "status": status,
            "content": content,
            "max_bytes": situation._MAX_ANCHOR_BYTES,
            "max_file_bytes": situation._MAX_ANCHOR_FILE_BYTES,
            "omitted_entries": omitted,
        }
        if error:
            result["error"] = error
        return result

    def handle_anchors_set(self, params: dict) -> dict:
        from pa.memory.store import _atomic_write
        content = params.get("content") if isinstance(params, dict) else None
        if not isinstance(content, str) or "\x00" in content or handoff._INJECTION.search(content):
            raise ValueError("invalid anchors content")
        ns, path = self._anchors_path()
        normalized = content.replace("\r\n", "\n").replace("\r", "\n").strip()
        payload = (normalized + "\n") if normalized else ""
        if len(payload.encode("utf-8")) > situation._MAX_ANCHOR_FILE_BYTES:
            raise ValueError(f"anchors.md exceeds {situation._MAX_ANCHOR_FILE_BYTES} bytes")
        path.parent.mkdir(parents=True, exist_ok=True)
        original = path.read_bytes() if path.is_file() else b""
        _atomic_write(path, payload, original=original)
        entries = situation._split_anchor_entries(normalized) if normalized else []
        kept, omitted = situation._pack_anchor_entries(entries, situation._MAX_ANCHOR_BYTES)
        return {
            "ok": True,
            "namespace": ns,
            "path": f"pa/memory/{ns}/anchors.md",
            "bytes": len(payload.encode("utf-8")),
            "total_entries": len(entries),
            "included_entries": len(kept),
            "omitted_entries": omitted,
        }

    def handle_resource_catalog_list(self, params: dict | None = None) -> dict:
        from pa.context.resources import ResourceCatalogStore
        params = params or {}
        cls = params.get("activity_class")
        store = ResourceCatalogStore(self.layout)
        return {"items": store.list(activity_class=str(cls).strip() if cls else None)}

    def handle_resource_catalog_upsert(self, params: dict) -> dict:
        from pa.context.resources import ResourceCatalogStore
        store = ResourceCatalogStore(self.layout)
        entry = store.upsert(
            path=str(params.get("path") or ""),
            purpose=str(params.get("purpose") or ""),
            classes=params.get("classes"),
        )
        return {"ok": True, "item": entry}

    def handle_resource_catalog_remove(self, params: dict) -> dict:
        from pa.context.resources import ResourceCatalogStore
        store = ResourceCatalogStore(self.layout)
        removed = store.remove(path=str(params.get("path") or ""))
        return {"ok": True, "removed": removed}

    def handle_artifact_record(self, params: dict) -> dict:
        from pa.context.artifacts import ArtifactIndexStore
        profile = load_profile(self.workspace)
        aid = self._context_activity_id(params)
        store = ArtifactIndexStore(self.layout, tz=profile.tz)
        entry = store.record(
            path=str(params.get("path") or ""),
            activity_id=aid,
            visibility=str(params.get("visibility") or "private"),
        )
        return {"ok": True, "item": entry}

    def handle_artifact_list(self, params: dict | None = None) -> dict:
        from pa.context.artifacts import ArtifactIndexStore
        params = params or {}
        profile = load_profile(self.workspace)
        aid = self._context_activity_id(params)
        store = ArtifactIndexStore(self.layout, tz=profile.tz)
        shown, omitted = store.query_visible(activity_id=aid)
        return {"items": shown, "omitted": omitted}

    def handle_router_context(self, _params: dict | None = None) -> dict:
        profile = load_profile(self.workspace)
        ns = profile.memory_namespace if (profile.memory_enabled and profile.memory_namespace) else ""
        self._activities.ensure_default_chat()
        entries = []
        lines = []
        for item in self._activities.list():
            if item.status == "ended" or item.activity_class == "chat":
                continue
            has_sit = bool(ns and self._activities.peek_situation(item.id, ns))
            row = {**item.to_dict(), "has_situation": has_sit}
            entries.append(row)
            label = item.title or item.id
            lines.append(f"- {item.id} [{item.activity_class}/{item.status}] {label} (situation={'有' if has_sit else '无'})")
        block = (
            "<pa_router_context>\n"
            "当前可进入的活动列表（可进入已有 autonomous 活动，或进入 roam）：\n"
            + ("\n".join(lines) if lines else "（暂无可进入的自主活动）")
            + "\n</pa_router_context>"
        )
        return {
            "activities": entries,
            "identity_block": situation.identity_step("router"),
            "block": block,
        }

    def handle_activity_enter(self, params: dict) -> dict:
        sid = str(params["session_id"]).strip()
        if not sid:
            raise ValueError("session_id must be a non-empty string")
        mode = str(params.get("mode") or "activity")
        profile = load_profile(self.workspace)
        if mode == "roam":
            for item in self._activities.list():
                if item.session_id == sid:
                    next_status = "paused" if item.status == "active" else item.status
                    self._activities.set_status(item.id, next_status, session_id=None)
            blocks = [
                situation.identity_step("autonomous", entry_mode="roam"),
                *situation.situation_steps(
                    profile,
                    "autonomous",
                    include_roam=True,
                ),
            ]
            return {
                "mode": "roam",
                "activity": None,
                "handoff_consumed": False,
                "situation_blocks": blocks,
            }
        if mode != "activity":
            raise ValueError(f"unsupported activity enter mode: {mode!r}")
        aid = validate_activity_id(str(params["activity_id"]))
        bound = self._activities.bind_session(aid, sid)
        handoff_text = ""
        consumed = False
        if profile.memory_enabled and profile.memory_namespace:
            body, previous_active = self._activities.consume_situation(aid, profile.memory_namespace)
            if body:
                handoff_text = handoff.format_handoff(
                    body, previous_active=previous_active, tz=profile.tz, activity_class=bound.activity_class
                )
                consumed = True
        identity_block = situation.identity_step(
            bound.activity_class,
            activity_id=bound.id,
            title=bound.title,
            entry_mode="activity",
        )
        blocks = [
            identity_block,
            *situation.situation_steps(
                profile, bound.activity_class, profile_ids=bound.profile_ids or None, handoff_text=handoff_text
            ),
        ]
        return {
            "mode": "activity",
            "activity": bound.to_dict(),
            "handoff_consumed": consumed,
            "identity_block": identity_block,
            "handoff_block": handoff_text,
            "situation_blocks": blocks,
        }

    def handle_activity_promote_roam(self, params: dict) -> dict:
        profile = load_profile(self.workspace)
        if not (profile.memory_enabled and profile.memory_namespace):
            raise ValueError("memory is not enabled in workspace profile")
        title = str(params.get("title", "")).strip()
        body = str(params.get("body", "")).strip()
        if not title or not body:
            raise ValueError("title and body are required to promote roam")
        activity = self._activities.promote_roam(
            title,
            profile.memory_namespace,
            body,
            activity_id=params.get("activity_id"),
            previous_active=now_in(profile.tz),
        )
        sid = params.get("session_id")
        if isinstance(sid, str) and sid.strip():
            activity = self._activities.bind_session(activity.id, sid.strip())
        path = self._activities.situation_slot_path(activity.id)
        return {"activity": activity.to_dict(), "path": str(path)}

    def handle_activity_get(self, params: dict) -> dict:
        aid = validate_activity_id(str(params["activity_id"]))
        item = self._activities.get(aid)
        if item is None:
            return {"activity": None, "dynamic_blocks": []}
        profile = load_profile(self.workspace)
        dynamic_blocks = [
            block for block in (
                situation.recent_activity_step(profile),
                situation.schedule_alerts_step(profile),
            )
            if block
        ]
        return {"activity": item.to_dict(), "dynamic_blocks": dynamic_blocks}

    def handle_activity_list(self, params: dict) -> dict:
        items = self._activities.list(
            activity_class=params.get("activity_class"),
            status=params.get("status"),
        )
        ns = ""
        with suppress(OSError, ValueError):
            profile = load_profile(self.workspace)
            if profile.memory_enabled and profile.memory_namespace:
                ns = profile.memory_namespace
        rows = []
        for item in items:
            row = item.to_dict()
            row["has_situation"] = bool(ns and self._activities.peek_situation(item.id, ns))
            rows.append(row)
        return {"activities": rows}

    def handle_activity_create(self, params: dict) -> dict:
        item = self._activities.create(
            str(params["activity_class"]),
            title=str(params.get("title", "")),
            activity_id=params.get("activity_id"),
            profile_ids=params.get("profile_ids"),
            spin=bool(params.get("spin", False)),
            status=str(params.get("status", "paused")),
        )
        return {"activity": item.to_dict()}

    def handle_activity_update(self, params: dict) -> dict:
        kwargs: dict[str, Any] = {}
        if "title" in params:
            kwargs["title"] = params["title"]
        if "status" in params:
            kwargs["status"] = params["status"]
        if "profile_ids" in params:
            kwargs["profile_ids"] = params["profile_ids"]
        item = self._activities.update(str(params["activity_id"]), **kwargs)
        return {"activity": item.to_dict()}

    def handle_activity_bind(self, params: dict) -> dict:
        item = self._activities.bind_session(str(params["activity_id"]), str(params["session_id"]))
        return {"activity": item.to_dict()}

    def handle_activity_set_status(self, params: dict) -> dict:
        kwargs: dict[str, Any] = {}
        if "title" in params:
            kwargs["title"] = str(params["title"])
        if "session_id" in params:
            kwargs["session_id"] = params["session_id"]
        item = self._activities.set_status(str(params["activity_id"]), str(params["status"]), **kwargs)
        return {"activity": item.to_dict()}

    def handle_schedule_create(self, params: dict) -> dict:
        profile = load_profile(self.workspace)
        entry = self._schedules.create(
            str(params["kind"]),
            schedule_id=params.get("schedule_id"),
            when=params.get("when"),
            interval_minutes=params.get("interval_minutes"),
            target_activity_id=params.get("target_activity_id"),
            note=str(params.get("note", "")),
            max_rounds=params.get("max_rounds"),
            max_duration_minutes=params.get("max_duration_minutes"),
            force_new_session=bool(params.get("force_new_session", False)),
            reasoning_effort=params.get("reasoning_effort"),
            tz=profile.tz,
        )
        return {"schedule": entry.to_dict()}

    def handle_schedule_update(self, params: dict) -> dict:
        profile = load_profile(self.workspace)
        kwargs: dict = {"tz": profile.tz}
        for key in (
            "when",
            "interval_minutes",
            "target_activity_id",
            "note",
            "max_rounds",
            "max_duration_minutes",
            "force_new_session",
            "reasoning_effort",
        ):
            if key in params:
                kwargs[key] = params[key]
        entry = self._schedules.update(str(params["schedule_id"]), **kwargs)
        return {"schedule": entry.to_dict()}

    def handle_schedule_list(self, params: dict) -> dict:
        items = self._schedules.list(
            status=params.get("status"),
            activity_id=params.get("activity_id") or None,
            schedule_id=params.get("schedule_id") or None,
            include_inactive=bool(params.get("include_inactive", False)),
        )
        return {"schedules": [item.to_dict() for item in items]}

    def handle_schedule_get(self, params: dict) -> dict:
        entry = self._schedules.get(str(params["schedule_id"]))
        return {"schedule": entry.to_dict() if entry else None}

    def handle_schedule_pause(self, params: dict) -> dict:
        entry = self._schedules.pause(str(params["schedule_id"]))
        return {"schedule": entry.to_dict()}

    def handle_schedule_resume(self, params: dict) -> dict:
        profile = load_profile(self.workspace)
        entry = self._schedules.resume(str(params["schedule_id"]), tz=profile.tz)
        return {"schedule": entry.to_dict()}

    def handle_schedule_cancel(self, params: dict) -> dict:
        removed = self._schedules.cancel(str(params["schedule_id"]))
        return {"cancelled": removed, "schedule_id": str(params["schedule_id"])}

    def handle_schedule_claim_due(self, _params: dict | None = None) -> dict:
        profile = load_profile(self.workspace)
        items = self._schedules.claim_due(tz=profile.tz)
        return {"due": [item.to_dict() for item in items]}

    def handle_schedule_report_outcome(self, params: dict) -> dict:
        profile = load_profile(self.workspace)
        entry = self._schedules.report_outcome(
            str(params["schedule_id"]),
            ok=bool(params.get("ok", False)),
            error=str(params.get("error") or ""),
            tz=profile.tz,
        )
        return {"schedule": entry.to_dict()}

    def handle_run_create(self, params: dict) -> dict:
        entry = self._runs.create(
            run_id=params.get("run_id") or None,
            status=str(params.get("status") or "running"),
            entry_mode=str(params.get("entry_mode") or "router"),
            schedule_id=params.get("schedule_id") or None,
            schedule_kind=params.get("schedule_kind") or None,
            activity_id=params.get("activity_id") or None,
            session_id=params.get("session_id") or None,
            max_rounds=int(params.get("max_rounds") or 5),
            max_runtime_seconds=int(params.get("max_runtime_seconds") or 900),
            force_new_session=bool(params.get("force_new_session", False)),
            reasoning_effort=params.get("reasoning_effort") or None,
            note=str(params.get("note") or ""),
        )
        return {"run": entry.to_dict()}

    def handle_run_enqueue(self, params: dict) -> dict:
        entry, coalesced = self._runs.enqueue(
            schedule_id=params.get("schedule_id") or None,
            schedule_kind=str(params.get("schedule_kind") or "once"),
            activity_id=str(params["activity_id"]),
            max_rounds=int(params.get("max_rounds") or 5),
            max_runtime_seconds=int(params.get("max_runtime_seconds") or 900),
            force_new_session=bool(params.get("force_new_session", False)),
            reasoning_effort=params.get("reasoning_effort") or None,
            note=str(params.get("note") or ""),
        )
        return {"run": entry.to_dict(), "coalesced": coalesced}

    def handle_run_update(self, params: dict) -> dict:
        kwargs: dict = {}
        for key in (
            "status",
            "activity_id",
            "session_id",
            "rounds_used",
            "hops",
            "stop_reason",
            "brief",
            "error",
        ):
            if key in params:
                kwargs[key] = params[key]
        entry = self._runs.update(str(params["run_id"]), **kwargs)
        return {"run": entry.to_dict()}

    def handle_run_claim_next(self, params: dict) -> dict:
        entry = self._runs.claim_next_queued(str(params["activity_id"]))
        return {"run": entry.to_dict() if entry else None}

    def handle_run_recover_stale(self, params: dict) -> dict:
        active_ids = params.get("active_run_ids")
        keep = {str(x) for x in active_ids} if isinstance(active_ids, list) else set()
        recovered = self._runs.recover_stale(active_run_ids=keep)
        return {"recovered": recovered}

    def handle_run_list(self, params: dict) -> dict:
        runs, total = self._runs.list(
            activity_id=params.get("activity_id") or None,
            schedule_id=params.get("schedule_id") or None,
            status=params.get("status") or None,
            limit=int(params.get("limit") or DEFAULT_RUN_LIST_LIMIT),
            offset=int(params.get("offset") or 0),
        )
        return {"runs": runs, "total": total}

    def handle_run_get(self, params: dict) -> dict:
        entry = self._runs.get(str(params["run_id"]))
        return {"run": entry}

    def handle_activity_situation_publish(self, params: dict) -> dict:
        profile = load_profile(self.workspace)
        if not (profile.memory_enabled and profile.memory_namespace):
            raise ValueError("memory is not enabled in workspace profile")
        aid = validate_activity_id(str(params["activity_id"]))
        body = str(params["body"])
        path = self._activities.publish_situation(
            aid,
            profile.memory_namespace,
            body,
            previous_active=now_in(profile.tz),
            overwrite=bool(params.get("overwrite", False)),
        )
        return {"written": True, "activity_id": aid, "path": str(path)}

    def handle_activity_situation_consume(self, params: dict) -> dict:
        profile = load_profile(self.workspace)
        if not (profile.memory_enabled and profile.memory_namespace):
            raise ValueError("memory is not enabled in workspace profile")
        aid = validate_activity_id(str(params["activity_id"]))
        body, previous_active = self._activities.consume_situation(aid, profile.memory_namespace)
        if not body:
            return {"consumed": False, "activity_id": aid, "text": ""}
        item = self._activities.get(aid)
        acls = item.activity_class if item is not None else "chat"
        formatted = handoff.format_handoff(
            body, previous_active=previous_active, tz=profile.tz, activity_class=acls
        )
        return {"consumed": True, "activity_id": aid, "text": formatted, "body": body}

    def handle_activity_record_recent(self, params: dict) -> dict:
        profile = load_profile(self.workspace)
        raw_aid = params.get("activity_id")
        sid = str(params.get("session_id") or "").strip()
        bound_item = None
        if raw_aid:
            aid = validate_activity_id(str(raw_aid))
            bound_item = self._activities.get(aid)
        elif sid:
            bound_item = self._find_activity_for_session(sid)
            aid = bound_item.id if bound_item is not None else "roam"
        else:
            aid = "roam"
        acls = bound_item.activity_class if bound_item is not None else "autonomous"
        title = str(params.get("title") or "").strip() or (bound_item.title if bound_item is not None else "")
        brief = handoff._clean_brief(params.get("brief"))
        if not brief:
            return {"recorded": False, "activity_id": aid}
        entry = self._activities.record_recent(
            aid,
            acls,
            brief,
            title=title,
            updated_at=now_in(profile.tz),
        )
        return {"recorded": bool(entry), "entry": entry}

    def handle_publish_handoff(self, params: dict) -> dict:
        sid = str(params["session_id"])
        mode = str(params.get("mode") or "handoff")
        inline_only = bool(params.get("inline_only", False))
        raw_activity_id = params.get("activity_id")
        activity_id = validate_activity_id(str(raw_activity_id)) if raw_activity_id is not None else None
        bound_item = None
        if activity_id is not None:
            bound_item = self._activities.get(activity_id)
        else:
            bound_item = self._find_activity_for_session(sid)
            if bound_item is not None:
                activity_id = bound_item.id
        activity_class = bound_item.activity_class if bound_item is not None else "chat"
        profile = load_profile(self.workspace)
        if not (profile.memory_enabled and profile.memory_namespace):
            raise ValueError("memory is not enabled in workspace profile")
        if mode == "flush":
            title = handoff.parse_title_json(str(params.get("raw_text", "")))
            self._log(f"in-session flush session={sid}")
            return {
                "written": False,
                "title": title,
                **({"activity_id": activity_id} if activity_id else {}),
            }
        raw_text = params.get("raw_text")
        brief = ""
        if raw_text is not None:
            body, title, brief = handoff.parse_handoff_json(str(raw_text))
        else:
            raw_body = params.get("summary")
            if not isinstance(raw_body, str) or "\x00" in raw_body:
                raise ValueError("handoff summary must be text")
            body = "\n".join(handoff._body_parts(raw_body))
            if not body:
                raise ValueError("handoff summary is empty after sanitization")
            body = handoff._clip(body, handoff._MAX_BODY)
            title = handoff._clean_title(params.get("title"))
            brief = handoff._clean_brief(params.get("brief"))
        active = now_in(profile.tz)
        if brief:
            recent_aid = activity_id or "roam"
            recent_cls = activity_class if activity_id else "autonomous"
            recent_title = title or (bound_item.title if bound_item is not None else "")
            with suppress(OSError, ValueError, BlockingIOError):
                self._activities.record_recent(
                    recent_aid,
                    recent_cls,
                    brief,
                    title=recent_title,
                    updated_at=active,
                )
        if inline_only:
            inline_handoff = handoff.format_handoff(
                body, previous_active=active, tz=profile.tz, activity_class=activity_class
            )
            self._log(f"in-session auto handoff session={sid}")
            return {
                "written": False,
                "inline_handoff": inline_handoff,
                "title": title,
                "summary_chars": len(body),
                **({"activity_id": activity_id} if activity_id else {}),
            }
        if activity_id is not None:
            path = self._activities.publish_situation(
                activity_id,
                profile.memory_namespace,
                body,
                previous_active=active,
                overwrite=True,
            )
            self._log(f"in-session handoff session={sid} activity={activity_id} path={path}")
            return {
                "written": True,
                "title": title,
                "summary_chars": len(body),
                "path": str(path),
                "activity_id": activity_id,
            }
        path = handoff.publish(
            self.layout,
            profile.memory_namespace,
            body,
            previous_active=active,
            overwrite=True,
        )
        self._log(f"in-session handoff session={sid} path={path}")
        return {
            "written": True,
            "title": title,
            "summary_chars": len(body),
            "path": str(path),
        }

    def handle_runtime_status(self, params: dict) -> dict:
        """Inspect existing local state only; never open a writable store or consume a slot."""
        from contextlib import closing
        import sqlite3

        profile = load_profile(self.workspace)
        ns = profile.memory_namespace or ""
        result = {
            "memory_enabled": profile.memory_enabled,
            "namespace": ns,
            "recall_enabled": profile.recall_enabled,
            "index_status": "disabled",
            "schedule_count": None,
            "next_wake": None,
            "pending_handoff": None,
        }
        if profile.memory_enabled:
            try:
                root = self.layout.memory_dir
                path = contained(root, root / "_state" / "index.sqlite")
                if not path.is_file():
                    result["index_status"] = "missing"
                else:
                    # The normal memory store would create or migrate the database here.
                    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.1)) as db:
                        db.execute("SELECT id FROM entries LIMIT 1").fetchone()
                    result["index_status"] = "readable"
            except (OSError, ValueError, RuntimeError, sqlite3.Error):
                result["index_status"] = "error"

        with suppress(OSError, ValueError, RuntimeError, AttributeError):
            active = self._schedules.list(status="active")
            result["schedule_count"] = len(active)
            pending = [datetime.fromisoformat(s.next_run_at).astimezone(profile.tz)
                       for s in active if s.next_run_at]
            if pending:
                result["next_wake"] = min(pending).isoformat()

        if profile.memory_enabled and ns:
            with suppress(OSError, ValueError, RuntimeError, AttributeError):
                bound = self._find_activity_for_session(params.get("session_id"))
                found = bool(bound and self._activities.peek_situation(bound.id, ns))
                if not found and self.layout.handoff_slot_path.is_file():
                    with self.layout.handoff_slot_path.open("rb") as stream:
                        raw = stream.read(handoff._MAX_FILE_BYTES + 1)
                    if len(raw) > handoff._MAX_FILE_BYTES:
                        raise ValueError("oversized handoff")
                    packet = json.loads(raw.decode("utf-8"))
                    found = packet.get("namespace") == ns and bool(packet.get("body"))
                result["pending_handoff"] = found
        return result

    def _dispatch(self, msg: dict) -> None:
        req_id = msg.get("id")
        method = msg.get("method")
        params = msg.get("params") or {}
        try:
            if method == "zone_a":
                result = self.handle_zone_a(params)
            elif method == "session_start":
                result = self.handle_session_start(params)
            elif method == "pre_step":
                result = self.handle_pre_step(params)
            elif method == "tool_call":
                result = self.handle_tool_call(params)
            elif method == "handoff_instruction":
                result = self.handle_handoff_instruction(params)
            elif method == "guidance_render":
                result = self.handle_guidance_render(params)
            elif method == "prompt_assets_list":
                result = self.handle_prompt_assets_list(params)
            elif method == "prompt_assets_get":
                result = self.handle_prompt_assets_get(params)
            elif method == "prompt_assets_set":
                result = self.handle_prompt_assets_set(params)
            elif method == "counterpart_situation_list":
                result = self.handle_counterpart_situation_list(params)
            elif method == "counterpart_situation_upsert":
                result = self.handle_counterpart_situation_upsert(params)
            elif method == "counterpart_situation_archive":
                result = self.handle_counterpart_situation_archive(params)
            elif method == "anchors_get":
                result = self.handle_anchors_get(params)
            elif method == "anchors_set":
                result = self.handle_anchors_set(params)
            elif method == "resource_catalog_list":
                result = self.handle_resource_catalog_list(params)
            elif method == "resource_catalog_upsert":
                result = self.handle_resource_catalog_upsert(params)
            elif method == "resource_catalog_remove":
                result = self.handle_resource_catalog_remove(params)
            elif method == "artifact_record":
                result = self.handle_artifact_record(params)
            elif method == "artifact_list":
                result = self.handle_artifact_list(params)
            elif method == "publish_handoff":
                result = self.handle_publish_handoff(params)
            elif method == "router_context":
                result = self.handle_router_context(params)
            elif method == "activity_enter":
                result = self.handle_activity_enter(params)
            elif method == "activity_promote_roam":
                result = self.handle_activity_promote_roam(params)
            elif method == "activity_list":
                result = self.handle_activity_list(params)
            elif method == "activity_get":
                result = self.handle_activity_get(params)
            elif method == "activity_create":
                result = self.handle_activity_create(params)
            elif method == "activity_update":
                result = self.handle_activity_update(params)
            elif method == "activity_bind":
                result = self.handle_activity_bind(params)
            elif method == "activity_set_status":
                result = self.handle_activity_set_status(params)
            elif method == "activity_situation_publish":
                result = self.handle_activity_situation_publish(params)
            elif method == "activity_situation_consume":
                result = self.handle_activity_situation_consume(params)
            elif method == "activity_record_recent":
                result = self.handle_activity_record_recent(params)
            elif method == "schedule_create":
                result = self.handle_schedule_create(params)
            elif method == "schedule_update":
                result = self.handle_schedule_update(params)
            elif method == "schedule_list":
                result = self.handle_schedule_list(params)
            elif method == "schedule_get":
                result = self.handle_schedule_get(params)
            elif method == "schedule_pause":
                result = self.handle_schedule_pause(params)
            elif method == "schedule_resume":
                result = self.handle_schedule_resume(params)
            elif method == "schedule_cancel":
                result = self.handle_schedule_cancel(params)
            elif method == "schedule_claim_due":
                result = self.handle_schedule_claim_due(params)
            elif method == "schedule_report_outcome":
                result = self.handle_schedule_report_outcome(params)
            elif method == "run_create":
                result = self.handle_run_create(params)
            elif method == "run_enqueue":
                result = self.handle_run_enqueue(params)
            elif method == "run_update":
                result = self.handle_run_update(params)
            elif method == "run_claim_next":
                result = self.handle_run_claim_next(params)
            elif method == "run_recover_stale":
                result = self.handle_run_recover_stale(params)
            elif method == "run_list":
                result = self.handle_run_list(params)
            elif method == "run_get":
                result = self.handle_run_get(params)
            elif method == "runtime_status":
                result = self.handle_runtime_status(params)
            elif method == "ping":
                result = {"ok": True}
            else:
                raise ValueError(f"unknown method: {method}")
            if req_id is not None:
                self._send({"id": req_id, "result": result})
        except Exception as exc:
            self._log(f"error method={method}: {exc}")
            if req_id is not None:
                info = exc.info if isinstance(exc, handoff.CompletionFailure) else {"name": type(exc).__name__}
                self._send({"id": req_id, "error": str(exc), "error_info": info})

    def serve(self) -> None:
        try:
            for raw in self._in:
                line = raw.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(msg, dict):
                    continue
                if "method" in msg:
                    self._executor.submit(self._dispatch, msg)
        finally:
            self._executor.shutdown(wait=False)
