import os

from main import update_database


if __name__ == "__main__":
    # The global feed exposes only the current and previous calendar month.
    days = int(os.getenv("POLYPULSE_BACKFILL_DAYS", "30"))
    if not 1 <= days <= 30:
        raise ValueError("POLYPULSE_BACKFILL_DAYS must be between 1 and 30")
    update_database(lookback_hours=days * 24)
