"""Authorize open Google work windows against only their addressed provider events."""
from contextlib import contextmanager

import google_host
from credentials import load_tokens
from host_sign_in import HostSignIn
from providers import ProviderError
from store import Store


class _ReadStore:
    def __init__(self, state_dir):
        self.state_dir = state_dir

    @contextmanager
    def _conn(self):
        with Store.read_cache(self.state_dir) as view, view._conn() as conn:
            yield conn


def _adapter(providers, account_id):
    # Reuse the same credential resolver as Calendar. In particular a moved
    # account must never fall back to a withdrawn local copy on host failure.
    if not account_id.startswith('google:'):
        raise ProviderError('auth', 'Expected the selected Google account')
    key = account_id.removeprefix('google:')
    session = providers.google_host
    binding = google_host._binding(session, key)
    adapter = providers.adapter_for(account_id)
    if adapter is None or adapter.account_id != account_id:
        raise ProviderError('auth', 'The selected Google account is unavailable')
    hosted = isinstance(adapter, google_host.HostGoogleAdapter)
    if hosted:
        if not adapter._connection_id:
            raise ProviderError('auth', 'The Google sign-in has no confirmed connection identity')
        adapter._pin_read_connection = True
    else:
        adapter._persist = None  # a work probe never writes the skill vault

    def grant(entry):
        return (entry.get('generation'), entry.get('refresh_token') or entry.get('access_token'))

    legacy_guard = adapter._legacy_guard
    old_grant = grant(providers.saved_accounts.get(key) or {})

    def unchanged(sent=False):
        if google_host._binding(session, key) != binding:
            raise ProviderError('auth', 'The selected Google account changed during verification')
        if not hosted:
            if legacy_guard:
                legacy_guard(sent)
            latest = load_tokens(providers.state_dir, str(providers.secrets.get('CALENDAR_TOKEN_KEY') or ''), create_key=False)
            if grant(latest.get(key) or {}) != old_grant:
                raise ProviderError('auth', 'The selected Google account changed during verification')

    adapter._legacy_guard = unchanged
    return adapter, unchanged


def resolver(settings, state_dir):
    from providers import Providers

    providers = Providers(settings, state_dir, host=HostSignIn(), read_only_vault=True)
    providers.google_host['store'] = _ReadStore(state_dir)
    return providers
