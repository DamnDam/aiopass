"""The ASGI entry point uvicorn runs: settings validated at import."""

import logging

from .config import Settings
from .main import create_app

# uvicorn leaves the root logger alone; without this only WARNING+ surfaces.
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)

app = create_app(Settings.from_env())
