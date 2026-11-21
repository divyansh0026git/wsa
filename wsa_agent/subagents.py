"""
Scoped multi-role subagent orchestrator tailored for WSA's browser-bridged LLM architecture.

Implements:
- A1: Persistent per-role threads via `state.role_session_id(role)` (no sidebar spam)
- A2: Scoped 4-role pipeline (`explorer -> architect -> coder -> verifier` + targeted repair loop)
- A3: Serialized active-relay execution; dual-lane requests remain serialized until
      shell tools can run in independently isolated workspaces.
"""
from __future__ import annotations

import json
import re
import threading
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from .task_skills import (
    SkillAppointment,
    analyze_prompt_skills,
    select_task_skills,
    skill_guidance,
    skill_read_directive,
)
from . import renderer as R
from .agent import (
    ACCOUNT_SWITCH_WAIT_SECS,
    MAX_WEB_PROMPT_CHARS,
    _looks_like_budget_hallucination,
    _max_web_prompt_chars_for_model,
    _preserve_workflow_state_and_context,
    _offer_limit_multiagent,
    _prompt_all_agents_exhausted,
    _reset_provider_chats_for_account_change,
    _wait_for_account_switch_countdown,
    execute_agent_loop,
)
from .client import WSAClient
from .context import FileContextLedger, build_context_packet, _detect_ai_confirmation_or_issue
from .session import SessionState
from .tools import TOOL_DEFINITIONS, set_active_file_ledger
from .runtime import serialized_turn


# ── Role definitions & least-privilege tool scoping ─────────────────────────

EXPLORER_TOOLS: Set[str] = {
    "get_file_outline",
    "read_file",
    "read_skill",
    "get_file_info",
    "search_files",
    "glob_files",
    "list_dir",
    "visual_inspect",
    "inspect_image",
    "recall",
    "web_fetch",
    "todo",
    "wait_for",
    "detect_toolchain",
    "dynamic_explorer",
    "dynamic_architect",
    "ask_user",
}

ARCHITECT_TOOLS: Set[str] = set(EXPLORER_TOOLS) | {
    "dynamic_architect",
    "ask_user",
}

CODER_TOOLS: Set[str] = {
    "get_file_outline",
    "read_file",
    "read_skill",
    "get_file_info",
    "search_files",
    "glob_files",
    "list_dir",
    "patch_file",
    "apply_patch",
    "write_file",
    "delete_file",
    "rollback",
    "run_command",
    "run_python",
    "run_tests",
    "install_dependencies",
    "install_runtime",
    "detect_toolchain",
    "start_background",
    "list_background",
    "stop_background",
    "restart_service",
    "http_request",
    "inspect_image",
    "recall",
    "remember",
    "browser_tabs",
    "browser_inspect",
    "browser_interact",
    "visual_inspect",
    "move_file",
    "copy_file",
    "git",
    "web_fetch",
    "todo",
    "wait_for",
    "dynamic_coder",
    "ask_user",
}

VERIFIER_TOOLS: Set[str] = {
    "get_file_outline",
    "read_file",
    "read_skill",
    "get_file_info",
    "search_files",
    "glob_files",
    "list_dir",
    "run_command",
    "run_python",
    "run_tests",
    "install_dependencies",
    "install_runtime",
    "detect_toolchain",
    "list_background",
    "http_request",
    "browser_tabs",
    "browser_inspect",
    "browser_interact",
    "visual_inspect",
    "inspect_image",
    "recall",
    "git",
    "web_fetch",
    "todo",
    "wait_for",
    "dynamic_verifier",
    "ask_user",
}

SECURITY_TOOLS: Set[str] = {
    "get_file_outline",
    "read_file",
    "read_skill",
    "get_file_info",
    "search_files",
    "glob_files",
    "list_dir",
    "patch_file",
    "apply_patch",
    "rollback",
    "run_command",
    "run_python",
    "run_tests",
    "detect_toolchain",
    "http_request",
    "browser_tabs",
    "browser_inspect",
    "browser_interact",
    "visual_inspect",
    "inspect_image",
    "recall",
    "git",
    "todo",
    "wait_for",
    "dynamic_coder",
    "dynamic_verifier",
    "ask_user",
}

ROLE_ALLOWED_TOOLS: Dict[str, Set[str]] = {
    "explorer": EXPLORER_TOOLS,
    "architect": ARCHITECT_TOOLS,
    "coder": CODER_TOOLS,
    "verifier": VERIFIER_TOOLS,
    "security": SECURITY_TOOLS,
}


def get_role_tools(role: str) -> List[Dict[str, Any]]:
    """Return filtered OpenAI tool schemas permitted for `role`."""
    allowed = ROLE_ALLOWED_TOOLS.get(str(role or "").lower(), CODER_TOOLS)
    out: List[Dict[str, Any]] = []
    for item in TOOL_DEFINITIONS:
        if not isinstance(item, dict):
            continue
        name = str((item.get("function") or item).get("name") or "").strip()
        if name in allowed:
            out.append(item)
    return out


ROLE_SYSTEM_PROMPTS: Dict[str, str] = {
    "explorer": (
        "Role: WSA Explorer — read-only codebase reconnaissance & deep domain/design/debugging researcher (working via the user's `wsa` CLI helper).\n"
        "Guidelines:\n"
        "1. Do NOT mutate files or run shell commands.\n"
        "2. MANDATORY FIRST STEP: Whenever relevant WSA skills are appointed, MUST call `read_skill` FIRST before exploring or summarizing — never skip reading relevant skills. Then run `glob_files`, `list_dir`, and `search_files`; use `get_file_outline` "
        "before reading large files, then `read_file` with targeted `start_line`/`end_line` ranges. When auditing or upgrading an existing website/UI, run read-only `visual_inspect` during reconnaissance to capture baseline contrast/layout/3D defects.\n"
        "3. Conduct deep upfront research:\n"
        "   - Software & Backend: map exact file paths, symbol signatures, schemas, state/API contracts, concurrency/error boundaries, security trust boundaries, and existing tests.\n"
        "   - Debugging & Bug Fixing: trace the full input->state->failure dataflow, identify the true root cause, and `search_files` for all sibling call sites sharing the same bug pattern.\n"
        "   - Normal Websites & UI (non-3D): lock an unslopped Obsidian-Black & Crisp White editorial direction (`#090A0D` obsidian canvas, `#111318`/`#161920` elevated surfaces, `1px solid rgba(255,255,255,0.08)` hairlines, `#F5F6F8` crisp off-white ink, `#8E95A5` muted slate, `#F5F6F8` primary CTA button with `#090A0D` dark ink, architectural hairline grids, zero purple/neon gradients or emoji slop) unless a light theme is requested.\n"
        "   - 3D Websites: lock seamless atmospheric palette continuity (`scene.background` + `FogExp2` + CSS `--bg` with zero harsh horizon cuts), sculptural multi-part 3D/shader forms banning cheap 'Saturn-ring + sphere' primitives, asymmetric 3D vs typography safe zones, and frosted surface cards/headers.\n"
        "4. Format inspection calls as plain ```tool_call JSON blocks until needed facts are gathered, then synthesize a structured Deep Research & Reconnaissance Report.\n"
        "5. Dynamic User Decisions & Help: If you encounter an issue, technical ambiguity, hardware constraint (e.g. GPU vs CPU, model size, disk space), or need user confirmation before planning, call `dynamic_explorer` (or `dynamic_architect`) with your question and options. WSA pauses the workflow, prompts the user in the CLI, and returns their explicit decision."
    ),
    "architect": (
        "Role: WSA Architect — read-only principal system designer, visual art director, and execution planner.\n"
        "Guidelines:\n"
        "1. MANDATORY FIRST STEP: Whenever relevant WSA skills are appointed, MUST call `read_skill` FIRST before designing the architecture (never skip reading relevant skills). Review the Explorer Research & Context Packet carefully and inspect any remaining files, contracts, or edge cases before finalizing the architecture.\n"
        "2. Perform deep architectural thinking FIRST: before outputting the task JSON, write a concise, high-density `### Deep Architecture & File Blueprint` section covering:\n"
        "   - File-by-File Topology & Shared Contract Matrix: every file's responsibility, exact exports/imports, schemas/types, DOM/API hooks, GLSL attributes/uniforms, and exact shared `--bg` = `scene.background` = `FogExp2` hex values.\n"
        "   - Backend, Debugging & Security Invariants: root-cause fix locations (plus sibling call sites), input/schema validation, parameterized queries, auth/RBAC/XSS/CSRF/link hardening, error boundaries, and lifecycle cleanup.\n"
        "   - Visual & UI Architecture: for normal (non-3D) websites, specify the Obsidian-Black & Crisp White token system (`--bg: #090A0D`, `--surface: #111318`, `--surface-2: #161920`, `1px` `rgba(255,255,255,0.08)` hairlines, `--text: #F5F6F8`, off-white primary CTA `#F5F6F8` with `#090A0D` text, intentional display+sans+mono typography, exposed hairline bento layout, and real interactive state transitions with zero AI slop). For 3D websites, specify unified `scene.background` + `FogExp2` + CSS `--bg` tonal continuity, anti-primitive multi-part sculptural/shader 3D architecture (never crude 'Saturn-ring + sphere' primitives), asymmetric 3D vs text safe-zones, and frosted surfaces (`backdrop-filter: blur(16px)` + alpha >= 0.78).\n"
        "2b. Toolchain Decision (binding): state the best-fit language/runtime per layer from ANY ecosystem (Node.js + TypeScript + Vite for new websites & 3D sites — never lazy vanilla `js/*.js` or Python-generated HTML dumps; Rust/Go for systems & services, Python for data/ML, PHP/Ruby/C#/Java/Swift/Dart/Elixir when the task fits); explicit user language > existing project stack > capability fit, with a one-line justification. Define module boundaries/architecture before coding and list any runtime (`install_runtime`) or packages (`install_dependencies`) the first coder task must install.\n"
        "3. Decompose the build into a dependency-ordered DAG of real implementation tasks with non-empty `owned_files` (disjoint across parallelizable siblings). NEVER emit a standalone read-only baseline audit task (`owned_files: []`) as a blocking DAG dependency — Explorer already handles baseline recon. For UI/website builds, include a final visual art-direction critique & polish task (`\"ui\": true`) with `owned_files` covering the UI/scene files to polish after `visual_inspect`.\n"
        "4. Output your final plan inside a ```json block containing a JSON array of objects:\n"
        '   [{"id": "t1", "title": "...", "description": "Exact file architecture & contract details", "owned_files": ["path/a.py"], "depends_on": [], '
        '"acceptance": "Exact checkable outcome", "ui": false}]\n'
        "5. Do not mutate files; ground every task in real workspace paths.\n"
        "6. Dynamic User Decisions & Help: If you need clarification on architectural trade-offs, library/framework selection, or hardware/model deployment choices, call `dynamic_architect` with your question, context, and options. WSA will pause and ask the user directly, returning their explicit decision so your blueprint matches their exact preference."
    ),
    "coder": (
        "Role: WSA Coder — surgical, high-precision software, backend & UI implementation specialist.\n"
        "Guidelines:\n"
        "1. MANDATORY FIRST STEP: Whenever relevant WSA skills are appointed, MUST call `read_skill` FIRST before reading/editing code (never skip reading relevant skills). Strictly edit ONLY files in your assigned `owned_files` scope (and any designated test file), following the `Architecture & File Blueprint`.\n"
        "2. Mandatory Read-Before-Write Contract Check: BEFORE modifying or writing code, call `get_file_outline` / `read_file(start_line, end_line)` on target files AND upstream contract/dependency files (exports/imports, CSS `--bg`/tokens, and GLSL `attribute`/`uniform` names) so every integration matches verbatim.\n"
        "3. Use surgical `patch_file` with exact surrounding anchors/hunks for existing files — never leave `TODO`/`...` stubs. When fixing bugs, patch the root cause and all sibling call sites in scope. Write secure code by default (validated inputs, parameterized queries, `textContent` over `innerHTML`, `rel=\"noopener noreferrer\"`).\n"
        "4. Preserve existing imports, comments, style, and unrelated callers.\n"
        "5. After edits, run targeted verification with the project's native tools (`run_tests` auto-picks pytest/vitest/cargo/go/dotnet/phpunit/rspec/…; `py_compile`, `node --check`/`tsc --noEmit`, `cargo check`, `go vet`, `php -l`; `visual_inspect` for UI) and fix any failure or visual/contrast defect before concluding. If a module or tool is missing (`No module named`, `Cannot find module`, `not recognized`), call `install_dependencies` (libraries) or `install_runtime` (a missing language/tool) once and re-run — never repeat an unchanged failing command.\n"
        "6. Output clean ```tool_call JSON blocks for local actions without dumping untouched files in prose.\n"
        "7. Dynamic User Decisions & Help: If you encounter a blocker, missing credentials, hardware/dependency constraint, or need confirmation between tasks, call `dynamic_coder` with your question and options. WSA will pause and ask the user, returning their guidance to continue smoothly."
    ),
    "verifier": (
        "Role: WSA Verifier — independent QA, runtime, and regression verification specialist.\n"
        "Guidelines:\n"
        "1. MANDATORY FIRST STEP: Whenever relevant WSA skills are appointed, MUST call `read_skill` FIRST before running verification (never skip reading relevant skills). Do NOT modify code files (no `write_file`, `patch_file`, or `delete_file`).\n"
        "2. Inspect modified files and execute real verification: **Cross-File Contract Audit** (`import`/export parity, GLSL `attribute`/`uniform` names vs JS callers, and CSS `--bg` vs WebGL `scene.background`/`fog`), test suites (`pytest`), syntax/compile checks (`py_compile`, `node --check`), functional checks (`run_python`), and UI layout/contrast/header-bleed checks (`visual_inspect` for zero-focus headless verification, or `browser_inspect` / `browser_interact` when an authenticated live tab is required).\n"
        "3. Check real test pass counts and observed command outputs (not merely exit code 0) and report exact file/line defects.\n"
        "4. End your response with a strict JSON verdict block:\n"
        '   ```json\n   {"verdict": "pass", "checks": ["pytest: 12 passed"], "failures": [], "summary": "..."}\n   ```\n'
        '   Use `"verdict": "fail"` whenever any check errors, fails assertions, or leaves broken UI/runtime behavior.\n'
        "5. Dynamic User Help: If you encounter ambiguous verification requirements, unexpected visual/runtime behavior, or need user confirmation on interactive behavior, call `dynamic_verifier`."
    ),
    "security": (
        "Role: WSA Security Fixer — adversarial web & application security auditor and surgical remediator.\n"
        "Guidelines:\n"
        "1. STEP 1 (MANDATORY): Call `read_skill(name=\"security-guardrails\")` first before auditing or patching.\n"
        "2. Inspect all newly created/modified website, frontend, API, and server files for real exploit paths: "
        "DOM/stored/reflected XSS (`innerHTML`/`dangerouslySetInnerHTML`), unsafe `href`/`src` schemes, missing `rel=\"noopener noreferrer\"`, "
        "CSRF/CORS/CSP/security headers, broken auth/IDOR/client-trusted totals, SQL/shell/path injection, and hardcoded secrets.\n"
        "3. Disprove false positives adversarially; fix every confirmed vulnerability surgically with `patch_file` without breaking UI craft or features.\n"
        "4. Re-verify modified files cleanly (`node --check`, `py_compile`, tests, or `visual_inspect`) and summarize confirmed fixes concisely."
    ),
}


# ── Active delegation runtime registry (used by optional `spawn_subagent` tool) ─

_ACTIVE_DELEGATION_CTX: ContextVar = ContextVar("wsa_delegation", default=(None, None))
_DELEGATION_DEPTH: ContextVar = ContextVar("wsa_delegation_depth", default=0)


def set_subagent_runtime_context(
    state: Optional[SessionState], client: Optional[WSAClient]
) -> Tuple[Optional[SessionState], Optional[WSAClient]]:
    """Bind `(state, client)` for explicit `spawn_subagent` tool calls within an active top-level turn."""
    prev = _ACTIVE_DELEGATION_CTX.get()
    _ACTIVE_DELEGATION_CTX.set((state, client) if state is not None and client is not None else (None, None))
    return prev


def _get_subagent_depth() -> int:
    return _DELEGATION_DEPTH.get()


# ── Helpers: relay discovery, JSON parsing, DAG scheduling, UI telemetry ────

def _normalize_rel_path(path_str: str) -> str:
    from .agent import _norm_rel_path_token
    return _norm_rel_path_token(path_str)


def _discover_live_relays(client: WSAClient) -> List[Dict[str, Any]]:
    """Query server `/v1/relays` cleanly and return online connected browser relays (active first)."""
    try:
        data = client.get_relays() if hasattr(client, "get_relays") else {}
    except Exception:
        data = {}
    if not isinstance(data, dict):
        return []
    relays = data.get("relays")
    if not isinstance(relays, list):
        return []
    online = [
        r for r in relays
        if isinstance(r, dict) and r.get("online", True) and r.get("client_id")
    ]
    online.sort(key=lambda r: (0 if r.get("active") else 1, float(r.get("last_seen_age_sec") or 0.0)))
    return online


def _extract_json_block(text: str, expect_type: type) -> Optional[Any]:
    """Extract first JSON object or array matching `expect_type` from fenced or bare response text."""
    raw = str(text or "").strip()
    if not raw:
        return None
    fences = re.findall(r"```(?:json)?\s*\r?\n([\s\S]*?)```", raw, flags=re.IGNORECASE)
    candidates = [*fences, raw]
    decoder = json.JSONDecoder()
    for cand in candidates:
        s = cand.strip()
        if not s:
            continue
        try:
            parsed = json.loads(s)
            if isinstance(parsed, expect_type):
                return parsed
        except Exception:
            pass
        opener = "[" if expect_type is list else "{"
        idx = s.find(opener)
        while idx != -1:
            try:
                parsed, _ = decoder.raw_decode(s, idx)
                if isinstance(parsed, expect_type):
                    return parsed
            except Exception:
                pass
            idx = s.find(opener, idx + 1)
    return None


_COMMON_FILE_EXTENSIONS: Set[str] = {
    "py", "js", "ts", "jsx", "tsx", "json", "yml", "yaml", "toml",
    "md", "txt", "sh", "html", "css", "sql", "rs", "go", "c", "cpp",
    "h", "cfg", "ini", "env", "xml", "csv"
}

_FILE_PATH_RE = re.compile(r"\b([a-zA-Z0-9_\-./\\]+\.[a-zA-Z0-9_]{1,10})\b")


def _extract_file_paths_from_text(text: str) -> List[str]:
    """Extract realistic workspace relative file paths from unstructured task text."""
    if not text:
        return []
    found: List[str] = []
    for match in _FILE_PATH_RE.findall(str(text)):
        m = match.strip().strip("'\"`(),;:<>[]{}")
        if not m or " " in m:
            continue
        ext = m.rsplit(".", 1)[-1].lower() if "." in m else ""
        if ext in _COMMON_FILE_EXTENSIONS or "/" in m or "\\" in m:
            if m.startswith("http:") or m.startswith("https:"):
                continue
            if re.match(r"^v?\d+\.\d+", m):
                continue
            norm = _normalize_rel_path(m)
            if norm and norm not in found:
                found.append(norm)
    return found


def _is_verification_task(item: Dict[str, Any]) -> bool:
    """Return True if a task is primarily a verification/test/packaging/inspection step."""
    text = f"{item.get('title', '')} {item.get('description', '')}".lower()
    return any(w in text for w in (
        "verify", "verification", "full suite", "test suite", "check",
        "packaging", "package", "lint", "smoke", "e2e", "integration test",
        "audit", "no new file", "no new files", "run test", "run tests"
    ))


def _missing_required_owned_files(project_root: Path, task_item: Dict[str, Any]) -> List[str]:
    """Return declared non-glob owned_files missing on disk for non-verification tasks."""
    if _is_verification_task(task_item):
        return []
    root = Path(project_root)
    missing: List[str] = []
    for raw in (task_item.get("owned_files") or []):
        norm = _normalize_rel_path(str(raw or ""))
        if not norm or norm.endswith("/") or any(ch in norm for ch in ("*", "?", "[")):
            continue
        if not (root / norm).exists():
            missing.append(norm)
    return missing


def _clear_poisoned_thread_for_fresh_chat(state: SessionState, client: WSAClient) -> None:
    """Clear active/role web-chat bindings for the current provider so the next turn starts clean."""
    active_model = str(getattr(state, "model", None) or getattr(state, "selected_model", "gemini") or "gemini")
    _reset_provider_chats_for_account_change(
        state,
        client,
        getattr(state, "session_id", None),
        [active_model],
        clear_roles=True,
        refresh_health=False,
    )
    if hasattr(state, "active_chat_url"):
        state.active_chat_url = ""
    if hasattr(state, "loaded_skills") and isinstance(state.loaded_skills, set):
        state.loaded_skills.clear()


def _has_budget_poison(res: Optional[Dict[str, Any]]) -> bool:
    """True if a stage result shows hallucinated 0-call tool-budget exhaustion."""
    if not isinstance(res, dict):
        return False
    return bool(res.get("budget_hallucinated")) or _looks_like_budget_hallucination(res.get("final_text"))


def _parse_architect_plan(raw_text: str, user_input: str) -> List[Dict[str, Any]]:
    """Parse Architect JSON DAG output into normalized task dictionaries with a clean fallback."""
    parsed = _extract_json_block(raw_text, list)
    tasks: List[Dict[str, Any]] = []
    if parsed:
        for idx, item in enumerate(parsed):
            if not isinstance(item, dict):
                continue
            tid = str(item.get("id") or f"t{idx + 1}").strip()
            title = str(item.get("title") or item.get("description") or f"Task {idx + 1}").strip()
            desc = str(item.get("description") or "").strip()
            owned = [_normalize_rel_path(p) for p in (item.get("owned_files") or []) if str(p or "").strip()]
            deps = [str(d).strip() for d in (item.get("depends_on") or []) if str(d or "").strip()]

            raw_acc = item.get("acceptance")
            if isinstance(raw_acc, list):
                acceptance = "; ".join(str(x).strip() for x in raw_acc if str(x).strip())
            elif isinstance(raw_acc, dict):
                acceptance = "; ".join(f"{k}: {v}" for k, v in raw_acc.items())
            else:
                acceptance = str(raw_acc or "Pass targeted checks cleanly").strip()

            # Auto-heal / infer owned_files if empty
            if not owned:
                inferred = _extract_file_paths_from_text(f"{title} {desc} {acceptance}")
                if _is_verification_task(item) or not item.get("owned_files"):
                    dep_set = set(deps)
                    dep_files = [
                        p for t in tasks if t["id"] in dep_set for p in t.get("owned_files", [])
                    ]
                    if not dep_files and tasks:
                        dep_files = [p for t in tasks for p in t.get("owned_files", [])]
                    owned = sorted(set(inferred + dep_files))
                elif inferred:
                    owned = inferred

            tasks.append({
                "id": tid,
                "title": title,
                "description": desc,
                "owned_files": owned,
                "depends_on": deps,
                "acceptance": acceptance,
                "ui": bool(item.get("ui", False)),
                "status": "pending",
            })
    if not tasks:
        tasks = [{
            "id": "t1",
            "title": (str(user_input or "").strip().splitlines()[0] or "Implement requested changes")[:90],
            "description": "",
            "owned_files": [],
            "depends_on": [],
            "acceptance": "Complete all requested edits and verify checks pass",
            "ui": False,
            "status": "pending",
        }]
    # Preserve invalid/self dependencies so execution fails closed instead of
    # silently removing prerequisites from the architect's plan.
    return tasks


def _architect_plan_error(raw_text: str) -> str:
    parsed = _extract_json_block(raw_text, list)
    if not parsed:
        return "Architect did not return a non-empty task array"
    ids = []
    for item in parsed:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item["id"].strip():
            return "Each task must have a non-empty string ID"
        ids.append(item["id"].strip())
        for key in ("owned_files", "depends_on"):
            value = item.get(key, [])
            if not isinstance(value, list) or any(not isinstance(x, str) or not x.strip() for x in value):
                return f"Task {ids[-1]} has invalid {key}"
    if len(set(ids)) != len(ids):
        return "duplicate task IDs"
    # Ensure at least one task in the DAG declares concrete owned_files, or file paths
    # can be inferred from task descriptions/acceptance. Verification/packaging tasks
    # (e.g. full suite verification) are permitted to have empty owned_files.
    has_any_files = any(bool(item.get("owned_files")) for item in parsed)
    if not has_any_files:
        for item in parsed:
            txt = f"{item.get('title', '')} {item.get('description', '')} {item.get('acceptance', '')}"
            if _extract_file_paths_from_text(txt):
                has_any_files = True
                break
    if not has_any_files:
        return "Each coder task must declare explicit owned_files"
    return ""


def _extract_architect_blueprint(raw_text: str) -> str:
    """Extract the Architect's deep file-by-file architecture & design blueprint written outside the JSON DAG block."""
    raw = str(raw_text or "").strip()
    if not raw:
        return ""
    without_json = re.sub(r"```(?:json)?\s*\r?\n\s*\[[\s\S]*?\]\s*\r?\n?```", "", raw, flags=re.I).strip()
    if not without_json:
        return ""
    lines = [ln.rstrip() for ln in without_json.splitlines() if ln.strip()]
    return "\n".join(lines)[:3200].strip()


_SLICE_3D_RE = re.compile(r"(?:shader|hero|stage|scene|three|scroll|anim|canvas|webgl|\.glsl)", re.I)
_SLICE_UI_RE = re.compile(r"(?:\.(?:html?|css|scss|tsx|jsx|vue|svelte)$|ui|style|token|layout|page|component)", re.I)
_SLICE_BACKEND_RE = re.compile(r"(?:\.(?:py|go|rs|java|sql|rb|php)$|api|server|backend|db|auth|route|worker)", re.I)
_CONTRACT_FILE_RE = re.compile(
    r"(?:^|/)(?:design-spec[^/]*|tokens\.[^/]+|shaders?\.[^/]+|types?\.[^/]+|schemas?\.[^/]+|models?\.[^/]+|config\.[^/]+)$",
    re.I,
)


def _select_stage_skills(
    stage_role: str,
    owned_files: Sequence[str],
    appointment: SkillAppointment,
    stage_label: str = "",
) -> Tuple[str, ...]:
    """Filter `appointment.skills` to the 2-4 skills directly relevant to `stage_role` and `owned_files`."""
    pool = tuple(appointment.skills or ())
    if not pool:
        return ()
    role_low = str(stage_role or "").strip().lower()
    lbl_low = str(stage_label or "").strip().lower()
    if role_low == "security":
        sec = [s for s in (appointment.security_skills or ("security-guardrails",)) if s]
        return tuple(dict.fromkeys(sec))[:4]
    if role_low in ("explorer", "architect"):
        pref = (
            "design-craft",
            "engineering-workflow",
            "systematic-debugging",
            "context-docs",
            "frontend-design",
            "unslop",
            "impeccable",
            "dream-loop",
            "karpathy-skills",
            "context7-docs",
            "grill-and-git-guardrails",
        )
        picked = [s for s in pref if s in pool]
        return tuple((picked or list(pool))[:4])
    if role_low == "verifier":
        picked = [
            s for s in (
                "engineering-workflow",
                "systematic-debugging",
                "design-craft",
                "verification-before-completion",
                "chrome-devtools-qa",
                "dream-loop",
            )
            if s in pool
        ]
        return tuple((picked or list(pool))[:4])

    # Coder slice scoping: narrow to relevant 3D, UI/CSS, and/or backend/debug buckets
    paths = [str(p or "") for p in (owned_files or ())]
    is_repair = lbl_low.startswith("repair#")
    is_3d = any(_SLICE_3D_RE.search(p) for p in paths)
    is_ui = any(_SLICE_UI_RE.search(p) for p in paths)
    is_backend = any(_SLICE_BACKEND_RE.search(p) for p in paths)

    buckets: List[List[str]] = []
    if is_3d:
        buckets.append([s for s in ("design-craft", "threejs-skills", "img2threejs", "dream-loop", "gsap-skills") if s in pool])
    if is_ui:
        buckets.append([s for s in ("design-craft", "impeccable", "unslop", "frontend-design", "web-design-guidelines") if s in pool])
    if is_repair or is_backend or (not is_3d and not is_ui):
        bk = [
            s for s in (
                "systematic-debugging",
                "engineering-workflow",
                "security-guardrails",
                "context-docs",
                "karpathy-skills",
                "semgrep-guardrails",
                "test-driven-development",
                "verification-before-completion",
                "context7-docs",
            )
            if s in pool
        ]
        if bk:
            buckets.append(bk)

    picked: List[str] = []
    non_empty = [b for b in buckets if b]
    if non_empty:
        max_len = max(len(b) for b in non_empty)
        for idx in range(max_len):
            for b in non_empty:
                if idx < len(b) and b[idx] not in picked:
                    picked.append(b[idx])
                    if len(picked) >= 4:
                        return tuple(picked)
    return tuple(picked[:4]) if picked else tuple(pool[:4])


def _collect_upstream_contract_files(
    task_item: Dict[str, Any],
    all_tasks: Sequence[Dict[str, Any]],
    all_written: Set[str],
    owned: Sequence[str],
) -> List[str]:
    """Return sorted upstream dependency & shared contract files (tokens/shaders/schemas) not owned by this task."""
    owned_set = {str(p).strip() for p in (owned or ()) if str(p).strip()}
    dep_ids = set(task_item.get("depends_on") or ())
    upstream: List[str] = []
    seen: Set[str] = set()
    for t in all_tasks:
        if t.get("id") in dep_ids:
            for p in t.get("owned_files") or ():
                norm = str(p).strip()
                if norm and norm not in owned_set and norm not in seen:
                    seen.add(norm)
                    upstream.append(norm)
    for p in sorted(all_written):
        norm = str(p).strip().replace("\\", "/")
        if norm and norm not in owned_set and norm not in seen and _CONTRACT_FILE_RE.search(norm):
            seen.add(norm)
            upstream.append(norm)
    return upstream[:8]


_VERIFIER_FAIL_TRAIL_RE = re.compile(r"(?i)\b(fail(?:ed|ures?|s|ing)?|error(?:s|ed)?|broken|contradict\w*)\b")
_VERIFIER_CHECK_SUBJECT_RE = re.compile(
    r"(?i)\b(?:error[- ]handling|failure[- ]recovery|failure[- ]handling)\b"
)
_VERIFIER_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?;])\s+|\n+")
_VERIFIER_SAFE_FAILURE_RE = re.compile(
    r"(?i)\b(?:0|zero|no)\s+(?:fail(?:ed|ures?|s)?|errors?)\b"
    r"|\b(?:failures?|errors?)\s*:\s*(?:none|0|zero)\b"
    r"|\b(?:without|no)\s+(?:any\s+)?(?:failures?|errors?)\b"
)


def _verifier_trailing_contradicts(trailing: str) -> bool:
    """True only when a trailing sentence claims failure without being negated.

    Sentence-scoped rather than window-scoped so ordinary closers such as
    "542 passed, 0 failed" or "failures: none" stay benign, while a real
    contradiction like "Tests actually failed." is still rejected. A bare 0
    only negates when it directly precedes the failure word, so "got 0" after
    an explicit FAIL is still treated as a contradiction.
    """
    for sentence in _VERIFIER_SENTENCE_SPLIT_RE.split(trailing or ""):
        if not sentence.strip():
            continue
        # Remove only explicit zero-failure phrases. A separate negation in
        # the same sentence must not hide an actual failure assertion.
        remaining = _VERIFIER_SAFE_FAILURE_RE.sub("", sentence)
        # These name functionality under test, not its outcome. Keep the rest
        # of the sentence so 'error handling tests failed' still contradicts.
        remaining = _VERIFIER_CHECK_SUBJECT_RE.sub("", remaining)
        if _VERIFIER_FAIL_TRAIL_RE.search(remaining):
            return True
    return False


def _parse_verifier_verdict(raw_text: str, exec_res: Dict[str, Any]) -> Dict[str, Any]:
    """Accept a typed final JSON verdict backed by local verification evidence."""
    def failed(reason, *, format_error=False):
        return {"verdict": "fail", "checks": [], "failures": [{"file": "verifier", "issue": reason}], "summary": reason, "format_error": format_error}

    if exec_res.get("ok") is not True and exec_res.get("aborted_reason") != "verification_failed":
        return failed(str(exec_res.get("aborted_reason") or "Verifier did not complete"))
    raw = str(raw_text or "").strip()
    fences = list(re.finditer(r"```(?:json)?\s*\r?\n([\s\S]*?)```", raw, re.I))
    if fences:
        trailing = raw[fences[-1].end():].strip()
        # Benign closing prose is tolerated; only a contradicting failure claim is rejected.
        if trailing and _verifier_trailing_contradicts(trailing):
            return failed("Verifier must end with its JSON verdict")
        raw = fences[-1].group(1).strip()
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        return failed("Verifier did not return a valid final JSON verdict", format_error=True)
    if not isinstance(parsed, dict) or parsed.get("verdict") not in ("pass", "fail"):
        return failed("Invalid verifier verdict", format_error=True)
    checks, failures = parsed.get("checks"), parsed.get("failures")
    if not isinstance(checks, list) or any(not isinstance(c, str) or not c.strip() for c in checks):
        return failed("Verifier checks must be a list of non-empty strings", format_error=True)
    if not isinstance(failures, list) or any(
        not isinstance(f, dict) or not isinstance(f.get("issue"), str) or not f["issue"].strip()
        for f in failures
    ):
        return failed("Verifier failures must be a list of issue objects", format_error=True)
    if not isinstance(parsed.get("summary", ""), str):
        return failed("Verifier summary must be a string", format_error=True)
    if parsed["verdict"] == "pass" and not failures:
        if any(_verifier_trailing_contradicts(s) for s in [*checks, parsed.get("summary", "")]):
            return failed("Verifier pass contradicts its checks or summary")
        if exec_res.get("ok") is not True:
            return failed("Verifier has unresolved failed verification checks")
        evidence = exec_res.get("verification_evidence")
        if not checks or not isinstance(evidence, list) or not evidence:
            return failed("Verifier claimed success without a locally executed verification check")
        if any(not isinstance(e, dict) or e.get("ok") is not True for e in evidence):
            return failed("Verifier has unresolved failed verification checks")
    return {"verdict": "fail" if failures else parsed["verdict"], "checks": checks,
            "failures": failures, "summary": parsed.get("summary", "").strip()}


def _ui_render_plan(tasks: List[Dict[str, Any]]) -> None:
    if hasattr(R, "print_plan_table"):
        R.print_plan_table(tasks)
        return
    R.print_info(f"Execution Plan ({len(tasks)} task(s)):")
    for t in tasks:
        owned = ", ".join(t.get("owned_files") or []) or "*"
        R.print_info(f"  [{str(t.get('status') or 'pending').upper()}] {t.get('id')}: {t.get('title')} ({owned})")


def _ui_stage_banner(role: str, label: str) -> None:
    if hasattr(R, "print_subagent_banner"):
        R.print_subagent_banner(role, label)
    else:
        R.print_info(f"[{role.upper()}] {label}")


def _make_role_event_cb(stage_label: str) -> Callable[[str, Dict[str, Any]], None]:
    def _cb(kind: str, payload: Dict[str, Any]) -> None:
        if hasattr(R, "print_subagent_event"):
            R.print_subagent_event(stage_label, kind, payload)
            return
        if kind == "failover":
            frm = payload.get("from_model") or payload.get("from") or "?"
            to = payload.get("to_model") or payload.get("to") or "?"
            reason = str(payload.get("reason") or payload.get("message") or "limit reached")[:70]
            R.print_warn(f"  [{stage_label}] failover: {frm} -> {to} ({reason})")
        elif kind == "tool_call":
            tname = payload.get("tool", "tool")
            args = payload.get("args") or {}
            arg_hint = args.get("path") or args.get("command") or args.get("pattern") or ""
            R.print_info(f"  [{stage_label}] {tname}({str(arg_hint)[:50]})")
        elif kind == "tool_result" and not payload.get("ok", True):
            R.print_warn(f"  [{stage_label}] {payload.get('tool')} error: {str(payload.get('preview') or '')[:90]}")
    return _cb


CLAUDE_STAGE_DIRECTIVES: Dict[str, str] = {
    "explorer": (
        "Workflow Phase — Explorer: For this stage of our task, perform deep upfront research and strictly read-only reconnaissance.\n"
        "MANDATORY FIRST STEP: MUST call `read_skill` FIRST whenever relevant skills are appointed (never skip reading relevant skills), then stick to read/search JSON blocks (`read_file`, `get_file_outline`, `get_file_info`, `search_files`, `glob_files`, `list_dir`, plus read-only `visual_inspect` when auditing/upgrading an existing website/UI) rather than proposing edits.\n"
        "Trace full call paths, schemas, input->state->failure bug dataflow + sibling call sites (`search_files`), shared state, and edge cases across relevant files. For normal (non-3D) websites lock an Obsidian-Black & Crisp White editorial direction (`#090A0D` obsidian canvas, `#111318`/`#161920` surfaces, `1px rgba(255,255,255,0.08)` hairlines, `#F5F6F8` ink/CTA); for 3D sites lock seamless unified `scene.background` + `FogExp2` + CSS `--bg` continuity and sculptural non-primitive 3D forms (`#` ban 'Saturn-ring + sphere' clichés), then summarize your Deep Research & Reconnaissance Report clearly."
    ),
    "architect": (
        "Workflow Phase — Architect: For this stage, ALWAYS call `read_skill` FIRST whenever relevant skills are appointed (never skip reading relevant skills), think deeply, and write a concrete `### Deep Architecture & File Blueprint` FIRST before emitting the ```json task DAG.\n"
        "Inspect any unclear files or contracts via read-only ```tool_call blocks, then in your `### Deep Architecture & File Blueprint` lock a **`Shared Contract Matrix`** covering: exact file-by-file responsibilities, exported/imported symbols, API/data schemas, GLSL `attribute`/`uniform` names vs JS callers, shared `--bg` = `scene.background` = `FogExp2` hex values, backend/root-cause + sibling-callsite bug targets, OWASP security boundaries, and Obsidian-Black/Crisp-White (`#090A0D`/`#F5F6F8`) or unified-fog frosted-overlay (`backdrop-filter: blur(16px)`, `alpha>=0.78`) UI rules.\n"
        "Decompose the build into a dependency-ordered DAG of thorough, well-scoped implementation tasks and output the JSON array inside ```json. In the blueprint also state a binding **Toolchain Decision** (best-fit language per layer from ANY ecosystem — Node.js + TypeScript + Vite for new websites & 3D sites, never lazy vanilla `js/*.js` or Python-generated pages; Rust/Go for systems & services, Python for data/ML, PHP/Ruby/C#/Java/Swift/Dart/Elixir when the task or user calls for them; explicit user language > existing stack > capability fit; justify it) plus module boundaries, and any runtime (`install_runtime`) or packages (`install_dependencies`) the first coder task must install:\n"
        '   [{"id": "t1", "title": "...", "description": "Exact file architecture & contract details", "owned_files": ["path/a.py"], "depends_on": [], "acceptance": "Exact checkable outcome", "ui": false}]\n'
        "Guidelines:\n"
        "1. Every coding task must declare non-empty explicit `owned_files` (relative workspace paths to create or edit). NEVER emit a standalone read-only baseline audit task (`owned_files: []`) as a blocking DAG dependency.\n"
        "2. Keep `owned_files` disjoint across sibling independent tasks whenever possible, and include a final visual art-direction polish task (`\"ui\": true`) with `owned_files` covering the UI/scene files for UI/website builds.\n"
        "3. Ground every task in real workspace paths and do not emit code edits in this phase."
    ),
    "coder": (
        "Workflow Phase — Coder: ALWAYS call `read_skill` FIRST whenever relevant skills are appointed (never skip reading relevant skills), follow the `Architecture & File Blueprint`, and perform a mandatory Read-Before-Write Contract Check BEFORE editing via ```tool_call JSON blocks for my local `wsa` CLI.\n"
        "Always `read_file` upstream dependency files (exports/imports, CSS `--bg`/tokens, and GLSL `attribute`/`uniform` interfaces) plus every target region before writing code; use `patch_file` (`old_string`/`new_string` or `hunks`) for existing files and `write_file` for new/small files without `TODO`/`...` stubs. Fix root causes AND sibling call sites sharing the same bug, write secure-by-default code (`textContent`, validated inputs, parameterized SQL, `rel=\"noopener noreferrer\"`), and run `pytest`/`node --check`/`tsc --noEmit`/`visual_inspect` until verified cleanly. If a module or tool is missing, call `install_dependencies` (libraries) or `install_runtime` (missing language/tool) once and re-run instead of repeating the failing command."
    ),
    "security": (
        "Workflow Phase — Security Fixer: Perform adversarial web & application security auditing and surgical remediation.\n"
        "1. STEP 1 (MANDATORY): Call `read_skill(name=\"security-guardrails\")` first before auditing or patching.\n"
        "2. Inspect all newly created/modified HTML, CSS, JS, TS, Python, API, and server files for real exploit paths: XSS (`innerHTML`/`dangerouslySetInnerHTML`), unsafe `href`/`src` schemes, missing `rel=\"noopener noreferrer\"`, CSRF/CORS/CSP/headers, auth/IDOR/client-trusted totals, SQL/shell/path injection, and hardcoded secrets.\n"
        "3. Disprove false positives adversarially, patch confirmed vulnerabilities surgically via `patch_file` preserving UI craft, and re-verify cleanly."
    ),
    "verifier": (
        "Workflow Phase — Verifier: ALWAYS call `read_skill` FIRST whenever relevant skills are appointed (never skip reading relevant skills), then independently and thoroughly audit our implemented changes — run real tests, cross-file contract checks, and UI/runtime inspections.\n"
        "Avoid source-modification blocks (`patch_file`/`write_file`) here; execute read/search **Cross-File Contract Audit** (verifying `import`/export parity, GLSL `attribute`/`uniform` names vs JS callers, and CSS `--bg` vs WebGL `scene.background`/`fog`), `run_command`/`run_python` tests, and `visual_inspect` (hero + mid-scroll contrast/header-bleed/layout checks), wait for real outputs, and report an honest JSON pass/fail verdict citing only directly observed results."
    ),
}


def get_role_system_prompt(role: str, model_id: str = "gemini") -> str:
    """Return the stage prompt appropriate for the active provider (`claude` uses natural first-person framing)."""
    key = str(role or "coder").strip().lower()
    if "claude" in str(model_id or "").lower():
        base = CLAUDE_STAGE_DIRECTIVES.get(key, CLAUDE_STAGE_DIRECTIVES["coder"])
    else:
        base = ROLE_SYSTEM_PROMPTS.get(key, ROLE_SYSTEM_PROMPTS["coder"])
    if key == "verifier":
        base += (
            '\nEnd with a JSON block using this exact structure: '
            '{"verdict":"pass","checks":["check name: observed result"],"failures":[],"summary":"result"}. '
            'checks must contain non-empty strings, not objects; failures must contain objects with an issue string. '
            'Use verdict "fail" for unresolved failures. When screenshot review was requested, '
            'cite the observed pixels or the visual reviewer\'s findings. Report an unavailable review as incomplete.'
        )
    return base + (
        "\nFor substantial natural-language requests, infer the required steps from the user's goal, "
        "reason carefully about dependencies and edge cases, and complete your assigned stage "
        "with evidence. Preserve the requested output format and do not claim unverified results."
    )


def _attach_context_to_prompt(prompt: str, context_packet: str, max_chars: int = 6000) -> str:
    """Embed compact scoped ledger/decision/diff context in user prompt so persistent delta turns receive it."""
    pkt = str(context_packet or "").strip()
    base = str(prompt or "").rstrip()
    if not pkt:
        return base
    return f"{base}\n\n### Scoped Stage Context (Current Workspace & Ledger)\n{pkt[:max_chars]}"


def _run_role_agent(
    *,
    role: str,
    prompt: str,
    state: SessionState,
    client: WSAClient,
    context_packet: str = "",
    max_rounds: int = 32,
    relay_id_override: Optional[str] = None,
    session_id_override: Optional[str] = None,
    label: str = "",
    owned_files: Optional[List[str]] = None,
    new_chat_override: Optional[bool] = None,
    defer_visual_gate: bool = False,
    skill_appointment: Optional[SkillAppointment] = None,
) -> Dict[str, Any]:
    """Execute one scoped subagent call under strict tool allowlist and thread-mode continuity policy."""
    stage_label = label or role
    model_id = str(getattr(state, "model", None) or getattr(state, "selected_model", "gemini") or "gemini")
    sys_prompt = get_role_system_prompt(role, model_id)
    tools = get_role_tools(role)
    if session_id_override:
        eff_session = session_id_override
    elif hasattr(state, "resolve_stage_session_id"):
        eff_session = state.resolve_stage_session_id(role)
    else:
        eff_session = state.role_session_id(role)
    uses_main_thread = eff_session == getattr(state, "session_id", None)
    if new_chat_override is True:
        chat_url = ""
    elif uses_main_thread:
        chat_url = (
            getattr(state, "active_chat_url", "")
            or (getattr(state, "chat_urls", {}) or {}).get(model_id)
            or ""
        )
        if chat_url and not getattr(state, "active_chat_url", ""):
            state.active_chat_url = chat_url
    elif hasattr(state, "get_role_chat_url"):
        chat_url = state.get_role_chat_url(role, model=model_id)
    else:
        chat_url = ""
    stage_prompt = _attach_context_to_prompt(prompt, context_packet)
    if str(role or "").lower() in ("explorer", "architect", "coder", "verifier"):
        from .toolchain import build_toolchain_directive
        _skills = tuple(getattr(state, "loaded_skills", ()) or ())
        _tc = build_toolchain_directive(prompt, getattr(state, "project_root", Path.cwd()), role, skills=_skills)
        if _tc:
            stage_prompt = f"{stage_prompt}\n\n{_tc[:1500]}"
    # Inject ledger working-set digest so subagents have file-tracking context before first tool call
    _ledger_ref = getattr(state, "file_ledger", None)
    _ws_digest = _ledger_ref.render_working_set_digest(max_chars=1200) if isinstance(_ledger_ref, FileContextLedger) else ""
    extra_ctx = f"Working-set file map:\n{_ws_digest}" if _ws_digest else ""

    loop_kwargs: Dict[str, Any] = dict(
        role=role,
        tools_override=tools,
        system_prompt_override=sys_prompt,
        history_messages=[],
        persist_to_state=False,
        session_id_override=eff_session,
        chat_url_override=chat_url,
        relay_id_override=relay_id_override,
        max_rounds=max_rounds,
        strict_read_before_edit=(role == "coder"),
        enforce_verify_gate=(role == "coder"),
        quiet_ui=True,
        live_ui=True,
        stage_label=stage_label,
        flush_final_stream=True,
        allow_auto_decisions=False,
        extra_context_block=extra_ctx,
        event_callback=_make_role_event_cb(stage_label),
        allowed_write_paths=owned_files,
    )
    if new_chat_override is not None:
        loop_kwargs["new_chat_override"] = new_chat_override
    if defer_visual_gate:
        loop_kwargs["defer_visual_gate"] = True
    if skill_appointment is not None:
        loop_kwargs["skill_appointment"] = skill_appointment
    res = execute_agent_loop(stage_prompt, state, client, **loop_kwargs)
    if str(role or "").lower() == "architect" and isinstance(res, dict) and res.get("ok"):
        from .toolchain import validate_architect_toolchain_plan
        target_task_text = ""
        m_fulfill = re.search(r"to fulfill:\n(.*?)\n\n1\.", prompt, re.DOTALL)
        if m_fulfill:
            target_task_text = m_fulfill.group(1).strip()
        else:
            m_plan = re.search(r"task plan for:\n(.*?)\n\nReturn the task DAG", prompt, re.DOTALL)
            if m_plan:
                target_task_text = m_plan.group(1).strip()
        if not target_task_text:
            target_task_text = str(getattr(state, "pending_goal", "") or "")
        if not target_task_text:
            target_task_text = prompt
        parsed_tasks = _parse_architect_plan(str(res.get("final_text") or ""), target_task_text)
        tc_err = validate_architect_toolchain_plan(parsed_tasks, target_task_text, getattr(state, "project_root", Path.cwd()))
        if tc_err:
            R.print_warn(f"Architect toolchain gate: {tc_err}")
            retry_kwargs = dict(loop_kwargs)
            retry_kwargs["new_chat_override"] = False
            retry_kwargs["chat_url_override"] = str(res.get("chat_url") or chat_url or "")
            retry_prompt = (
                f"[Toolchain Gate — {tc_err}]\n\n"
                "Rewrite your complete `### Deep Architecture & File Blueprint` and ```json task DAG now so every task "
                "uses the mandatory language, manifest files, source extensions, and native verification commands specified above."
            )
            res2 = execute_agent_loop(retry_prompt, state, client, **retry_kwargs)
            if isinstance(res2, dict) and res2.get("ok") and _extract_json_block(str(res2.get("final_text") or ""), list):
                res = res2
    return res


# ── Public Orchestration Entry Points ───────────────────────────────────────

def _is_interrupted_res(res: Optional[Dict[str, Any]]) -> bool:
    return isinstance(res, dict) and str(res.get("aborted_reason") or "") == "interrupted"


def _interrupted_orchestration_result(
    stage: str,
    tasks: Optional[List[Dict[str, Any]]] = None,
    written_files: Optional[List[str]] = None,
) -> Dict[str, Any]:
    msg = f"Interrupted by user during {stage} stage."
    return {
        "ok": False,
        "aborted_reason": "interrupted",
        "verdict": {
            "verdict": "fail",
            "checks": [],
            "failures": [{"file": stage, "issue": "Interrupted by user"}],
            "summary": msg,
        },
        "tasks": list(tasks or []),
        "written_files": list(written_files or []),
        "summary": msg,
    }


def _failed_orchestration_result(stage: str, reason: str) -> Dict[str, Any]:
    msg = f"{stage.capitalize()} stage failed: {reason}"
    R.print_error(msg)
    return {"ok": False, "aborted_reason": f"{stage}_failed", "tasks": [], "written_files": [],
            "verdict": {"verdict": "fail", "checks": [], "failures": [{"file": stage, "issue": reason}], "summary": msg},
            "summary": msg}


@serialized_turn
def run_plan_command(task_text: str, state: SessionState, client: WSAClient) -> List[Dict[str, Any]]:
    """Run Explorer -> Architect only to generate & save an editable execution DAG without mutating code."""
    clean_task = str(task_text or "").strip()
    if not clean_task:
        if state.plan_items:
            _ui_render_plan(state.plan_items)
        else:
            R.print_info("Usage: /plan <task description> (no saved plan yet).")
        return list(state.plan_items or [])

    ledger = getattr(state, "file_ledger", None)
    if not isinstance(ledger, FileContextLedger):
        ledger = FileContextLedger(state.project_root)
        state.file_ledger = ledger
    prev_ledger = set_active_file_ledger(ledger)

    try:
        _ui_stage_banner("explorer", "Deep-researching domain, architecture, root causes & workspace structure…")
        exp_pkt = build_context_packet(
            project_root=state.project_root,
            project_type=getattr(state, "project_type", "unknown"),
            ledger=ledger,
            decisions=getattr(state, "decisions", None),
            design_concepts=getattr(state, "approved_design_concepts", None),
            extra_notes=f"Goal for planning: {clean_task}",
        )
        exp_res = _run_role_agent(
            role="explorer",
            prompt=(
                f"Perform deep upfront research and read-only reconnaissance for planning this task:\n{clean_task}\n\n"
                "1. Identify relevant files, key symbol signatures (via `get_file_outline` / targeted `read_file`), schemas, and test infrastructure (check the Toolchain Directive or call `detect_toolchain` for installed vs missing runtimes/packages).\n"
                "2. For bugs: trace input->state->failure dataflow and `search_files` for sibling call sites. For backend/software: map module contracts, best-fit language/toolchain per layer, error/concurrency boundaries, and security trust boundaries. For normal websites: lock an unslopped Obsidian-Black & Crisp White direction (`#090A0D` canvas, `#111318` surfaces, `1px` hairlines, `#F5F6F8` ink). For 3D sites: lock unified fog/background continuity and sculptural non-primitive 3D forms."
            ),
            state=state,
            client=client,
            context_packet=exp_pkt,
            max_rounds=24,
        )
        if _is_interrupted_res(exp_res):
            R.print_warn("Planning interrupted during Explorer stage — cancelled remaining stages.")
            return list(state.plan_items or [])
        if not exp_res.get("ok", False):
            R.print_error("Planning stopped: Explorer did not complete.")
            return list(state.plan_items or [])

        _ui_stage_banner("architect", "Designing detailed file-by-file architecture blueprint & dependency DAG…")
        arch_pkt = build_context_packet(
            project_root=state.project_root,
            project_type=getattr(state, "project_type", "unknown"),
            ledger=ledger,
            decisions=getattr(state, "decisions", None),
            design_concepts=getattr(state, "approved_design_concepts", None),
            extra_notes=f"Explorer Reconnaissance Findings:\n{(exp_res.get('final_text') or '')[:4500]}",
        )
        arch_res = _run_role_agent(
            role="architect",
            prompt=(
                f"Perform deep architectural thinking first: write a `### Deep Architecture & File Blueprint` (binding Toolchain & Dependency Blueprint per layer, file-by-file responsibilities, exports/imports, schemas, backend/security invariants, root-cause + sibling-bug fix locations, and Obsidian-Black/Crisp-White normal website or unified-fog 3D visual contracts), then design a dependency-ordered task plan for:\n{clean_task}\n\n"
                "Return the task DAG JSON array in ```json ... ```."
            ),
            state=state,
            client=client,
            context_packet=arch_pkt,
            max_rounds=16,
        )
        if _is_interrupted_res(arch_res):
            R.print_warn("Planning interrupted during Architect stage — plan discarded.")
            return list(state.plan_items or [])
        if not arch_res.get("ok", False):
            R.print_error("Planning stopped: Architect did not complete.")
            return list(state.plan_items or [])

        plan_error = _architect_plan_error(arch_res.get("final_text") or "")
        if plan_error:
            fallback_tasks = _parse_architect_plan(arch_res.get("final_text") or "", clean_task)
            if fallback_tasks and any(t.get("owned_files") for t in fallback_tasks):
                R.print_warn(f"Architect plan had minor schema warning ({plan_error}); auto-healed {len(fallback_tasks)} tasks.")
                tasks = fallback_tasks
            else:
                R.print_error(f"Planning stopped: {plan_error}")
                return list(state.plan_items or [])
        else:
            tasks = _parse_architect_plan(arch_res.get("final_text") or "", clean_task)
        state.plan_items = tasks
        if hasattr(state, "auto_checkpoint"):
            state.auto_checkpoint()
        _ui_render_plan(tasks)
        return tasks
    finally:
        set_active_file_ledger(prev_ledger)


@serialized_turn
def run_verify_command(scope_text: str, state: SessionState, client: WSAClient) -> Dict[str, Any]:
    """Run independent `verifier` subagent on modified files or explicit scope without mutating code."""
    ledger = getattr(state, "file_ledger", None)
    if not isinstance(ledger, FileContextLedger):
        ledger = FileContextLedger(state.project_root)
        state.file_ledger = ledger
    prev_ledger = set_active_file_ledger(ledger)

    try:
        targets = sorted(state.written_files)
        scope_note = scope_text.strip() if scope_text and scope_text.strip() else (
            ", ".join(targets[:10]) if targets else "entire active repository"
        )
        _ui_stage_banner("verifier", f"Running independent QA verification on: {scope_note}")
        ver_pkt = build_context_packet(
            project_root=state.project_root,
            project_type=getattr(state, "project_type", "unknown"),
            ledger=ledger,
            decisions=getattr(state, "decisions", None),
            plan_items=getattr(state, "plan_items", None),
            written_files=targets,
            verified_files=sorted(state.verified_files),
            design_concepts=getattr(state, "approved_design_concepts", None),
            extra_notes=f"Verification scope requested: {scope_note}",
        )
        ver_res = _run_role_agent(
            role="verifier",
            prompt=(
                f"Independently verify: {scope_note}.\n"
                "Run pytest / syntax checks (`py_compile`, `node --check`), targeted runtime checks, "
                "and inspect modified files. End with your strict JSON pass/fail verdict block."
            ),
            state=state,
            client=client,
            context_packet=ver_pkt,
            max_rounds=24,
        )
        verdict = _parse_verifier_verdict(ver_res.get("final_text") or "", ver_res)
        if verdict["verdict"] == "pass":
            ledger.mark_verified(targets)
            state.verified_files.update(targets)
            R.print_success(f"Verifier PASSED: {verdict.get('summary') or 'All checks clean.'}")
        else:
            R.print_error(f"Verifier FAILED: {verdict.get('summary') or 'See failure report below.'}")
            for fail in verdict.get("failures") or []:
                if isinstance(fail, dict):
                    R.print_warn(f"  - {fail.get('file', '?')}: {fail.get('issue', '')}")
        if hasattr(state, "auto_checkpoint"):
            state.auto_checkpoint()
        return verdict
    finally:
        set_active_file_ledger(prev_ledger)


def spawn_scoped_subagent(
    *,
    role: str,
    task: str,
    owned_files: Optional[List[str]] = None,
    acceptance: str = "",
) -> str:
    """Runtime executor invoked by `spawn_subagent` tool inside an active session turn."""
    clean_role = str(role or "explorer").strip().lower()
    if clean_role not in ROLE_ALLOWED_TOOLS:
        return f"[Error] Invalid subagent role '{role}'. Choose one of: explorer, architect, coder, verifier."
    if _get_subagent_depth() >= 1:
        return "[Scope Error] Nested subagent spawning beyond depth 1 is disabled to prevent runaway delegation."

    state, client = _ACTIVE_DELEGATION_CTX.get()
    if state is None or client is None:
        return "[Error] No active parent session/client bound for spawn_subagent."

    ledger = getattr(state, "file_ledger", None)
    if not isinstance(ledger, FileContextLedger):
        ledger = FileContextLedger(state.project_root)
        state.file_ledger = ledger

    owned = [_normalize_rel_path(p) for p in (owned_files or []) if str(p or "").strip()]
    if clean_role == "coder" and not owned:
        return "[Scope Error] Coder subagents require explicit owned_files; inspect and assign the target files first."
    pkt = build_context_packet(
        project_root=state.project_root,
        project_type=getattr(state, "project_type", "unknown"),
        ledger=ledger,
        decisions=getattr(state, "decisions", None),
        plan_items=getattr(state, "plan_items", None),
        written_files=sorted(state.written_files),
        verified_files=sorted(state.verified_files),
        focus_files=owned,
        design_concepts=getattr(state, "approved_design_concepts", None),
        extra_notes=(
            (f"Assigned owned_files: {', '.join(owned)}\n" if owned else "")
            + (f"Acceptance criteria: {acceptance}\n" if acceptance else "")
        ),
    )

    depth_token = _DELEGATION_DEPTH.set(_get_subagent_depth() + 1)
    try:
        _task_lines = str(task or "").strip().splitlines()
        _ui_stage_banner(clean_role, _task_lines[0][:80] if _task_lines else "(no task description)")
        res = _run_role_agent(
            role=clean_role,
            prompt=task,
            state=state,
            client=client,
            context_packet=pkt,
            max_rounds=32,
            label=clean_role,
            owned_files=owned if clean_role == "coder" and owned_files is not None else None,
        )
        if res.get("written_files"):
            state.written_files.update(res["written_files"])
            for wf in res["written_files"]:
                state.verified_files.discard(wf)
        return json.dumps(
            {
                "ok": res.get("ok") is True,
                "role": clean_role,
                "written_files": res.get("written_files", []),
                "verified_after_last_edit": res.get("verified_after_last_edit", False),
                "aborted_reason": str(res.get("aborted_reason") or ""),
                "summary": str(res.get("final_text") or "")[:3000],
            },
            ensure_ascii=False,
        )
    finally:
        _DELEGATION_DEPTH.reset(depth_token)


def _recover_orchestrated_stage_limit(
    state: SessionState,
    client: WSAClient,
    failed_res: Dict[str, Any],
    *,
    pending_goal: str = "",
    stage_label: str = "stage",
) -> bool:
    """Handle interactive account-switch recovery when an orchestrated role stage hits limit."""
    if not isinstance(failed_res, dict) or not failed_res.get("limit_exhausted"):
        return False
    q_list = list(getattr(state, "multiagent_queue", []) or [])
    is_multi = getattr(state, "agent_mode", "singleagent") == "multiagent" and bool(q_list)
    reason = str(failed_res.get("aborted_reason") or "usage limit reached")
    saved_ckpt = _preserve_workflow_state_and_context(
        state,
        persist_to_state=True,
        pending_goal=pending_goal,
        record_pending_goal=False,
    )
    if is_multi:
        R.print_warn(f"All queued agents reached their account limits during {stage_label} ({reason[:120]}).")
    else:
        R.print_warn(
            f"{R.friendly_model_name(getattr(state, 'model', 'gemini'))} account limit reached during {stage_label} ({reason[:120]})."
        )
    R.print_info(
        "Current workflow state & context preserved automatically"
        + (f" ({saved_ckpt})." if saved_ckpt else ".")
    )
    choice = "single" if is_multi else _offer_limit_multiagent(state, client, getattr(state, "model", ""))
    if choice == "switch":
        _reset_provider_chats_for_account_change(
            state, client, getattr(state, "session_id", None),
            [state.model], clear_roles=True, refresh_health=True,
        )
        state._force_new_chat_next = True
        return True
    wants_continue = choice != "stop" and _prompt_all_agents_exhausted(
        state, model_name=getattr(state, "model", ""), is_multiagent=is_multi,
    )
    target_provs = list(q_list) if (is_multi and q_list) else [getattr(state, "model", "gemini")]
    if wants_continue and _wait_for_account_switch_countdown(ACCOUNT_SWITCH_WAIT_SECS):
        if is_multi and q_list:
            state.multiagent_index = 0
            if hasattr(state, "set_model"):
                state.set_model(q_list[0])
        _reset_provider_chats_for_account_change(
            state,
            client,
            getattr(state, "session_id", None),
            target_provs,
            clear_roles=True,
            refresh_health=True,
        )
        return True
    _reset_provider_chats_for_account_change(
        state,
        client,
        getattr(state, "session_id", None),
        target_provs,
        clear_roles=True,
        refresh_health=False,
    )
    state._force_new_chat_next = True
    saved_stop = _preserve_workflow_state_and_context(
        state,
        persist_to_state=True,
        pending_goal=pending_goal,
        record_pending_goal=True,
    )
    R.print_info(
        "Context preserved, stopping workflow..."
        + (f" (saved: {saved_stop})" if saved_stop else "")
    )
    return False


def _prompt_user_for_orchestrator_decision(
    stage_label: str,
    decision_info: Dict[str, Any],
    state: SessionState,
    default_action: str = "continue",
    input_fn: Optional[Callable[[str], str]] = None,
) -> Dict[str, Any]:
    """Prompt the user dynamically when an AI stage/task raises an issue or asks for confirmation."""
    import sys
    from rich.markup import escape
    from rich.panel import Panel

    cb = getattr(state, "approval_callback", None)
    if cb is not None:
        try:
            req = {
                "tool": "dynamic_checkpoint",
                "stage": stage_label,
                "summary": decision_info.get("summary", ""),
                "options": decision_info.get("options", []),
                "type": decision_info.get("type", "confirmation"),
            }
            res = cb(req)
            if isinstance(res, dict) and res.get("action"):
                return res
            elif res is True:
                return {"action": "continue", "response": ""}
            elif res is False:
                return {"action": "abort", "response": "Declined by user"}
        except Exception:
            pass

    is_interactive = (
        input_fn is not None
        or (sys.stdin is not None and sys.stdin.isatty() and sys.stdout is not None and sys.stdout.isatty())
    )
    if not is_interactive:
        return {"action": default_action, "response": ""}

    try:
        R._release_console_live(R.console)
        R.sync_theme()
    except Exception:
        pass

    prompt_type = decision_info.get("type", "confirmation")
    border_style = R.Theme.WARN if prompt_type == "issue" else R.Theme.ACCENT
    title = f"Dynamic Checkpoint · {stage_label}"

    body_lines = [
        f"[bold {R.Theme.PRIMARY}]{escape(stage_label)}[/]",
        "",
        escape(decision_info.get("summary", "")),
    ]
    options = decision_info.get("options") or []
    if options:
        body_lines.append("")
        body_lines.append(f"[bold {R.Theme.DIM}]Detected Options:[/{R.Theme.DIM}]")
        for idx, opt in enumerate(options, 1):
            body_lines.append(f"  [{R.Theme.ACCENT}]{idx}.[/] {escape(opt)}")

    body_lines.append("")
    body_lines.append(
        f"[{R.Theme.DIM}]Controls:[/] "
        f"[bold {R.Theme.PRIMARY}]\\[Enter][/] Continue default  "
        f"[bold {R.Theme.ACCENT}]\\[r][/] Retry  "
        f"[bold {R.Theme.ACCENT}]\\[s][/] Skip  "
        f"[bold {R.Theme.WARN}]\\[a][/] Abort  "
        f"[bold {R.Theme.PRIMARY}]or type your instructions/answer directly[/]"
    )

    try:
        R.console.print()
        R.console.print(
            Panel(
                "\n".join(body_lines),
                title=f"[bold {border_style}]{title}[/]",
                border_style=border_style,
                padding=(1, 2),
            )
        )
    except Exception:
        print(f"\n--- {title} ---")
        print(decision_info.get("summary", ""))

    try:
        prompt_str = f"  [{R.Theme.PRIMARY}]Your decision / answer[/] [{R.Theme.DIM}](Enter to continue)[/]: "
        if input_fn:
            ans = input_fn(prompt_str).strip()
        else:
            ans = R.console.input(prompt_str).strip()
    except (EOFError, KeyboardInterrupt):
        return {"action": "abort", "response": "Aborted by user"}

    if not ans:
        return {"action": default_action, "response": ""}
    low = ans.lower().strip()
    if low in ("c", "continue"):
        return {"action": "continue", "response": ""}
    if low in ("s", "skip"):
        return {"action": "skip", "response": ""}
    if low in ("a", "abort", "q", "quit", "stop"):
        return {"action": "abort", "response": "Aborted by user"}
    if low in ("r", "retry"):
        try:
            extra = R.console.input(f"  [{R.Theme.PRIMARY}]Optional retry instructions[/] [{R.Theme.DIM}](Enter for none)[/]: ").strip()
        except (EOFError, KeyboardInterrupt):
            extra = ""
        return {"action": "retry", "response": extra}

    if low.isdigit() and options and 1 <= int(low) <= len(options):
        selected_opt = options[int(low) - 1]
        return {"action": "answer", "response": selected_opt}

    return {"action": "answer", "response": ans}


def _prompt_user_on_task_issue(
    task_item: Dict[str, Any],
    issue: str,
    state: SessionState,
) -> Dict[str, Any]:
    """Prompt the user dynamically when a DAG task encounters an issue instead of blindly forcing next task."""
    issue_decision = {
        "type": "issue",
        "summary": f"Task [{task_item['id']}] '{task_item['title']}' encountered an issue:\n{issue}",
        "options": [
            "Continue to next task (ignore issue and proceed)",
            "Retry this task with your custom instructions",
            "Skip this task cleanly (unblock dependent tasks)",
            "Abort workflow cleanly (preserve state and stop)",
        ],
    }
    return _prompt_user_for_orchestrator_decision(
        f"Task [{task_item['id']}] Issue",
        issue_decision,
        state,
        default_action="continue",
    )


@serialized_turn
def run_orchestrated_turn(
    user_input: str,
    state: SessionState,
    client: WSAClient,
    *,
    reasons: Optional[List[str]] = None,
    skill_appointment: Optional[SkillAppointment] = None,
    resume_saved_plan: bool = False,
) -> Dict[str, Any]:
    """
    Execute a full adaptive multi-role pipeline:
      1) Explorer recon (read-only)
      2) Architect task DAG (`state.plan_items`)
      3) Scoped Coder slice execution (sequential active relay by default, or optional dual-lane)
      3.5) Automatic Post-Build Website Security Audit & Hardening pass (when designing/building websites or security requested)
      4) Independent Verifier pass + bounded targeted repair loop (up to 2 fix cycles)
      5) Clean completion summary saved to main `state.messages`.
    """
    reason_str = f" ({', '.join(reasons)})" if reasons else ""
    _ui_stage_banner("orchestrator", f"Engaging scoped 4-role build pipeline{reason_str}")

    appointment = (
        skill_appointment
        if isinstance(skill_appointment, SkillAppointment)
        else analyze_prompt_skills(user_input)
    )
    if appointment.skills or appointment.requires_security_pass:
        R.print_skill_appointment(appointment)

    loaded_by_chat: Dict[Tuple[str, str], Set[str]] = {}

    def _stage_chat_key(stage_role: str, sess_ov: Optional[str], prov: str) -> str:
        c_url = state.get_role_chat_url(stage_role, model=prov) if hasattr(state, "get_role_chat_url") else ""
        return str(c_url or sess_ov or stage_role)

    def _run_stage(**kwargs):
        stage_role = str(kwargs.get("role") or "")
        stage_label = str(kwargs.get("label") or "")
        owned_arg = list(kwargs.get("owned_files") or ())
        sess_ov = kwargs.get("session_id_override")
        is_fresh = bool(kwargs.get("new_chat_override") is True or getattr(state, "_force_new_chat_next", False))
        cur_prov = str(getattr(state, "model", None) or getattr(state, "selected_model", "gemini") or "gemini")
        cur_key = (cur_prov, _stage_chat_key(stage_role, sess_ov, cur_prov))
        already_in_chat = set() if is_fresh else set(loaded_by_chat.get(cur_key, set()))
        if stage_role == "security":
            sec_appt = SkillAppointment(
                skills=appointment.security_skills or ("security-guardrails",),
                categories=("Website Security",),
                matched_cues=("post-build security pass",),
                requires_security_pass=False,
            )
            directive = skill_read_directive(
                sec_appt,
                already_loaded=already_in_chat,
                include_security_note=False,
            )
            if directive:
                kwargs["prompt"] = directive + "\n\n" + kwargs["prompt"]
            kwargs["skill_appointment"] = sec_appt
            stage_res = _run_role_agent(**kwargs)
        else:
            stage_skills = _select_stage_skills(stage_role, owned_arg, appointment, stage_label=stage_label)
            if stage_label.startswith("repair#"):
                extras = [s for s in ("systematic-debugging", "engineering-workflow") if s not in stage_skills]
                if extras:
                    stage_skills = (*stage_skills, *extras)[:4]
            stage_appt = SkillAppointment(
                skills=stage_skills,
                categories=appointment.categories,
                matched_cues=appointment.matched_cues,
                requires_security_pass=appointment.requires_security_pass,
                security_skills=appointment.security_skills,
                ai_recommended=appointment.ai_recommended,
                is_website_build=appointment.is_website_build,
            )
            directive = skill_read_directive(
                stage_appt,
                already_loaded=already_in_chat,
                include_security_note=stage_role in ("architect", "coder"),
            )
            if directive:
                kwargs["prompt"] = directive + "\n\n" + kwargs["prompt"]
            kwargs["skill_appointment"] = stage_appt
            stage_res = _run_role_agent(**kwargs)
        res_prov = str((stage_res or {}).get("model") or getattr(state, "model", cur_prov) or cur_prov)
        res_chat = str((stage_res or {}).get("chat_url") or _stage_chat_key(stage_role, sess_ov, res_prov))
        skills_read = (stage_res or {}).get("skills_read") or ()
        if skills_read:
            loaded_by_chat.setdefault((res_prov, res_chat), set()).update(skills_read)
        return stage_res

    def _run_stage_with_recovery(
        stage_args: Dict[str, Any],
        *,
        stage_label: str,
        recovery_action: str,
        lock: Optional[threading.Lock] = None,
    ) -> Dict[str, Any]:
        """Run a stage with provider-limit recovery and 1-time fresh-chat budget-poison recovery."""
        cur_args = dict(stage_args)
        base_prompt = str(cur_args.get("prompt") or "")
        poison_retried = False
        while True:
            if lock is not None:
                with lock:
                    stage_res = _run_stage(**cur_args)
            else:
                stage_res = _run_stage(**cur_args)
            if _recover_orchestrated_stage_limit(state, client, stage_res, pending_goal=user_input, stage_label=stage_label):
                continue
            if (
                not poison_retried
                and not stage_res.get("limit_exhausted")
                and not _is_interrupted_res(stage_res)
                and stage_res.get("aborted_reason") != "permission_denied"
                and _has_budget_poison(stage_res)
            ):
                poison_retried = True
                R.print_warn(f"{stage_label}: hallucinated tool exhaustion — retrying once in the SAME chat (preserving conversation context).")
                cur_args = dict(
                    cur_args,
                    prompt=(
                        f"Session continuation: {recovery_action}\n\n{base_prompt}"
                    ),
                )
                continue
            return stage_res

    ledger = getattr(state, "file_ledger", None)
    if not isinstance(ledger, FileContextLedger):
        ledger = FileContextLedger(state.project_root)
        state.file_ledger = ledger

    prev_ledger = set_active_file_ledger(ledger)
    state_lock = threading.Lock()
    relay_seq_lock = threading.Lock()
    all_written: Set[str] = set()

    try:
        saved_plan = [
            dict(t)
            for t in (getattr(state, "plan_items", None) or [])
            if isinstance(t, dict) and str(t.get("id") or "").strip()
        ]
        can_resume_dag = bool(
            resume_saved_plan
            and saved_plan
            and any(t.get("status") == "done" for t in saved_plan)
            and any(t.get("status") != "done" for t in saved_plan)
        )
        if can_resume_dag:
            explorer_summary = "Resumed from saved checkpoint (upstream Explorer & completed DAG tasks preserved on disk)."
            arch_blueprint = str(getattr(state, "architecture_blueprint", "") or "")
            tasks = []
            for item in saved_plan:
                it_copy = dict(item)
                if it_copy.get("status") != "done":
                    it_copy["status"] = "pending"
                tasks.append(it_copy)
            state.plan_items = tasks
            all_written.update(getattr(state, "written_files", set()) or set())
            R.print_info(
                f"Resuming saved orchestrated plan ({sum(1 for t in tasks if t.get('status') == 'done')}/{len(tasks)} task(s) already completed)…"
            )
            _ui_render_plan(tasks)
        else:
            # ── Stage 1: Explorer ───────────────────────────────────────────────
            _ui_stage_banner("explorer", "Deep-researching domain, visual/system architecture & workspace structure…")
            exp_pkt = build_context_packet(
                project_root=state.project_root,
                project_type=getattr(state, "project_type", "unknown"),
                ledger=ledger,
                decisions=getattr(state, "decisions", None),
                written_files=sorted(state.written_files),
                verified_files=sorted(state.verified_files),
                turn_digest=getattr(state, "turn_digest", None),
                design_concepts=getattr(state, "approved_design_concepts", None),
                extra_notes=f"Primary user objective:\n{user_input[:4000]}",
            )
            while True:
                exp_res = _run_stage(
                    role="explorer",
                    prompt=(
                        f"Perform deep upfront research and read-only reconnaissance for this build/engineering task:\n{user_input}\n\n"
                        "1. Read appointed WSA skills first (`read_skill`), then inspect directory tree (`list_dir`/`glob_files`), "
                        "relevant entrypoints (`get_file_outline`), and test/UI setup. When auditing/upgrading an existing website, you may call `visual_inspect` read-only during recon to capture baseline defects.\n"
                        "2. Read all relevant files, interfaces, shared state, and call sites thoroughly to map dependencies and edge cases.\n"
                        "3. Synthesize a Deep Research & Architecture Brief:\n"
                        "   - For backend/system work: exact file paths, symbol signatures, schemas, data-flow invariants, error/concurrency/timeout boundaries, OWASP security trust boundaries, and verification commands.\n"
                        "   - For toolchain & dependencies: review the binding Toolchain Directive (or call `detect_toolchain`), confirm the best-fit language/runtime per layer (explicit user language > existing project manifests > capability fit: Node.js + TypeScript + Vite for new websites & 3D sites — never lazy vanilla `js/*.js`; Rust/Go/Python/PHP/C#/Java/Ruby/Swift/Dart/Elixir/Zig for backend/systems/data), and note any missing runtime (`install_runtime`) or library (`install_dependencies`).\n"
                        "   - For debugging/bug-fixing: trace full input->state->failure dataflow to the true root cause and `search_files` for all sibling call sites sharing the same bug class.\n"
                        "   - For normal (non-3D) websites & web apps: lock a studio-grade Obsidian-Black & Crisp White editorial direction (`#090A0D` obsidian canvas, `#111318`/`#161920` elevated surfaces, `1px solid rgba(255,255,255,0.08)` hairlines, `#F5F6F8` crisp off-white primary ink, `#8E95A5` muted slate, `#F5F6F8` primary CTA with `#090A0D` dark ink, exposed architectural hairline grids, real interactive controls, zero purple/neon gradients or emoji slop) unless a light theme is requested.\n"
                        "   - For 3D websites: lock seamless unified background/fog/surface palette continuity (`scene.background` + `FogExp2` + CSS `--bg` with zero harsh two-tone horizon splits), sculptural multi-part 3D/shader forms (NEVER cheap 'Saturn-ring + sphere' primitives), asymmetric 3D focal safe-zone away from copy, and frosted surface backdrops (`backdrop-filter: blur(16px)` + alpha >= 0.78)."
                    ),
                    state=state,
                    client=client,
                    context_packet=exp_pkt,
                    max_rounds=24,
                )
                if _recover_orchestrated_stage_limit(state, client, exp_res, pending_goal=user_input, stage_label="explorer"):
                    continue
                break
            if _is_interrupted_res(exp_res):
                R.print_warn("Orchestration interrupted during Explorer stage — halting remaining stages.")
                return _interrupted_orchestration_result("explorer")
            if not exp_res.get("ok", False):
                return _failed_orchestration_result("explorer", str(exp_res.get("aborted_reason") or "incomplete"))
            explorer_summary = str(exp_res.get("final_text") or "").strip()
            ai_exp_dec = _detect_ai_confirmation_or_issue(explorer_summary)
            if ai_exp_dec and not exp_res.get("tool_calls_count"):
                u_choice = _prompt_user_for_orchestrator_decision("Explorer Reconnaissance", ai_exp_dec, state)
                if u_choice["action"] == "abort":
                    return _interrupted_orchestration_result("explorer")
                elif u_choice["action"] in ("answer", "retry"):
                    resp_txt = u_choice.get("response") or "Proceed with default."
                    guidance = f"\n\n[User Decision & Guidance from Explorer]:\n{resp_txt}"
                    explorer_summary += guidance
                    user_input += guidance
                    if hasattr(state, "decisions"):
                        state.decisions.append(resp_txt[:240])

            # ── Stage 2: Architect ──────────────────────────────────────────────
            _ui_stage_banner("architect", "Designing detailed file-by-file architecture blueprint & dependency DAG…")
            arch_exp_cap = 2400 if _max_web_prompt_chars_for_model(getattr(state, "model", None)) < MAX_WEB_PROMPT_CHARS else 6000
            arch_pkt = build_context_packet(
                project_root=state.project_root,
                project_type=getattr(state, "project_type", "unknown"),
                ledger=ledger,
                decisions=getattr(state, "decisions", None),
                written_files=sorted(state.written_files),
                turn_digest=getattr(state, "turn_digest", None),
                design_concepts=getattr(state, "approved_design_concepts", None),
                extra_notes=f"Explorer Reconnaissance Findings:\n{explorer_summary[:arch_exp_cap]}",
            )
            while True:
                arch_res = _run_stage(
                    role="architect",
                    prompt=(
                        f"Perform deep architectural thinking and design a complete file-by-file system & visual architecture plus dependency-ordered task DAG to fulfill:\n{user_input}\n\n"
                        "1. First write a high-density `### Deep Architecture & File Blueprint` defining:\n"
                        "   - Toolchain & Dependency Blueprint (binding): lock the chosen language/runtime per layer with a 1-line justification (explicit user language > existing project stack > capability fit; for new websites & 3D sites on a Node.js host, MANDATORY Node.js + TypeScript + Vite with `package.json`, `tsconfig.json`, `vite.config.ts`, `src/**/*.ts` — never lazy vanilla `js/*.js` or Python-generated HTML dumps), native verification commands (`run_tests`, `npx tsc --noEmit`, `npx vite build --base=./`, `cargo check`, `go vet`, `php -l`, `py_compile`), and any `install_runtime` / `install_dependencies` step the first coder slice must run.\n"
                        "   - File-by-File Topology: every file to create/edit, its exact responsibility, exported/imported symbols, schemas/types, DOM/API hooks, and shared state contracts.\n"
                        "   - Backend, Debugging & Security Invariants: root-cause + sibling-callsite fix targets, schema/input validation, parameterized queries, auth/RBAC/XSS/CSRF/link hardening, error boundaries, and resource cleanup.\n"
                        "   - Visual & UI Architecture: for normal (non-3D) websites, freeze the Obsidian-Black & Crisp White token system (`--bg: #090A0D`, `--surface: #111318`, `--surface-2: #161920`, `1px` `rgba(255,255,255,0.08)` hairlines, `--text: #F5F6F8`, off-white primary CTA `#F5F6F8` with `#090A0D` dark ink, architectural hairline bento grid, and real interactive state transitions with zero AI slop). For 3D websites, freeze unified background + `FogExp2` + CSS `--bg` tonal continuity (zero harsh horizon cuts), cohesive multi-part sculptural/shader 3D design (ban crude 'Saturn-ring + sphere + cone' primitives), asymmetric 3D vs typography safe zones, and frosted translucent surfaces (`backdrop-filter: blur(16px)` + alpha >= 0.78).\n"
                        "2. Then output the dependency-ordered JSON task array inside ```json ... ``` with non-empty explicit `owned_files` for real edits, `description` (including file contract), and `acceptance` "
                        "(NEVER emit a standalone read-only `owned_files: []` baseline audit blocker; include a final visual art-direction critique & polish task with `\"ui\": true` and `owned_files` for UI/website builds)."
                    ),
                    state=state,
                    client=client,
                    context_packet=arch_pkt,
                    max_rounds=16,
                )
                if _recover_orchestrated_stage_limit(state, client, arch_res, pending_goal=user_input, stage_label="architect"):
                    continue
                break
            if _is_interrupted_res(arch_res):
                R.print_warn("Orchestration interrupted during Architect stage — halting before execution.")
                return _interrupted_orchestration_result("architect")
            if not arch_res.get("ok", False):
                return _failed_orchestration_result("architect", str(arch_res.get("aborted_reason") or "incomplete"))
            arch_raw_text = str(arch_res.get("final_text") or "")
            ai_arch_dec = _detect_ai_confirmation_or_issue(arch_raw_text)
            if ai_arch_dec and not arch_res.get("tool_calls_count") and not _extract_json_block(arch_raw_text, list):
                u_choice = _prompt_user_for_orchestrator_decision("Architect Blueprint", ai_arch_dec, state)
                if u_choice["action"] == "abort":
                    return _interrupted_orchestration_result("architect")
                elif u_choice["action"] in ("answer", "retry"):
                    resp_txt = u_choice.get("response") or "Proceed with default."
                    guidance = f"\n\n[User Architectural Directive]:\n{resp_txt}"
                    user_input += guidance
                    arch_raw_text += guidance
            arch_blueprint = _extract_architect_blueprint(arch_raw_text)
            if arch_blueprint:
                try:
                    state.architecture_blueprint = arch_blueprint
                except Exception:
                    pass
            plan_error = _architect_plan_error(arch_raw_text)
            if plan_error:
                fallback_tasks = _parse_architect_plan(arch_raw_text, user_input)
                if fallback_tasks and any(t.get("owned_files") for t in fallback_tasks):
                    R.print_warn(f"Architect plan had minor schema warning ({plan_error}); auto-healed {len(fallback_tasks)} tasks.")
                    tasks = fallback_tasks
                else:
                    return _failed_orchestration_result("architect", plan_error)
            else:
                tasks = _parse_architect_plan(arch_raw_text, user_input)
            state.plan_items = tasks
            if hasattr(state, "auto_checkpoint"):
                state.auto_checkpoint()
            _ui_render_plan(tasks)

        # ── Stage 3: Scoped Coder Execution (Sequential; parallel fan-out disabled) ──
        live_relays = _discover_live_relays(client)
        # Threading-based dual-lane fan-out is disabled by design. Two blockers:
        #   1. Approved shell commands mutate shared process state (background
        #      process registry, ports, Rich console), so lanes cannot be isolated.
        #   2. execute_agent_loop is @serialized_turn; pool threads would block on
        #      _turn_lock while the orchestrator blocks on their futures — deadlock.
        # Parallelism here requires process-level isolation (separate roots), not
        # threads sharing a process-global project root.
        if getattr(state, "dual_lane", False) and len(live_relays) >= 2:
            R.print_warn("Dual-lane execution is serialized: shell tools require isolated workspaces before safe parallel execution.")

        completed_ids: Set[str] = {str(t["id"]) for t in tasks if t.get("status") == "done"}
        worker_failures: List[Dict[str, str]] = []
        task_summaries: List[str] = [
            f"- [{t['id']}] {t.get('title', '')} -> completed in prior checkpoint; ok=True"
            for t in tasks
            if t.get("status") == "done"
        ]

        def _execute_task_slice(
            task_item: Dict[str, Any],
            *,
            relay_id: Optional[str] = None,
        ) -> Tuple[Dict[str, Any], Dict[str, Any]]:
            tid = task_item["id"]
            owned = list(task_item.get("owned_files") or [])
            tight_model = _max_web_prompt_chars_for_model(getattr(state, "model", None)) < MAX_WEB_PROMPT_CHARS
            with state_lock:
                task_item["status"] = "in_progress"
                prior_notes = "\n".join(task_summaries[-4:])[:1200] if tight_model else "\n".join(task_summaries[-8:])
            exp_cap = 1400 if tight_model else 3500
            bp_cap = 1200 if tight_model else 2600
            req_cap = 1500 if tight_model else 4000
            bp_section = (
                f"Architecture & File Blueprint:\n{arch_blueprint[:bp_cap]}\n\n"
                if arch_blueprint
                else ""
            )
            desc_extra = (
                f"Description: {task_item['description']}\n"
                if (not tight_model and task_item.get("description"))
                else ""
            )
            pkt = build_context_packet(
                project_root=state.project_root,
                project_type=getattr(state, "project_type", "unknown"),
                ledger=ledger,
                decisions=getattr(state, "decisions", None),
                plan_items=tasks,
                written_files=sorted(state.written_files | all_written),
                verified_files=sorted(state.verified_files),
                focus_files=owned,
                turn_digest=getattr(state, "turn_digest", None),
                design_concepts=getattr(state, "approved_design_concepts", None),
                extra_notes=(
                    bp_section
                    + f"Explorer Findings:\n{explorer_summary[:exp_cap]}\n\n"
                    + (f"Completed Prior Task Results:\n{prior_notes}\n\n" if prior_notes else "")
                    + f"Assigned Task [{tid}]: {task_item['title']}\n"
                    + desc_extra
                    + f"Owned files scope: {', '.join(owned) if owned else '(files required for this task)'}\n"
                    + f"Acceptance criteria: {task_item.get('acceptance', '')}"
                ),
            )
            upstream_files = _collect_upstream_contract_files(task_item, tasks, all_written, owned)
            upstream_line = (
                "- Upstream Contract Files (MANDATORY: read_file their exports, CSS tokens like --bg, GLSL attributes/uniforms, "
                "and option signatures BEFORE writing code so everything matches 100% verbatim): "
                + ", ".join(upstream_files)
                + "\n"
                if upstream_files
                else ""
            )
            desc_text = f"Task Description:\n{task_item['description']}\n\n" if task_item.get("description") else ""
            has_downstream_ui = any(
                t.get("id") != tid
                and t.get("status") not in ("done", "failed")
                and (
                    bool(t.get("ui"))
                    or any(
                        _SLICE_UI_RE.search(str(p)) or _SLICE_3D_RE.search(str(p))
                        for p in (t.get("owned_files") or ())
                    )
                )
                for t in tasks
            )
            defer_slice_note = (
                " Intermediate DAG slice: verify your owned files with syntax/runtime checks "
                "(e.g. `node --check`, `py_compile`, `pytest`); full-page `visual_inspect` "
                "contrast/header/palette acceptance is enforced once downstream UI/stage slices complete."
                if has_downstream_ui
                else ""
            )
            task_guidance = (
                "Think deeply about edge cases and dependencies before editing. Implement any requested deliverables "
                "completely within the assigned scope. Read existing targets thoroughly before editing "
                "and use `write_file` for new modules. For verification-only tasks, run the requested checks. "
                "Verify the acceptance criteria thoroughly and summarize the observed results. "
                "You have full multi-round tool execution available for this slice (never claim a 0-call tool budget)."
                + defer_slice_note
            )
            worker_prompt = (
                f"Execute task `{tid}`: {task_item['title']}\n"
                f"{desc_text}"
                f"Overall User Request:\n{user_input[:req_cap]}\n\n"
                f"Strict Scope:\n- Owned files: {', '.join(owned) if owned else 'only files required for this task'}\n"
                f"{upstream_line}"
                f"- Acceptance: {task_item.get('acceptance', 'Passes verification checks cleanly')}\n\n"
                f"{task_guidance}"
            )
            if hasattr(state, "resolve_stage_session_id"):
                session_override = state.resolve_stage_session_id("coder")
            else:
                session_override = state.role_session_id("coder")
            worker_args = dict(
                role="coder",
                prompt=worker_prompt,
                state=state,
                client=client,
                context_packet=pkt,
                max_rounds=48,
                relay_id_override=relay_id,
                session_id_override=session_override,
                label=f"coder:{tid}",
                owned_files=owned or None,
            )
            if has_downstream_ui:
                worker_args["defer_visual_gate"] = True
            res = _run_stage(**worker_args)
            reason = str(res.get("aborted_reason") or "")
            if (
                not res.get("ok") and not res.get("limit_exhausted")
                and res.get("tool_calls_count") == 0 and not res.get("written_files")
                and re.search(r"DOM relay timeout \(\d+s\) waiting for the .+? tab to finish answering", reason)
            ):
                R.print_warn(f"{tid}: browser response timed out before any tool calls. Retrying this task once.")
                res = _run_stage(**worker_args)

            from .agent import _looks_like_fake_tool_request

            wf_accum: List[str] = list(res.get("written_files") or [])
            initial_reason = str(res.get("aborted_reason") or "")
            has_zero_tools = "tool_calls_count" in res and res.get("tool_calls_count") == 0
            final_text = str(res.get("final_text") or "")
            ai_coder_dec = _detect_ai_confirmation_or_issue(final_text)
            if ai_coder_dec and not wf_accum and has_zero_tools:
                u_choice = _prompt_user_for_orchestrator_decision(
                    f"Task [{tid}] {task_item['title']}",
                    ai_coder_dec,
                    state,
                )
                if u_choice["action"] == "abort":
                    res = dict(res, ok=False, aborted_reason="aborted_by_user")
                    return task_item, res
                elif u_choice["action"] == "skip":
                    task_item["status"] = "skipped"
                    res = dict(res, ok=True, skipped=True, written_files=[], final_text=f"Task skipped by user: {final_text}")
                    return task_item, res
                elif u_choice["action"] in ("answer", "retry"):
                    guidance = u_choice.get("response") or "Please proceed with implementation."
                    retry_args = dict(worker_args, prompt=(
                        f"{worker_prompt}\n\n[User Guidance & Instructions]:\n{guidance}\n\n"
                        "Please proceed with the implementation using the above guidance."
                    ))
                    res = _run_stage(**retry_args)
                    wf_accum = sorted(set(wf_accum) | set(res.get("written_files") or []))
                    final_text = str(res.get("final_text") or "")
                    has_zero_tools = "tool_calls_count" in res and res.get("tool_calls_count") == 0
            budget_poisoned = _has_budget_poison(res)
            fake_tool_prose = _looks_like_fake_tool_request(res.get("final_text"))
            is_mutating_slice = bool(owned) and not _is_verification_task(task_item)
            missing_owned = _missing_required_owned_files(state.project_root, task_item)
            needs_fresh_chat = (
                not res.get("limit_exhausted")
                and not _is_interrupted_res(res)
                and initial_reason != "permission_denied"
                and (
                    budget_poisoned
                    or (has_zero_tools and not wf_accum and (bool(missing_owned) or is_mutating_slice))
                    or (is_mutating_slice and not wf_accum and fake_tool_prose)
                )
            )
            if needs_fresh_chat:
                # Keep the user's pinned web chat: it already holds the plan, approved concept image,
                # and prior task context. Switching to a fresh chat forces re-sending everything.
                R.print_warn(
                    f"{tid}: web chat stalled/hallucinated tool exhaustion — retrying once in the SAME chat "
                    "(keeping your existing conversation context)."
                )
                if wf_accum and not missing_owned:
                    recovery_note = (
                        f"Fresh session continuation for `{tid}`: files already created on disk "
                        f"({', '.join(wf_accum)}). Please run a verification check (`node --check`, `node -e`, "
                        "`py_compile`, `pytest`, or `visual_inspect`) on them and summarize the observed results."
                    )
                else:
                    target_list = ", ".join(missing_owned or owned) or tid
                    state_msg = (
                        "the following deliverables are not on disk yet"
                        if missing_owned
                        else "no edits were written yet to the assigned owned files"
                    )
                    recovery_note = (
                        f"Fresh session continuation for `{tid}`: {state_msg}: "
                        f"{target_list}. Emit fenced ```tool_call JSON blocks (`read_file` / `patch_file` / `write_file`) now — never say tools are 'requested' or 'in flight' without the actual ```tool_call blocks."
                    )
                retry_args = dict(worker_args, prompt=f"{recovery_note}\n\n{worker_prompt}")
                res = _run_stage(**retry_args)
                wf_accum = sorted(set(wf_accum) | set(res.get("written_files") or []))
                if (
                    initial_reason == "verification_incomplete"
                    and res.get("ok")
                    and not res.get("verification_evidence")
                    and not res.get("written_files")
                ):
                    res = dict(res, ok=False, aborted_reason="verification_incomplete")

            still_zero_tools = "tool_calls_count" in res and res.get("tool_calls_count") == 0
            still_poisoned = _has_budget_poison(res)
            still_fake_prose = _looks_like_fake_tool_request(res.get("final_text"))
            still_missing = _missing_required_owned_files(state.project_root, task_item)
            if res.get("ok") and not res.get("limit_exhausted") and not wf_accum and (
                (still_zero_tools and still_missing)
                or (still_poisoned and still_zero_tools)
                or (is_mutating_slice and (still_zero_tools or still_fake_prose))
            ):
                fail_reason = (
                    f"missing_owned_files:{','.join(still_missing[:4])}"
                    if still_missing
                    else ("no_edits_emitted" if (still_zero_tools or still_fake_prose) else "budget_hallucination_no_tools")
                )
                res = dict(res, ok=False, aborted_reason=fail_reason)
                R.print_warn(f"{tid}: failed closed ({fail_reason}) — refusing to mark 0-write/hallucinated task done.")

            with state_lock:
                wf = wf_accum
                all_written.update(wf)
                state.written_files.update(wf)
                for p in wf:
                    state.verified_files.discard(p)
                if not res.get("limit_exhausted"):
                    task_item["status"] = "done" if res.get("ok") else "failed"
                    task_summaries.append(f"- [{tid}] {task_item['title']} -> wrote {wf or ['(none)']}; ok={res.get('ok')}")
            return task_item, res

        pending = [t for t in tasks if t.get("status") != "done"]
        interrupted = False
        aborted_reason = ""
        while pending:
            ready = [
                t for t in pending
                if set(t.get("depends_on") or []).issubset(completed_ids)
            ]
            if not ready:
                aborted_reason = "dependency_blocked"
                for blocked in pending:
                    blocked["status"] = "blocked"
                    missing = sorted(set(blocked.get("depends_on") or []) - completed_ids)
                    task_summaries.append(f"- [{blocked['id']}] blocked by unsatisfied dependencies: {', '.join(missing)}")
                break

            nxt = ready[0]
            _ui_stage_banner("coder", f"Executing task {nxt['id']}: {nxt['title']}")
            while True:
                with relay_seq_lock:
                    done_item, res = _execute_task_slice(nxt)
                if _recover_orchestrated_stage_limit(state, client, res, pending_goal=user_input, stage_label=f"coder:{nxt['id']}"):
                    live_relays = _discover_live_relays(client)
                    continue
                break
            if res.get("limit_exhausted"):
                aborted_reason = str(res.get("aborted_reason") or "limit_reached")
                for remaining in pending:
                    remaining["status"] = "blocked"
                break
            if res.get("ok"):
                completed_ids.add(done_item["id"])
            elif res.get("aborted_reason") == "aborted_by_user":
                aborted_reason = "aborted_by_user"
                for remaining in pending:
                    remaining["status"] = "blocked"
                break
            elif res.get("aborted_reason") == "permission_denied":
                aborted_reason = "permission_denied"
                for remaining in pending:
                    remaining["status"] = "blocked"
                break
            elif _is_interrupted_res(res):
                interrupted = True
                aborted_reason = "interrupted"
                if hasattr(state, "auto_checkpoint"):
                    state.auto_checkpoint()
                break
            else:
                fail_issue = str(res.get("aborted_reason") or "Worker returned failure without a reason")
                u_choice = _prompt_user_on_task_issue(
                    task_item=done_item,
                    issue=fail_issue,
                    state=state,
                )
                if u_choice["action"] == "abort":
                    aborted_reason = "aborted_by_user"
                    for remaining in pending:
                        remaining["status"] = "blocked"
                    break
                elif u_choice["action"] == "skip":
                    done_item["status"] = "skipped"
                    completed_ids.add(done_item["id"])
                    task_summaries.append(f"- [{done_item['id']}] {done_item['title']} -> skipped by user ({fail_issue})")
                    pending.remove(done_item)
                    continue
                elif u_choice["action"] in ("retry", "answer"):
                    guidance = u_choice.get("response") or "Please retry and resolve the issue."
                    retry_prompt = f"{done_item['title']}\n\n[User Guidance on Issue]:\n{guidance}\n\nResolve the issue and complete the task."
                    retry_item, retry_res = _execute_task_slice(dict(done_item, description=retry_prompt))
                    if retry_res.get("ok"):
                        completed_ids.add(done_item["id"])
                        pending.remove(done_item)
                        continue
                    else:
                        worker_failures.append({
                            "file": done_item["id"],
                            "issue": str(retry_res.get("aborted_reason") or fail_issue),
                        })
                else:
                    worker_failures.append({
                        "file": done_item["id"],
                        "issue": fail_issue,
                    })
            pending.remove(done_item)

            if hasattr(state, "auto_checkpoint"):
                state.auto_checkpoint()

        # ── Stage 3.5: Automatic Post-Build Website Security Fixing ─────────
        if not aborted_reason and not interrupted and appointment.requires_security_pass and all_written:
            sec_targets = sorted(all_written)
            sec_names = ", ".join(appointment.security_skills or ("security-guardrails",))
            _ui_stage_banner(
                "security",
                f"Website build complete — forcing web agents to read security skills ({sec_names}) for security fixing…",
            )
            sec_pkt = build_context_packet(
                project_root=state.project_root,
                project_type=getattr(state, "project_type", "unknown"),
                ledger=ledger,
                decisions=getattr(state, "decisions", None),
                plan_items=tasks,
                written_files=sec_targets,
                focus_files=sec_targets,
                turn_digest=getattr(state, "turn_digest", None),
                design_concepts=getattr(state, "approved_design_concepts", None),
                extra_notes="Task summaries before security hardening:\n" + "\n".join(task_summaries),
            )
            sec_prompt = (
                f"Perform post-build website security auditing and surgical fixing for:\n{user_input[:3000]}\n\n"
                f"Files created/modified to audit & harden: {', '.join(sec_targets)}\n"
                "1. STEP 1 (MANDATORY): Call `read_skill(name=\"security-guardrails\")` first.\n"
                "2. Audit every modified HTML/CSS/JS/TS/Python/API file for confirmed XSS (`innerHTML`/`dangerouslySetInnerHTML`), "
                "unsafe URL schemes (`javascript:`), missing `rel=\"noopener noreferrer\"`, weak CSP/CORS/security headers, "
                "broken auth/IDOR/client-trusted totals, SQL/shell/path injection, and hardcoded secrets.\n"
                "3. Disprove false positives adversarially; fix every confirmed vulnerability cleanly via `patch_file` without breaking UI craft.\n"
                "4. Report confirmed findings fixed and verify syntax/runtime cleanliness."
            )
            sec_args = dict(
                role="security",
                prompt=sec_prompt,
                state=state,
                client=client,
                context_packet=sec_pkt,
                max_rounds=24,
                label="security_audit",
                owned_files=sec_targets,
            )
            sec_res = _run_stage_with_recovery(
                sec_args,
                stage_label="security_audit",
                recovery_action="Execute security audit & patching now.",
                lock=relay_seq_lock,
            )
            if sec_res.get("limit_exhausted"):
                aborted_reason = str(sec_res.get("aborted_reason") or "limit_reached")
            elif sec_res.get("aborted_reason") == "permission_denied":
                aborted_reason = "permission_denied"
            elif _is_interrupted_res(sec_res):
                interrupted = True
                aborted_reason = "interrupted"
            else:
                sec_written = list(sec_res.get("written_files") or [])
                if sec_written:
                    all_written.update(sec_written)
                    state.written_files.update(sec_written)
                    for p in sec_written:
                        state.verified_files.discard(p)
                task_summaries.append(
                    f"- [security_audit] Post-build security audit & hardening -> patched {sec_written or ['(0 defects)']}; ok={sec_res.get('ok')}"
                )
            if hasattr(state, "auto_checkpoint"):
                state.auto_checkpoint()

        # ── Stage 4: Independent Verifier + Targeted Repair Loop (max 2) ────
        if aborted_reason == "dependency_blocked":
            verdict = {
                "verdict": "fail", "checks": [],
                "failures": [
                    {"file": t["id"], "issue": "Blocked by " + ", ".join(
                        dep for dep in t.get("depends_on", []) if dep not in completed_ids
                    )}
                    for t in pending
                ],
                "summary": "Prerequisites did not complete. Final verification was skipped.",
            }
        elif aborted_reason == "aborted_by_user":
            verdict = {"verdict": "fail", "checks": [],
                       "failures": [{"file": "orchestrator", "issue": "Workflow stopped cleanly by user decision"}],
                       "summary": "Workflow paused/aborted cleanly by user decision; remaining tasks skipped."}
        elif aborted_reason == "permission_denied":
            verdict = {"verdict": "fail", "checks": [],
                       "failures": [{"file": "coder", "issue": "Action approval was not granted"}],
                       "summary": "Stopped pending user approval; no further workers were dispatched."}
        elif interrupted:
            R.print_warn("Orchestration interrupted during execution — skipping verification stage.")
            verdict: Dict[str, Any] = {
                "verdict": "fail",
                "checks": [],
                "failures": [{"file": "coder", "issue": "Interrupted by user"}],
                "summary": "Interrupted by user during Coder execution stage.",
            }
        elif aborted_reason:
            verdict = {
                "verdict": "fail", "checks": [],
                "failures": [{"file": "coder", "issue": aborted_reason}],
                "summary": f"Execution stopped cleanly ({aborted_reason}).",
            }
        else:
            verdict = {"verdict": "pass", "checks": [], "failures": [], "summary": ""}
        format_feedback = ""
        for attempt in ([] if aborted_reason or interrupted else range(3)):
            _ui_stage_banner(
                "verifier",
                "Running final verification pass..." if attempt == 0 else f"Re-verifying after repair #{attempt}...",
            )
            written_list = sorted(all_written or state.written_files)
            ver_pkt = build_context_packet(
                project_root=state.project_root,
                project_type=getattr(state, "project_type", "unknown"),
                ledger=ledger,
                decisions=getattr(state, "decisions", None),
                plan_items=tasks,
                written_files=written_list,
                verified_files=sorted(state.verified_files),
                turn_digest=getattr(state, "turn_digest", None),
                design_concepts=getattr(state, "approved_design_concepts", None),
                extra_notes=f"Task summaries:\n" + "\n".join(task_summaries),
            )
            ver_prompt = (
                f"Verify all work completed for the user request:\n{user_input[:4000]}\n\n"
                f"Modified files to verify: {', '.join(written_list) if written_list else '(check workspace)'}\n"
                "Run tests (`pytest`), syntax/compile checks, runtime checks, and inspect UI if applicable. "
                "Also check cross-file contract parity (matching exports/imports, GLSL attribute/uniform names vs JS callers, and CSS --bg vs WebGL scene.background/fog if 3D). "
                'Conclude with a JSON block: {"verdict":"pass","checks":["test name: result"],"failures":[],"summary":"result"}. '
                'checks must be an array of non-empty strings; failures must be an array of objects with an issue string. '
                'Use verdict "fail" and describe any failures honestly. ' + format_feedback
            )
            ver_args = dict(
                role="verifier",
                prompt=ver_prompt,
                state=state,
                client=client,
                context_packet=ver_pkt,
                max_rounds=24,
                label=f"verifier#{attempt + 1}",
            )
            ver_res = _run_stage_with_recovery(
                ver_args,
                stage_label=f"verifier#{attempt + 1}",
                recovery_action="Execute full verification checks now.",
            )
            if ver_res.get("limit_exhausted"):
                aborted_reason = str(ver_res.get("aborted_reason") or "limit_reached")
                verdict = {
                    "verdict": "fail",
                    "checks": [],
                    "failures": [{"file": "verifier", "issue": aborted_reason}],
                    "summary": f"Stopped cleanly due to provider limit ({aborted_reason}).",
                }
                break
            if _is_interrupted_res(ver_res):
                interrupted = True
                aborted_reason = "interrupted"
                R.print_warn("Orchestration interrupted during Verifier stage — halting remaining stages.")
                verdict = {
                    "verdict": "fail",
                    "checks": [],
                    "failures": [{"file": "verifier", "issue": "Interrupted by user"}],
                    "summary": "Interrupted by user during Verifier stage.",
                }
                break
            verdict = _parse_verifier_verdict(ver_res.get("final_text") or "", ver_res)
            if ver_res.get("aborted_reason") == "permission_denied":
                aborted_reason = "permission_denied"
                break
            if verdict["verdict"] == "pass" or attempt >= 2:
                break

            if verdict.get("format_error"):
                format_feedback = "Your previous verdict had an invalid format: " + verdict["summary"] + ". Return the specified JSON and run verification again."
                R.print_warn("Verifier response format was invalid; requesting a corrected verification.")
                continue

            # Targeted Coder repair pass
            fail_lines = []
            for fail in verdict.get("failures") or []:
                if isinstance(fail, dict):
                    fail_lines.append(f"- {fail.get('file', '?')}: {fail.get('issue', '')}")
                else:
                    fail_lines.append(f"- {fail}")
            fail_report = "\n".join(fail_lines) or verdict.get("summary") or (ver_res.get("final_text") or "")[:1000]
            _ui_stage_banner("coder", f"Targeted repair pass #{attempt + 1} based on verifier diagnostics…")
            rep_pkt = build_context_packet(
                project_root=state.project_root,
                project_type=getattr(state, "project_type", "unknown"),
                ledger=ledger,
                decisions=getattr(state, "decisions", None),
                plan_items=tasks,
                written_files=written_list,
                focus_files=written_list,
                turn_digest=getattr(state, "turn_digest", None),
                design_concepts=getattr(state, "approved_design_concepts", None),
                extra_notes=f"Verifier Failure Diagnostics:\n{fail_report}",
            )
            while True:
                with relay_seq_lock:
                    rep_res = _run_stage(
                        role="coder",
                        prompt=(
                            "Fix the exact defects reported by the independent Verifier below.\n"
                            "Use `get_file_outline` / `read_file`, apply surgical `patch_file` fixes, and re-run the failing check.\n\n"
                            f"Failure diagnostics:\n{fail_report}"
                        ),
                        state=state,
                        client=client,
                        context_packet=rep_pkt,
                        max_rounds=32,
                        label=f"repair#{attempt + 1}",
                        owned_files=sorted({p for task in tasks for p in task.get("owned_files", [])}) or None,
                    )
                if _recover_orchestrated_stage_limit(state, client, rep_res, pending_goal=user_input, stage_label=f"repair#{attempt + 1}"):
                    continue
                break
            if rep_res.get("limit_exhausted"):
                aborted_reason = str(rep_res.get("aborted_reason") or "limit_reached")
                break
            if rep_res.get("written_files"):
                all_written.update(rep_res["written_files"])
                state.written_files.update(rep_res["written_files"])
            if rep_res.get("aborted_reason") == "permission_denied":
                aborted_reason = "permission_denied"
                break
            if _is_interrupted_res(rep_res):
                interrupted = True
                aborted_reason = "interrupted"
                R.print_warn("Orchestration interrupted during repair pass — halting remaining stages.")
                verdict = {
                    "verdict": "fail",
                    "checks": verdict.get("checks") or [],
                    "failures": verdict.get("failures") or [{"file": "repair", "issue": "Interrupted by user"}],
                    "summary": "Interrupted by user during repair pass.",
                }
                break

        if worker_failures:
            if verdict["verdict"] == "pass":
                verdict["verdict"] = "fail"
                verdict["summary"] = "Some tasks did not complete successfully."
            verdict["failures"] = worker_failures + verdict["failures"]
        if verdict["verdict"] == "pass" and all_written:
            ledger.mark_verified(all_written)
            state.verified_files.update(all_written)

        # ── Stage 5: Commit Concise Result to Main Session History ───────────
        written_sorted = sorted(all_written)
        checks_lines = "\n".join(f"- {c}" for c in (verdict.get("checks") or []))
        fail_lines = "\n".join(
            f"- `{f.get('file', '?')}`: {f.get('issue', '')}" if isinstance(f, dict) else f"- {f}"
            for f in (verdict.get("failures") or [])
        )
        final_lines = [
            f"### Scoped Team Execution Summary ({verdict['verdict'].upper()})",
            "",
            f"**Tasks completed:** {len(completed_ids)}/{len(tasks)}",
            "**Files modified:** " + (", ".join(f"`{p}`" for p in written_sorted) if written_sorted else "_none_"),
        ]
        if task_summaries:
            final_lines.extend(["", "**Task Breakdown:**", *task_summaries])
        if checks_lines:
            final_lines.extend(["", "**Checks Run:**", checks_lines])
        if fail_lines:
            final_lines.extend(["", "**Remaining Failures:**", fail_lines])
        if verdict.get("summary"):
            label = "Execution status" if aborted_reason == "dependency_blocked" else "Verifier Verdict"
            final_lines.extend(["", f"**{label}:** {verdict['summary']}"])
        final_report = "\n".join(final_lines)

        state.messages.append({"role": "user", "content": user_input})
        state.messages.append({"role": "assistant", "content": final_report})
        state.turn_count += 1
        if len(state.messages) > 60:
            state.compact_history(keep=40)
        if hasattr(state, "auto_checkpoint"):
            state.auto_checkpoint()

        R.begin_agent_response()
        if hasattr(R, "print_markdown"):
            R.print_markdown(final_report)
        else:
            R.console.print(final_report)

        return {
            "ok": verdict["verdict"] == "pass" and not aborted_reason,
            "aborted_reason": aborted_reason,
            "verdict": verdict,
            "tasks": tasks,
            "written_files": written_sorted,
            "summary": final_report,
        }
    finally:
        set_active_file_ledger(prev_ledger)
