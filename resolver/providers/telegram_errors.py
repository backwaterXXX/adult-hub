"""Errors the Telegram provider raises that callers must tell apart by type.

They live in their own leaf module so the ranges proxy can import them without pulling
the provider (and Telethon) into every module that only needs the type.
"""


class TelegramMessageNotFound(ValueError):
    """The referenced Telegram message is gone, so no byte of it can be served.

    Subclasses ValueError so every existing ``except ValueError`` keeps its old
    behaviour; the HTTP proxy catches it first to answer 404 instead of starting a
    response it cannot finish.
    """


class TelegramSourceTruncated(RuntimeError):
    """The source stopped early inside a range the file metadata says exists.

    Raised when the download iterator ends on its own before the requested window
    is delivered while ``offset + length`` is still within the declared file size.
    Ending the stream then would be indistinguishable from a complete response, so
    a vanished mid-range source would ship a short body under honest-looking
    headers and never be retried or counted as a failure.

    Subclasses RuntimeError, not OSError: the ASGI response layer reads ``OSError``
    from ``send()`` as a client that hung up, and would swallow a real source
    failure into a clean-looking end of stream.
    """
