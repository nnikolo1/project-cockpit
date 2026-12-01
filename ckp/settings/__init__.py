"""The settings module (ADR 0024): every setting defined once as data (`definition`), held in one JSON file per scope (`files`), read,
changed and checked through one service (`service`); a change of a setting an OS job is rendered from also re-renders and reloads that
job (`jobs`). `ckp settings` and the Settings page call these names."""
from ckp.settings.jobs import change as set, check  # noqa: A004, F401 - the service's set, plus the jobs rendered from the settings
from ckp.settings.service import get, show  # noqa: F401
