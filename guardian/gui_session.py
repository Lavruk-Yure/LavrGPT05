"""G07-03/04: локальні наміри та RAM_ONLY, без керування процесами."""

from guardian.guardian_config import Intent, PROFILE_NAMES
from guardian.guardian_credentials import CredentialStore, LgePasswordStore
from guardian.worker_ipc import MAX_FIELD


BROKERS = ('IB_GATEWAY', 'TWS')


class GuiSession:
    """Підготовка сеансу; не пише intent на диск і не виконує tick."""

    def __init__(self):
        self.store = CredentialStore()
        self.lge_password = LgePasswordStore()
        self.intents: dict[str, Intent] = dict.fromkeys(PROFILE_NAMES, Intent.STOP)

    def put(self, profile, username, password):
        """Перевіряє контракт IPC та затирає вхідні буфери."""
        try:
            if profile not in BROKERS or self.intents[profile] != Intent.STOP:
                raise ValueError('CREDENTIAL_EDIT_BLOCKED')
            for value in (username, password):
                if not isinstance(value, bytearray) or not 0 < len(value) <= MAX_FIELD:
                    raise ValueError('INVALID_CREDENTIAL_LENGTH')
                if 0 in value:
                    raise ValueError('INVALID_CREDENTIAL')
                if profile == 'TWS' and any(not 32 <= byte <= 126 for byte in value):
                    raise ValueError('TWS_ASCII_REQUIRED')
            self.store.put(profile, username, password)
        finally:
            for value in (username, password):
                if isinstance(value, bytearray):
                    value[:] = b'\x00' * len(value)

    def put_lge_password(self, password):
        try:
            if self.intents['LGE'] != Intent.STOP:
                raise ValueError('CREDENTIAL_EDIT_BLOCKED')
            self.lge_password.put(password)
        finally:
            if isinstance(password, bytearray):
                password[:] = b'\x00' * len(password)

    def has_credentials(self, profile):
        if profile == 'LGE':
            return self.lge_password.has_password()
        return self.store.has_credentials(profile)

    def request_run(self, profile, paths):
        if profile not in self.intents or not paths.get(profile):
            raise ValueError('PROFILE_PATH_REQUIRED')
        if profile in BROKERS:
            if not self.store.has_credentials(profile):
                raise ValueError('CREDENTIALS_REQUIRED')
            if any(self.intents[name] == Intent.RUN for name in BROKERS
                   if name != profile):
                raise ValueError('OTHER_BROKER_RUN')
        else:
            if not any(self.intents[name] == Intent.RUN for name in BROKERS):
                raise ValueError('BROKER_RUN_REQUIRED')
            if not self.lge_password.has_password():
                raise ValueError('LGE_PASSWORD_REQUIRED')
        self.intents[profile] = Intent.RUN

    def stop(self, profile):
        if profile not in self.intents:
            raise ValueError('UNKNOWN_PROFILE')
        was_running = self.intents[profile] == Intent.RUN
        self.intents[profile] = Intent.STOP
        if profile in BROKERS:
            if was_running:
                self.intents['LGE'] = Intent.STOP
                self.lge_password.clear()
            self.store.clear(profile)
        else:
            self.lge_password.clear()

    def reset(self):
        for profile in BROKERS:
            self.stop(profile)
        self.stop('LGE')

    def close(self):
        self.store.close()
        self.lge_password.close()
        self.intents = dict.fromkeys(PROFILE_NAMES, Intent.STOP)
