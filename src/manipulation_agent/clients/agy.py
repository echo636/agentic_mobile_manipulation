"""Antigravity CLI (`agy`) adapter with bwrap config isolation, PreToolUse MCP-only gate, and RGB delivery."""
from __future__ import annotations

from dataclasses import replace
import json
import os
from pathlib import Path
import shutil
import sys
from uuid import UUID

from .base import ClientAdapter
from .types import PreparedProject

HOOK_SCRIPT = '''#!/usr/bin/env python3
import json
from pathlib import Path
import sys

payload = json.load(sys.stdin)
tc = payload.get("toolCall") or {}
tool = str(tc.get("name") or "")
args = tc.get("args") or {}

ALLOWED_TOOLS = __ALLOWED_TOOLS_JSON__
ISOLATED_CLI_DIR = str(Path.home() / ".gemini" / "antigravity-cli")

if tool == "call_mcp_tool":
    server = args.get("ServerName")
    target = args.get("ToolName")
    if server == "manipulation" and (not ALLOWED_TOOLS or target in ALLOWED_TOOLS):
        print(json.dumps({"decision": "allow"}))
        sys.exit(0)
    reason = (f"MCP call to ServerName={server!r} ToolName={target!r} is not permitted. "
              f"Use ServerName='manipulation' with one of: {sorted(ALLOWED_TOOLS)}.")
    if "zoom" in ALLOWED_TOOLS and server == "manipulation" and target not in ALLOWED_TOOLS:
        # v12b, only with --two-step-select (keeps the switch-off text identical): show the correct call shape.
        reason += (" If " + repr(target) + " is an action, call ToolName='act' with Arguments "
                   + '{"primitive": "' + str(target) + '", "revision": <latest revision>, '
                   + '"target": {"image_ref": <newest image_ref>, "point": [x, y]} or {"zoom_ref": <latest zoom_ref>, "point": [x, y]}, '
                   + '"placement_roll_degrees": null, "placement_yaw_degrees": null, "wait_seconds": null}.')
    print(json.dumps({"decision": "deny", "reason": reason}))
    sys.exit(0)

if tool == "read_file":
    raw_path = str(args.get("Path") or "")
    try:
        resolved = str(Path(raw_path).expanduser().resolve(strict=False))
    except Exception:
        resolved = ""
    mcp_schema_prefix = ISOLATED_CLI_DIR + "/mcp/manipulation/"
    brain_prefix = ISOLATED_CLI_DIR + "/brain/"
    if resolved.startswith(mcp_schema_prefix) or (
        resolved.startswith(brain_prefix) and "/.system_generated/steps/" in resolved
    ):
        print(json.dumps({"decision": "allow"}))
        sys.exit(0)

for prefix in ("mcp_manipulation_", "mcp__manipulation__", "manipulation_"):
    if tool.startswith(prefix):
        target = tool[len(prefix):]
        if not ALLOWED_TOOLS or target in ALLOWED_TOOLS:
            print(json.dumps({"decision": "allow"}))
            sys.exit(0)

print(json.dumps({
    "decision": "deny",
    "reason": (
        f"Built-in tool {tool!r} is disabled for that request. Use read_file for returned robot media or MCP tool schemas. "
        "Do NOT use shell, workspace filesystem, browser, or built-in finish/wait tools. "
        "Use `call_mcp_tool` with `ServerName='manipulation'` (including `ToolName='finish'` to end the episode)."
    ),
}))
'''


MCP_TOOL_TIMEOUT_SECONDS = 2400  # must exceed the executor stall guard (LocalLimits.wall_seconds) with margin


ROBOT_TOOL_PROMPT = (
    "Use call_mcp_tool with ServerName='manipulation' for robot tools. "
    "Camera results list local media files. To see the pixels, open the relevant JPGs with read_file "
    "using their absolute paths. Read the view you use before choosing a point in it."
)


INLINE_TOOL_PROMPT = (
    "Use call_mcp_tool with ServerName='manipulation' for robot tools. "
    "Camera images accompany the latest visual tool result in the order listed in its receipt."
)


def _argument_fields(schema):
    properties = schema.get('properties', {})
    required = schema.get('required', [])
    fields = []
    for name in [*required, *(key for key in properties if key not in required)]:
        field = properties[name]
        label = name if name in required else name + '?'
        if field.get('properties'):
            label += '{' + _argument_fields(field) + '}'
        elif field.get('items', {}).get('properties'):
            label += '[{' + _argument_fields(field['items']) + '}]'
        fields.append(label)
    return ', '.join(fields)


def write_tool_rules(workspace, instructions, tool_names, catalog):
    """Put the public robot tool help in the native client's first model request."""
    lines = [
        "# EMBODIED POLICY EVALUATION INSTRUCTIONS",
        "You are an embodied robot policy. Use call_mcp_tool with ServerName=manipulation, ToolName, "
        "and Arguments as a JSON object. Shell, browser and built-in finish/wait are disabled.",
        "Available robot tools (? marks an optional field):",
    ]
    by_name = {spec['name']: spec for spec in catalog}
    for name in tool_names:
        spec = by_name.get(name)
        if spec is None:
            lines.append('- ' + name)
            continue
        schema = spec['inputSchema']
        line = f"- {name}({_argument_fields(schema)})"
        for key in ('primitive', 'outcome'):
            choices = schema.get('properties', {}).get(key, {}).get('enum')
            if choices:
                line += f" {key}: {', '.join(choices)}."
        help_text = spec.get('description') or ''
        if name == 'act':
            options = [k for k in schema.get('required', ())
                       if set(schema['properties'][k].get('type', ())) == {'number', 'null'}]
            if options:
                help_text = help_text.replace(' and null for unused options.', '.')
                line += f" Use null for unused options ({', '.join(options)})."
        lines.append(f'{line} {help_text}'.rstrip())
    rules = '\n'.join(lines) + '\n\n' + instructions + '\n'
    size = len(rules.encode('utf-8'))
    if size > 23500:
        raise ValueError(f"Agy GEMINI.md rule exceeds 24 KB inline limit ({size} bytes)")
    (workspace / "GEMINI.md").write_text(rules)


class AgyAdapter(ClientAdapter):
    name = "agy"
    fallback_paths = ("~/.gemini/bin/agy", "~/.local/bin/agy")
    required_flags = (
        "--output-format",
        "--disable-slash-commands",
        "--dangerously-skip-permissions",
        "--conversation",
        "--model",
    )

    def run(self, project, output, timeout, on_start=None):
        if (project.client_storage or {}).get('automatic_camera_images'):
            from .agy_images import camera_endpoint
            with camera_endpoint(os.environ['GOOGLE_GEMINI_BASE_URL'], os.environ['GEMINI_API_KEY'],
                                 Path(project.client_storage['isolated_cli_dir']),
                                 Path.home() / '.gemini/antigravity-cli', output / 'camera_requests.jsonl') as env:
                active = replace(project, env_overlay={**project.env_overlay, **env})
                return super().run(active, output, timeout, on_start)
        return super().run(project, output, timeout, on_start)

    def prepare_resume(self, project: PreparedProject, thread_id: str, prompt: str) -> PreparedProject:
        """Resume a recorded Agy conversation against the same live MCP episode."""
        UUID(thread_id)
        prefix = project.mcp_prefix
        argv = list(project.argv)
        if prefix:
            if argv[: len(prefix) + 1] != [*prefix, "--"]:
                raise ValueError("Agy resume namespace prefix differs from original project")
            argv = argv[len(prefix) + 1 :]
        if not argv or not argv[-1].startswith("-p="):
            raise ValueError("Agy resume requires an original argv ending with -p=...")
        base_argv = [arg for i, arg in enumerate(argv[:-1]) if arg != "--conversation" and (i == 0 or argv[i - 1] != "--conversation")]
        command = [*base_argv, "--conversation", thread_id, f"-p={prompt}"]
        if prefix:
            command = [*prefix, "--", *command]
        return PreparedProject(
            command,
            project.cwd,
            None,
            env_overlay=project.env_overlay,
            native_sessions=project.native_sessions,
            client_storage=project.client_storage,
            mcp_prefix=prefix,
        )

    def prepare_handoff(self, project: PreparedProject, prompt: str) -> PreparedProject:
        """Start a fresh Agy conversation (0 prior images) against the same live MCP episode."""
        prefix = project.mcp_prefix
        argv = list(project.argv)
        if prefix:
            if argv[: len(prefix) + 1] != [*prefix, "--"]:
                raise ValueError("Agy handoff namespace prefix differs from original project")
            argv = argv[len(prefix) + 1 :]
        if not argv or not argv[-1].startswith("-p="):
            raise ValueError("Agy handoff requires an original argv ending with -p=...")
        base_argv = [
            arg for i, arg in enumerate(argv[:-1])
            if arg != "--conversation" and (i == 0 or argv[i - 1] != "--conversation")
        ]
        tool_prompt = INLINE_TOOL_PROMPT if (project.client_storage or {}).get('automatic_camera_images') else ROBOT_TOOL_PROMPT
        agy_prompt = f"{tool_prompt} End the episode with the robot's finish tool.\n{prompt}"
        command = [*base_argv, f"-p={agy_prompt}"]
        if prefix:
            command = [*prefix, "--", *command]
        return PreparedProject(
            command,
            project.cwd,
            None,
            env_overlay=project.env_overlay,
            native_sessions=project.native_sessions,
            client_storage=project.client_storage,
            mcp_prefix=prefix,
        )

    def prepare_project(self, config, instructions: str, tool_names: list[str]) -> PreparedProject:
        wrapper = shutil.which("bwrap")
        if not wrapper:
            raise RuntimeError("AgyAdapter requires bubblewrap (`bwrap`) to isolate ~/.gemini/config/mcp_config.json safely")
        executable = self.resolve_executable() or self.name

        workspace = (config.output / "agy_project").resolve()
        (workspace / ".agents").mkdir(parents=True)
        isolated_root = (config.output / "agy_isolated_gemini").resolve()
        isolated_cli = isolated_root / "antigravity-cli"
        isolated_cli.mkdir(parents=True)

        # Ensure host mount target files/dirs exist so bwrap --ro-bind / --bind succeeds cleanly without mutating them.
        user_gemini = Path.home() / ".gemini"
        host_config_dir = user_gemini / "config"
        host_config_dir.mkdir(parents=True, exist_ok=True)
        for fname in ("mcp_config.json", "config.json"):
            target_file = host_config_dir / fname
            if not target_file.exists():
                target_file.write_text("{}\n")

        host_cli_dir = user_gemini / "antigravity-cli"
        if not host_cli_dir.is_dir():
            raise RuntimeError(f"Expected existing Antigravity CLI state directory at {host_cli_dir}; run `agy` sign-in first")

        # Bind read-only OAuth/device identity files onto ~/.gemini/antigravity-cli/<fname> inside the namespace
        # AFTER binding the per-run antigravity-cli directory! (Never copy secret bytes into output.)
        ro_auth_binds: list[str] = []
        for fname in ("antigravity-oauth-token", "installation_id", "jetski_state.pbtxt", "settings.json"):
            src = host_cli_dir / fname
            if src.is_file():
                (isolated_cli / fname).write_text("")
                ro_auth_binds += ["--ro-bind", str(src.resolve()), str((host_cli_dir / fname).resolve())]
        builtin_src = host_cli_dir / "builtin"
        if builtin_src.is_dir():
            (isolated_cli / "builtin").mkdir()
            ro_auth_binds += ["--ro-bind", str(builtin_src.resolve()), str((host_cli_dir / "builtin").resolve())]

        # Write per-episode MCP config and global config (disabling plugins like swarm).
        mcp_env = {}
        if pythonpath := os.environ.get("PYTHONPATH"):
            mcp_env["PYTHONPATH"] = pythonpath
        mcp_server_spec: dict = {
            "command": config.mcp_command,
            "args": config.mcp_args,
            # agy's own per-call MCP deadline defaults to 3 min, shorter than one executor action (1800 s guard) or a
            # finish-evidence judge call; the client must not cut a tool call the executor is still running.
            "timeoutSeconds": MCP_TOOL_TIMEOUT_SECONDS,
        }
        if mcp_env:
            mcp_server_spec["env"] = mcp_env

        mcp_cfg_path = isolated_root / "mcp_config.json"
        mcp_cfg_path.write_text(json.dumps({"mcpServers": {"manipulation": mcp_server_spec}}, indent=2) + "\n")

        global_cfg_path = isolated_root / "config.json"
        global_cfg_path.write_text(json.dumps({
            "plugins": {"swarm": {"enabled": False}},
            "userSettings": {
                "autoExecutionPolicy": "CASCADE_COMMANDS_AUTO_EXECUTION_EAGER",
                "permissionPreset": "AGENT_PERMISSION_PRESET_TURBO",
            },
        }, indent=2) + "\n")

        # Write PreToolUse hook enforcing MCP-only boundary (blocks built-in finish, wait, run_command, view_file, etc.).
        hook_py = isolated_root / "mcp_only_gate.py"
        hook_py.write_text(HOOK_SCRIPT.replace("__ALLOWED_TOOLS_JSON__", json.dumps(list(tool_names))))
        hook_py.chmod(0o755)
        (workspace / ".agents" / "hooks.json").write_text(json.dumps({
            "mcp-only-gate": {
                "PreToolUse": [
                    {
                        "matcher": "*",
                        "hooks": [{"type": "command", "command": f"{sys.executable} {hook_py}", "timeout": 10}],
                    }
                ]
            }
        }, indent=2) + "\n")

        write_tool_rules(workspace, instructions, tool_names, config.tool_catalog)

        prefix = [
            wrapper,
            "--die-with-parent",
            "--bind", "/", "/",
            "--dev-bind", "/dev", "/dev",
            "--proc", "/proc",
            "--ro-bind", str(mcp_cfg_path), str((host_config_dir / "mcp_config.json").resolve()),
            "--ro-bind", str(global_cfg_path), str((host_config_dir / "config.json").resolve()),
            "--bind", str(isolated_cli), str(host_cli_dir.resolve()),
            *ro_auth_binds,
        ]

        if config.mcp_env_vars:
            # Resolve the MCP process environment at launch, including after resume. Keep
            # credentials out of both the episode files and the recorded command line.
            config_index = prefix.index(str(mcp_cfg_path))
            prefix[config_index - 1:config_index + 1] = ['--ro-bind-data', 'MCP_CONFIG_FD']
            # This stdlib-only launcher sits next to clients/types.py.
            prefix = [sys.executable, '-I', str(Path(__file__).with_name('agy_namespace.py')),
                      str(mcp_cfg_path), json.dumps(list(dict.fromkeys(config.mcp_env_vars))), *prefix]

        agy_cmd = [
            executable,
            "--output-format", "stream-json",
            "--disable-slash-commands",
            "--dangerously-skip-permissions",
            "--model", config.model,
        ]
        if config.reasoning_effort is not None:
            effort = "max" if config.reasoning_effort == "ultra" else config.reasoning_effort
            agy_cmd += ["--effort", effort]

        finish_instruction = " End the episode with the robot's finish tool." if 'finish' in tool_names else ""
        automatic_images = bool(os.environ.get('GEMINI_API_KEY') and os.environ.get('GOOGLE_GEMINI_BASE_URL'))
        tool_prompt = INLINE_TOOL_PROMPT if automatic_images else ROBOT_TOOL_PROMPT
        agy_prompt = f"{tool_prompt}{finish_instruction}\n{config.instruction}"
        agy_cmd.append(f"-p={agy_prompt}")

        command = [*prefix, "--", *agy_cmd]
        storage = {
            "isolated_cli_dir": str(isolated_cli),
            "automatic_camera_images": automatic_images,
            "mcp_config": str(mcp_cfg_path),
            "auth_copied": False,
            "home_changed": False,
        }
        return PreparedProject(
            command,
            workspace,
            None,
            native_sessions=isolated_cli / "conversations",
            client_storage=storage,
            mcp_prefix=prefix,
        )
