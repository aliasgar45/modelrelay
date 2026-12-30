"""Rejects oversized request bodies before they are read into memory."""

from __future__ import annotations

from starlette.responses import JSONResponse


class BodyTooLarge(Exception):
    pass


class BodyLimitMiddleware:
    """
    FastAPI reads the whole body before it checks the API key, so without this
    anyone could fill the server's memory.
    """

    def __init__(self, app, max_bytes: int) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        too_large = JSONResponse(
            status_code=413,
            content={
                "error": {
                    "message": f"Request body is larger than {self.max_bytes} bytes.",
                    "type": "invalid_request_error",
                    "code": "request_too_large",
                }
            },
            headers={"Connection": "close"},
        )
        declared = dict(scope["headers"]).get(b"content-length", b"0")
        if declared.isdigit() and int(declared) > self.max_bytes:
            await too_large(scope, receive, send)
            return

        # The header can be missing (chunked uploads), so count bytes as well.
        received = 0
        exceeded = False

        async def limited_receive():
            nonlocal received, exceeded
            message = await receive()
            received += len(message.get("body", b""))
            if received > self.max_bytes:
                exceeded = True
                raise BodyTooLarge
            return message

        async def replace_response(message) -> None:
            # FastAPI turns our exception into its own 400; send the 413 instead.
            if not exceeded:
                await send(message)

        try:
            await self.app(scope, limited_receive, replace_response)
        except BodyTooLarge:
            pass
        if exceeded:
            await too_large(scope, receive, send)
