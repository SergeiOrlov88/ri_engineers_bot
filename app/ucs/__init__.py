from .base import UcsAdapter


def make_adapter(name: str) -> UcsAdapter:
    if name == "mock":
        from .mock import MockUcsAdapter

        return MockUcsAdapter()
    if name == "tdlib":
        from .tdlib import TdlibUcsAdapter

        return TdlibUcsAdapter()
    raise ValueError(f"Неизвестный UCS_ADAPTER: {name}")
