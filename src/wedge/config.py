"""Constants, paths, and HTTP defaults shared across wedge."""

from decimal import Decimal
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = PROJECT_ROOT / "data"
DB_PATH = DATA_DIR / "wedge.db"
BACKUPS_DIR = DATA_DIR / "backups"
BACKUP_RETENTION_DAYS = 14
LOGS_DIR = PROJECT_ROOT / "logs"
LOG_PATH = LOGS_DIR / "wedge.log"
FIXTURES_DIR = PROJECT_ROOT / "tests" / "fixtures"

# Gaussian dispersion floors, expressed in the station's native unit.
SIGMA_FLOOR_F = 1.25
SIGMA_FLOOR_C = 0.75

# HTTP defaults (every network call uses these).
USER_AGENT = "weather-edge/0.1 (+paper-trading research)"
HTTP_TIMEOUT_SECONDS = 20.0
HTTP_MAX_RETRIES = 3
HTTP_BACKOFF_BASE_SECONDS = 0.5

# Strategy / risk defaults (exact Decimal for money and prices).
MIN_PRICE = Decimal("0.15")
MAX_PRICE = Decimal("0.35")
MIN_EDGE = Decimal("0.10")
MAX_SPREAD_TICKS = 4
MIN_BID_DEPTH = Decimal("5")
BANKROLL_USD = Decimal("50.00")
MAX_CITY_DAY_EXPOSURE_USD = Decimal("3.50")
MAX_DAILY_EXPOSURE_USD = Decimal("10.00")
DEFAULT_MIN_SHARES = Decimal("5")
MIN_NOTIONAL_USD = Decimal("1.00")
