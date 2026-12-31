import os
import subprocess
import sys

import pytest


@pytest.mark.parametrize(
    "name, value",
    [
        ("C_MOVE_REFETCH_ATTEMPTS", "-1"),
        ("C_MOVE_REFETCH_MAX_MISSING_PERCENT", "-1"),
        ("C_MOVE_REFETCH_MAX_MISSING_PERCENT", "101"),
        ("PSEUDONYMIZATION_SALT", "x" * 31),
    ],
)
def test_settings_reject_invalid_values(name: str, value: str):
    result = subprocess.run(
        [sys.executable, "-c", "import adit.settings.base"],
        env={**os.environ, name: value},
        capture_output=True,
        text=True,
    )

    assert result.returncode != 0
    assert f"ImproperlyConfigured: {name}" in result.stderr


def _import_production_settings(seed: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", "import adit.settings.production"],
        env={
            **os.environ,
            "POSTGRES_PASSWORD": "secret",
            "DJANGO_STATIC_ROOT": "/tmp/static",
            "DJANGO_EMAIL_URL": "smtp://localhost:25",
            "ANONYMIZATION_SEED": seed,
        },
        capture_output=True,
        text=True,
    )


@pytest.mark.parametrize("seed", ["your_anonymization_seed_here", "x" * 31])
def test_production_rejects_short_anonymization_seed(seed: str):
    result = _import_production_settings(seed)

    assert result.returncode != 0
    assert "ImproperlyConfigured: ANONYMIZATION_SEED" in result.stderr


def test_production_accepts_long_anonymization_seed():
    result = _import_production_settings("x" * 32)

    assert result.returncode == 0, result.stderr
