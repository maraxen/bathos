"""Plain-data consumer registration and provenance ignore patterns for cisternal."""

from __future__ import annotations

REGISTRATION: dict[str, object] = {
    "plugin": "bathos",
    "spans_option": "telemetry_spans",
    "shadow_option": "telemetry_shadow",
    "defaults": {"spans": False, "shadow": False},
    "legacy_log_dir_env_vars": ("BTH_LOG_DIR",),
    "error_envelope_kind": "ok_false",
    "surface": "v3_middleware",
    "cli_verbs": (
        {
            "binary": "bth",
            "subcommands": {
                "sql": "bathos/run_sql",
                "show": "bathos/get_run",
                "validate-sidecar": "bathos/validate_sidecar",
            },
            "exclude": ("run",),
        },
        {
            "binary": "bathos",
            "subcommands": {
                "sql": "bathos/run_sql",
                "show": "bathos/get_run",
            },
            "exclude": ("run",),
        },
    ),
}

PROVENANCE_IGNORE_PATTERNS: tuple[str, ...] = (
    r"^.+\.bth\.[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\.bth\.lock\.toml$",
)
