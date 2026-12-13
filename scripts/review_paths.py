"""Place unapproved screenshots in a new checkout-local directory for each run."""

from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4


def review_directory(name: str) -> Path:
    if not name or Path(name).anchor or ".." in Path(name).parts:
        raise ValueError("Review outputs must be relative to the batch directory")
    batch = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid4().hex[:8]
    return Path(__file__).resolve().parents[1] / ".temp" / "reviews" / batch / name
