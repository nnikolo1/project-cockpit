"""API group `settings`: the Dispatcher settings and the module-card options (read, validate, save), and the settings of the settings
module (ADR 0024) the page edits, each a field built from its definition and saved through the same function as `ckp settings set`."""
import logging
import json

from ckp.core import settings as core_settings
from ckp.store import io as store_io
from dispatcher.core import DEFAULTS as SETTING_DEFAULTS
from dispatcher.core import load_settings
from dispatcher.runtime import Config as RuntimeConfig
from ckp.api import context as api_context

from ckp.api.result import ok
from ckp import settings as settings_module
from ckp.settings import definition as settings_definition, service as settings_service
log = logging.getLogger("cockpit")

PAGE_KEYS = ("quota_interval_minutes", "token_inputs_interval_minutes", "package_hosts", "fetch_policy")   # the settings the page edits today; a generic form for every definition entry is a later task


def field(key, scope=None, name=None):
    """One setting as a form field, from its definition (label, description, type, unit, the page's bounds, default) and its value."""
    s = settings_definition.BY_KEY[key]
    lo, hi = settings_definition.bounds(s)
    r = settings_service.get(key, scope, name)
    return dict(key=key, label=s["label"], description=s["description"], type=s["type"], unit=s["unit"], minimum=lo, maximum=hi,
                choices=list(s["choices"]) if s["choices"] else None, default=s["default"], scope=scope or s["scope"], name=name, value=r["data"]["value"] if r["ok"] else None, error=r["error"])


def save_setting(p, form):
    """Change one setting the page offers, by the owner (the page is the owner's alone), through `ckp.settings.set`, the function of
    `ckp settings set`; the change is logged to the project's action log. The service's Result: not ok with data None when refused
    (nothing changed), not ok with data when the setting changed but its job was not reloaded."""
    key = str(form.get("key") or "")
    if key not in PAGE_KEYS:
        return settings_service._result(False, error=f"the page does not edit the setting {key!r}")
    text = str(form.get("value", "")).strip()
    try:
        if settings_definition.BY_KEY[key]["type"].startswith("list:") and not text.startswith("["):
            value = text.replace(",", " ").split()   # the page's text field: the items separated by commas or blanks
        else:
            value = settings_service.parse(key, text)
    except ValueError as e:
        return settings_service._result(False, error=str(e))
    from ckp.api import queue as api_queue   # late, as in the service: the queue API imports this group's neighbours
    return settings_module.set(key, value, by="owner", action_log=api_queue.action_log_path(p))


def get_settings(p):
    """Current values (the defaults when the file is missing) with the cap on workers and the page's minimums."""
    f = api_context.settings_path(p)
    return dict(values=load_settings(f) if f.exists() else dict(SETTING_DEFAULTS), defaults=SETTING_DEFAULTS, minimums=core_settings.SETTING_MINIMUMS, maximums=core_settings.SETTING_MAXIMUMS,
                workers_cap=RuntimeConfig.image_workers, steering=api_context.CFG["steer"], fields=[field(k) for k in PAGE_KEYS])


def get_card_settings(p):
    """Current module-card options; the defaults when the file is missing or unreadable."""
    values = dict(core_settings.CARD_SETTING_DEFAULTS)
    try:
        values = core_settings.validate_card_settings(json.loads(api_context.card_settings_path(p).read_text()), strict=False)
    except FileNotFoundError:
        pass
    except (OSError, ValueError, AttributeError) as ex:
        log.warning("card settings of %s unreadable, using defaults: %s", p.get("name", ""), ex)
    return dict(values=values, defaults=core_settings.CARD_SETTING_DEFAULTS, choices=dict(churn_colour=list(core_settings.CARD_CHURN_COLOURS)), steering=api_context.CFG["steer"])


def save_card_settings(p, form):
    """Validate and write the module-card options atomically, mode 0600. ValueError on a refused value."""
    values = core_settings.validate_card_settings(form)
    f = api_context.card_settings_path(p)
    store_io.atomic_write_json(f, values, mode=0o600, indent=2)
    log.info("card settings saved for %s: %s", p.get("name", ""), values)
    return "card settings saved"


def save_settings(p, form):
    """Validate and write the settings file atomically, mode 0600. ValueError on a refused value."""
    values = core_settings.validate_settings(form, SETTING_DEFAULTS, RuntimeConfig.image_workers)
    f = api_context.settings_path(p)
    try:  # the list of served projects (spec 3c) is not on the form: kept as the file has it
        old = json.loads(api_context._read_text(f) or "{}")
    except ValueError:
        old = {}
    if isinstance(old, dict) and "projects" in old:
        values = dict(values, projects=old["projects"])
    store_io.atomic_write_json(f, values, mode=0o600, indent=2)
    log.info("dispatcher settings saved for %s: %s", p.get("name", ""), values)
    return "settings saved"


# ---------- API entry points (Result) ----------
def settings(ctx):
    """GET /api/settings: the Dispatcher settings with the page's limits."""
    return ok(get_settings(ctx.p))


def cardsettings(ctx):
    """GET /api/cardsettings: the module-card options."""
    return ok(get_card_settings(ctx.p))
