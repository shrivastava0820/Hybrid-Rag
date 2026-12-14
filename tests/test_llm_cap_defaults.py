"""The Gemini call caps are conservative when unset, and every deploy path agrees.

Free-tier-safe values: 8 calls/min in total, 4/min per API key, 200/day.
"""

import os
from pathlib import Path
import re
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parent.parent
CAPS = {
    "LLM_GLOBAL_MAX_CALLS_PER_MINUTE": 8,
    "LLM_PER_KEY_MAX_CALLS_PER_MINUTE": 4,
    "LLM_GLOBAL_MAX_CALLS_PER_DAY": 200,
}


def test_config_defaults_when_unset():
    """Import config in a clean process: the caps unset and no .env file read."""
    env = {k: v for k, v in os.environ.items() if k not in CAPS}
    code = (
        "import dotenv; dotenv.load_dotenv = lambda *a, **k: False\n"
        f"import sys; sys.path.insert(0, {str(ROOT / 'src')!r})\n"
        "import config\n"
        f"print(*(getattr(config, n) for n in {list(CAPS)!r}))\n"
    )
    out = subprocess.run([sys.executable, "-c", code], env=env, cwd=ROOT,
                         capture_output=True, text=True, check=True).stdout.split()
    assert dict(zip(CAPS, map(int, out), strict=True)) == CAPS


@pytest.mark.parametrize("path", ["deploy/docker-compose.prod.yml", "docker-compose.yml"])
def test_compose_fallbacks_match(path):
    text = (ROOT / path).read_text(encoding="utf-8")
    for name, value in CAPS.items():
        found = re.findall(rf"\$\{{{name}:-(\d+)\}}", text)
        assert found == [str(value)], f"{path}: {name} falls back to {found}, expected {value}"


@pytest.mark.parametrize("path", ["deploy/bootstrap.sh", ".env.example"])
def test_new_env_files_get_the_caps(path):
    """bootstrap.sh writes these lines into a new ~/app/.env; .env.example shows them."""
    text = (ROOT / path).read_text(encoding="utf-8")
    for name, value in CAPS.items():
        assert re.findall(rf"^{name}=(.*)$", text, re.M) == [str(value)], f"{path}: {name}"
