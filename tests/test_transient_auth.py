"""Transient cloud errors must retry, not demand a manual reauth (#36).

mower_login() raises NavimowAuthError on "no uid" whatever the code, and
_reauth() wraps a passport refresh failure the same way. A communication
blip (4101) or an app-version/server answer (90060) therefore used to reach
the coordinator as an auth error and turn a momentary outage into a permanent
"Re-authentication required". The coordinator now reauths only for codes that
really mean the session is dead, and retries everything else.
"""
import asyncio
from types import SimpleNamespace

import pytest

from custom_components.navimow_pro import coordinator as coord_mod
from custom_components.navimow_pro.api import NavimowAuthError
from custom_components.navimow_pro.const import CONF_DEVICE_ID, CONF_VEHICLE_SN


def make_co():
    entry = SimpleNamespace(
        entry_id="e1", options={},
        data={CONF_DEVICE_ID: "t", CONF_VEHICLE_SN: "t"},
    )
    co = coord_mod.NavimowCoordinator(SimpleNamespace(), entry)

    async def run(func, *args):
        return func(*args)

    co.hass = SimpleNamespace(async_add_executor_job=run)
    co._persist_session = lambda: None
    return co


def _poll_raising(err):
    def poll():
        raise err
    return poll


# Codes that genuinely mean the session/token is no longer valid: the whole
# 4019xx family, plus the listed token/kick codes.
@pytest.mark.parametrize("code", [401903, 401900, 401999, 90016, 1005])
def test_real_auth_codes_demand_reauth(code):
    co = make_co()
    co._fetch_blocking = _poll_raising(NavimowAuthError(code, "session gone"))
    with pytest.raises(coord_mod.ConfigEntryAuthFailed):
        asyncio.run(co._async_update_data())


# Transient errors that merely surfaced as a NavimowAuthError (no uid on a
# cloud blip, a refresh that failed for a non-session reason, timeouts, 5xx,
# or a missing code): these must retry, never prompt a reauth.
@pytest.mark.parametrize("code", [4101, 90060, None, 500, "timeout"])
def test_transient_errors_retry_instead_of_reauth(code):
    co = make_co()
    co._fetch_blocking = _poll_raising(
        NavimowAuthError(code, "mower login returned no uid: Communication error")
    )
    # UpdateFailed and ConfigEntryAuthFailed are siblings, so pytest.raises here
    # also asserts it did NOT escalate to a reauth prompt.
    with pytest.raises(coord_mod.UpdateFailed):
        asyncio.run(co._async_update_data())
