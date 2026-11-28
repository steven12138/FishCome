class NativeError(RuntimeError):
    """WeChat is not in the state this adapter can safely operate on."""


class SnapshotChanged(NativeError):
    """The native chat model changed while it was being read."""


class StaleReply(NativeError):
    """A new incoming message appeared before the automated reply was sent."""


class DeliveryError(RuntimeError):
    """A send stopped in a known state, such as draft, stale_reply or unconfirmed."""

    def __init__(self, message: str, *, code: str, sent: int = 0):
        super().__init__(message)
        self.code = code
        self.sent = sent
