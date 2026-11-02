from app.email.provider import ProviderEmail


class FakeEmailProvider:
    def __init__(
        self,
        messages: list[ProviderEmail] | None = None,
        failures: list[Exception] | None = None,
    ) -> None:
        self.messages = list(messages or [])
        self.failures = list(failures or [])

    def fetch_messages(self) -> list[ProviderEmail]:
        if self.failures:
            raise self.failures.pop(0)
        return list(self.messages)
