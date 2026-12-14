"""Integration faults the user can act on.

A disconnected integration is not a server error. The request was well formed,
the service is healthy, and the only thing missing is an OAuth connection the
user can restore in one click -- but it arrived as a bare ValueError, was
caught by the orchestrator's `except Exception`, and reached the user as
"Unable to complete that request right now. Please try again." Trying again
cannot help, and nothing in that sentence says why.

Raised as its own type rather than carrying a flag on ValueError so that the
handler can distinguish "you need to reconnect GitHub" from "GitHub returned
a 500", which need different words and different status codes.
"""


class IntegrationNotConnected(Exception):
    """An integration was used before the user connected it.

    `provider` is the user-facing name, used to build the message and to tell
    the client which connection to offer. It is a fixed string from this
    codebase, never user input.
    """

    def __init__(self, provider: str):
        self.provider = provider

        super().__init__(f"{provider} is not connected.")

    @property
    def detail(self) -> str:
        """The sentence the user reads."""

        return (
            f"{self.provider} is not connected. "
            f"Please reconnect {self.provider} in Settings and try again."
        )
