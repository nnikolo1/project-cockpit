"""The settings module (ADR 0024): every setting defined once as data (`definition`), held in one JSON file per scope (`files`), read,
changed and checked through one service (`service`), which `ckp settings` calls."""
from ckp.settings.service import check, get, set, show  # noqa: A004, F401 - the service's names
