"""Constants, paths, and HTTP defaults shared across wedge."""

from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = PROJECT_ROOT / "data"
DB_PATH = DATA_DIR / "wedge.db"
FIXTURES_DIR = PROJECT_ROOT / "tests" / "fixtures"

# Gaussian dispersion floors, expressed in the station's native unit.
SIGMA_FLOOR_F = 1.25
SIGMA_FLOOR_C = 0.75

# HTTP defaults (every network call uses these).
USER_AGENT = "weather-edge/0.1 (+paper-trading research)"
HTTP_TIMEOUT_SECONDS = 20.0
HTTP_MAX_RETRIES = 3
HTTP_BACKOFF_BASE_SECONDS = 0.5
