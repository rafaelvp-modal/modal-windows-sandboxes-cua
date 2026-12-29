"""Limits and names shared by every module. See docs/CONTRACT.md."""

import os

APP_NAME = "windows-cua"
DICT_NAME = "windows-cua-state"
BASE_IMAGE = "modal/base/windows-server:2026-12-17"
DESKTOP_IMAGE = "windows-cua:v1"

CUA_DRIVER_VERSION = "0.88.0"
VNC_PORT = 6080  # websockify; TightVNC itself listens on loopback only

MAX_SESSIONS_PER_USER = 2
MAX_ACTIVE_DESKTOPS = 6  # across all users: each one is a paid Windows VM
MAX_MESSAGE_CHARS = 2000

AGENT_TIMEOUT_S = 15 * 60
MAX_STEPS = 70  # about 1.4 s each; filling in a form and reloading can take 40
MAX_ATTEMPTS = 3
SCREENSHOTS_KEPT = 3
SNAPSHOTS_KEPT = 3
MAX_SNAPSHOT_BYTES = 5 * 1024 * 1024

DESKTOP_TIMEOUT_S = 60 * 60
DESKTOP_IDLE_TIMEOUT_S = 15 * 60
DESKTOP_MIN_REMAINING_S = 15 * 60
DESKTOP_MEMORY_MIB = 8192
DESKTOP_CPU = 4.0

# Desktops are restored from a memory snapshot of a booted one, which skips the Windows boot.
# Modal deletes snapshots after 7 days; app.py takes a new one every day.
SNAPSHOT_MAX_AGE_S = 6 * 24 * 60 * 60
RESTORE_TIMEOUT_S = 25  # then boot normally instead

SSE_POLL_S = 0.5
SSE_MAX_S = 120

# "scripted" needs no LLM: it drives the mock flight site with fixed steps.
MODEL_MODE = os.environ.get("CUA_MODEL_MODE", "scripted")
MODEL_NAME = os.environ.get("CUA_MODEL_NAME", "deepseek-ai/DeepSeek-V4.1-Flash-1214-Fast")
# DeepSeek takes none, low, high or max, and recommends high for everyday agent tasks.
REASONING_EFFORT = os.environ.get("CUA_REASONING_EFFORT", "high")
MODEL_BASE_URL = os.environ.get("CUA_MODEL_BASE_URL", "")
