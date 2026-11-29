from __future__ import annotations

import unittest
from unittest.mock import patch

from api.request_limits import RequestBodyLimitMiddleware, SecurityHeadersMiddleware


class RequestLimitMiddlewareTests(unittest.IsolatedAsyncioTestCase):
    async def test_rejects_oversized_content_length_before_dispatch(self):
        dispatched = False
        sent = []

        async def app(scope, receive, send):
            nonlocal dispatched
            dispatched = True

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            sent.append(message)

        middleware = RequestBodyLimitMiddleware(app, max_bytes=4)
        await middleware({"type": "http", "headers": [(b"content-length", b"5")]}, receive, send)
        self.assertFalse(dispatched)
        self.assertEqual(sent[0]["status"], 413)
        self.assertIn((b"cache-control", b"no-store"), sent[0]["headers"])

    async def test_rejects_chunked_body_that_exceeds_limit(self):
        sent = []
        chunks = iter((b"123", b"456"))

        async def app(scope, receive, send):
            await receive()
            await receive()

        async def receive():
            return {"type": "http.request", "body": next(chunks), "more_body": True}

        async def send(message):
            sent.append(message)

        middleware = RequestBodyLimitMiddleware(app, max_bytes=4)
        await middleware({"type": "http", "headers": []}, receive, send)
        self.assertEqual(sent[0]["status"], 413)

    async def test_security_headers_are_added_without_overwriting_existing_values(self):
        sent = []

        async def app(scope, receive, send):
            await send({"type": "http.response.start", "status": 200,
                        "headers": [(b"x-frame-options", b"SAMEORIGIN")]})

        async def send(message):
            sent.append(message)

        await SecurityHeadersMiddleware(app)({"type": "http"}, None, send)
        values = dict(sent[0]["headers"])
        self.assertEqual(values[b"x-frame-options"], b"SAMEORIGIN")
        self.assertEqual(values[b"x-content-type-options"], b"nosniff")
        self.assertEqual(values[b"referrer-policy"], b"strict-origin-when-cross-origin")
        self.assertEqual(values[b"permissions-policy"], b"camera=(), microphone=(self), geolocation=()")


class MainApplicationHardeningTests(unittest.TestCase):
    def test_main_app_applies_security_headers_to_health(self):
        from fastapi.testclient import TestClient
        from api.main import app

        with patch("api.main.get_index_status", return_value={"chunks_loaded": 0, "index_ready": False}):
            response = TestClient(app).get("/health")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["x-content-type-options"], "nosniff")
        self.assertEqual(response.headers["x-frame-options"], "DENY")
        self.assertIn("microphone=(self)", response.headers["permissions-policy"])

    def test_main_app_rejects_large_declared_chat_body_before_validation(self):
        from fastapi.testclient import TestClient
        from api.main import app

        response = TestClient(app).post(
            "/api/v1/chat", content=b"{}",
            headers={"Content-Type": "application/json", "Content-Length": str(12 * 1024 * 1024 + 1)},
        )
        self.assertEqual(response.status_code, 413)
        self.assertEqual(response.json(), {"detail": "Request body is too large."})
        self.assertEqual(response.headers["cache-control"], "no-store")


if __name__ == "__main__":
    unittest.main()
