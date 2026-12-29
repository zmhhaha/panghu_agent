"""Offline API and UI callback tests. Run python -m unittest -v test_local_images."""
import asyncio
import base64
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx
from PIL import Image

import local_images as local
from local_ui import query_local, submit_local, submit_processing

JOB = "a" * 32
PATH = f"{local.JOBS}/{JOB}"
PAYLOAD = {"request_id": "book.1:cover", "prompt": "春天的山村"}
AUTH = {"Authorization": "Bearer ui-only"}


def png(size=512, mode="RGB", compression=-1):
    out = io.BytesIO()
    Image.new(mode, (size, size), 128).save(out, format="PNG", compress_level=compression)
    return out.getvalue()


class LocalImagesTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        producer = Path(directory.name) / "producer.token"
        producer.write_text("queue-only")
        api = Path(directory.name) / "api.token"
        api.write_text("ui-only\n")
        env = patch.dict(os.environ, {
            "GPU_IMAGE_QUEUE_URL": "http://queue.ns.svc.cluster.local:8756",
            "GPU_IMAGE_PRODUCER_TOKEN_FILE": str(producer),
            "GPU_IMAGE_API_TOKEN_FILE": str(api),
            "API_BASE": "http://127.0.0.1:8000",
        })
        env.start()
        self.addCleanup(env.stop)

        self.calls = []
        self.data = png()
        self.job = dict(job_id=JOB, request_id=PAYLOAD["request_id"], state="queued",
                        attempts=0, error=None, image_sha256=None, created_at=1, updated_at=2)
        self.override = None
        original = httpx.AsyncClient

        def make_client(**kwargs):
            self.assertFalse(kwargs["trust_env"])
            self.assertFalse(kwargs["follow_redirects"])
            return original(transport=httpx.MockTransport(self.handler), **kwargs)

        http = patch.object(httpx, "AsyncClient", make_client)
        http.start()
        self.addCleanup(http.stop)
        app = FastAPI()
        app.include_router(local.router)
        self.client = TestClient(app)
        self.addCleanup(self.client.close)

    def handler(self, request):
        self.calls.append(request)
        if self.override:
            return self.override
        if request.url.path.endswith("/image"):
            return httpx.Response(200, content=self.data, headers={"Content-Type": "image/png"})
        return httpx.Response(202 if request.method == "POST" else 200, json=self.job)

    def test_disabled_and_unauthorized(self):
        for path in (PATH, PATH + "/image"):
            self.assertEqual(self.client.get(path).status_code, 401)
        self.assertEqual(self.client.post(local.JOBS, json=PAYLOAD,
                         headers={"Authorization": "Bearer queue-only"}).status_code, 401)
        for key, value in [
            ("GPU_IMAGE_QUEUE_URL", ""), ("GPU_IMAGE_QUEUE_URL", "http://example.invalid"),
            ("GPU_IMAGE_API_TOKEN_FILE", ""), ("GPU_IMAGE_PRODUCER_TOKEN_FILE", ""),
            ("GPU_IMAGE_API_TOKEN_FILE", os.environ["GPU_IMAGE_PRODUCER_TOKEN_FILE"]),
        ]:
            with patch.dict(os.environ, {key: value}):
                self.assertEqual(self.client.get(PATH, headers=AUTH).status_code, 503)
        self.assertFalse(self.calls)

    def test_submit_and_status(self):
        self.job["internal"] = "hidden"
        response = self.client.post(local.JOBS, json=PAYLOAD, headers=AUTH)
        self.assertEqual(response.status_code, 202)
        self.assertNotIn("operation", response.json())
        self.assertNotIn("hidden", response.text)
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertEqual(self.calls[0].headers["Authorization"], "Bearer queue-only")
        self.assertEqual(self.calls[0].url.path, local.JOBS)
        self.assertEqual(json.loads(self.calls[0].content), {
            "request_id": PAYLOAD["request_id"],
            "task": {"prompt": PAYLOAD["prompt"], "seed": 42, "steps": 25, "width": 512,
                     "height": 512, "image_base64": None},
        })
        self.job["state"] = "running"
        self.assertEqual(self.client.get(PATH, headers=AUTH).json()["state"], "running")
        self.assertEqual(self.client.get(PATH + "/image", headers=AUTH).status_code, 409)
        self.assertEqual(len(self.calls), 3)

    def test_edit_and_get_image(self):
        reference = base64.b64encode(png(1536)).decode()
        payload = dict(PAYLOAD, image_base64=reference, width=1344, height=768, steps=40, seed=0)
        self.assertEqual(self.client.post(local.JOBS, json=payload, headers=AUTH).status_code, 202)
        self.assertEqual(json.loads(self.calls[0].content)["task"]["image_base64"], reference)
        self.job.update(state="completed", image_sha256=hashlib.sha256(self.data).hexdigest())
        response = self.client.get(PATH + "/image", headers=AUTH)
        self.assertEqual(response.content, self.data)
        self.assertEqual(response.headers["content-type"], "image/png")
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.job.update(image_sha256="0" * 64)
        self.assertEqual(self.client.get(PATH + "/image", headers=AUTH).status_code, 502)
        self.data = b"not-png"
        self.job.update(image_sha256=hashlib.sha256(self.data).hexdigest())
        self.assertEqual(self.client.get(PATH + "/image", headers=AUTH).status_code, 502)

    def test_limits_and_redaction(self):
        for update in [
            {"prompt": " "}, {"prompt": "x" * 1001}, {"prompt": "x\x00"},
            {"request_id": "!"}, {"request_id": "a" * 129}, {"width": 257},
            {"width": 1344, "height": 800}, {"height": 224}, {"width": 1376},
            {"steps": True}, {"seed": 2**31}, {"steps": 41}, {"url": "private"},
            {"image_base64": "data:image/png;base64,AAAA"}, {"image_base64": "AAAA"},
            {"image_base64": base64.b64encode(png(1537)).decode()},
        ]:
            response = self.client.post(local.JOBS, headers=AUTH, json=dict(PAYLOAD, **update))
            self.assertEqual(response.status_code, 422, msg=list(update))
            self.assertNotIn(PAYLOAD["prompt"], response.text)
        oversized = self.client.post(local.JOBS, content=b"x" * (local.MAX_BODY + 1),
                                     headers={**AUTH, "Content-Type": "application/json"})
        self.assertEqual(oversized.status_code, 413)
        self.assertEqual(self.client.get(PATH + "x", headers=AUTH).status_code, 422)
        self.assertFalse(self.calls)

    def test_bad_responses(self):
        for response, code in [
            (httpx.Response(302, headers={"Location": "https://example.invalid"}), 502),
            (httpx.Response(409, text="private"), 409),
            (httpx.Response(500, text="private"), 502),
            (httpx.Response(200, json={**self.job, "job_id": "b" * 32}), 502),
            (httpx.Response(200, json={**self.job, "state": "completed"}), 502),
        ]:
            self.override = response
            result = self.client.get(PATH, headers=AUTH)
            self.assertEqual(result.status_code, code)
            self.assertNotIn("private", result.text)
        self.assertEqual(len(self.calls), 5)

    def test_ui_server_side_token_submission_and_recovery(self):
        values = ("修图", 512.0, 512, 42, 25, self.data, self.job["request_id"])
        job_id, text, image, retry = asyncio.run(submit_local(*values))
        self.assertEqual(job_id, JOB)
        self.assertEqual((image, retry), ("", ""))
        self.assertIn("排队", text)
        self.assertEqual(self.calls[-1].headers["Authorization"], AUTH["Authorization"])
        self.assertEqual(json.loads(self.calls[-1].content)["image_base64"],
                         base64.b64encode(self.data).decode())
        self.assertEqual(asyncio.run(query_local(JOB))[1], "")
        self.job.update(state="completed", image_sha256=hashlib.sha256(self.data).hexdigest())
        _, html = asyncio.run(query_local(JOB))
        self.assertIn("data:image/png;base64,", html)
        self.assertNotIn("ui-only", html)
        self.override = httpx.Response(500, text="private")
        self.assertEqual(asyncio.run(submit_local(*values))[-1], self.job["request_id"])
        self.assertNotIn("private", asyncio.run(query_local(JOB))[0])

    def test_processing_passes_only_the_exact_task_and_operation(self):
        encoded = base64.b64encode(png(1536, "RGBA")).decode()
        for operation in ("cutout", "upscale", "depth"):
            self.job.update(operation=operation, task={"private": "not public"})
            payload = dict(request_id=self.job["request_id"], operation=operation, image_base64=encoded)
            result = self.client.post(local.JOBS, headers=AUTH, json=payload)
            self.assertEqual(result.status_code, 202)
            self.assertEqual(result.json()["operation"], operation)
            self.assertNotIn("private", result.text)
            self.assertEqual(json.loads(self.calls[-1].content), {
                "request_id": payload["request_id"], "task": {"operation": operation, "image_base64": encoded}})
            self.assertEqual(self.client.get(PATH, headers=AUTH).json()["operation"], operation)
        self.job["operation"] = "cutout"
        self.assertEqual(self.client.post(local.JOBS, headers=AUTH, json=payload).status_code, 502)
        schema = self.client.get("/openapi.json").json()["paths"][local.JOBS]["post"]["requestBody"]
        self.assertEqual(len(schema["content"]["application/json"]["schema"]["oneOf"]), 2)

    def test_processing_rejects_generated_fields_invalid_png_and_oversize(self):
        payload = dict(request_id=self.job["request_id"], operation="cutout",
                       image_base64=base64.b64encode(self.data).decode())
        for change in [dict(prompt="private"), dict(seed=0), dict(steps=2), dict(width=512), dict(height=512),
                       dict(operation="other"), dict(operation=None), dict(url="private"),
                       dict(image_base64=None), dict(image_base64=""), dict(image_base64="AAAA"),
                       dict(image_base64="data:image/png;base64," + payload["image_base64"]),
                       dict(image_base64=base64.b64encode(png(1537)).decode()),
                       dict(image_base64=base64.b64encode(self.data.ljust(local.MAX_REFERENCE + 1, b"x")).decode())]:
            result = self.client.post(local.JOBS, headers=AUTH, json=dict(payload, **change))
            self.assertEqual(result.status_code, 422)
            self.assertNotIn("private", result.text)
            self.assertNotIn(payload["image_base64"], result.text)
        del payload["image_base64"]
        self.assertEqual(self.client.post(local.JOBS, headers=AUTH, json=payload).status_code, 422)
        self.assertFalse(self.calls)

    def test_processing_download_modes_sizes_and_original_limits(self):
        self.job.update(state="completed")
        for operation, mode, side, expected in [
            ("cutout", "RGBA", 513, 200), ("cutout", "RGB", 513, 502),
            ("depth", "L", 513, 200), ("depth", "RGBA", 513, 502),
            ("upscale", "RGB", 3072, 200), ("upscale", "RGBA", 1026, 200),
            ("upscale", "L", 1026, 502), ("upscale", "RGB", 3073, 502),
            (None, "RGB", 513, 502), (None, "RGB", 1536, 502),
        ]:
            self.data = png(side, mode)
            self.job.update(operation=operation, image_sha256=hashlib.sha256(self.data).hexdigest())
            result = self.client.get(PATH + "/image", headers=AUTH)
            self.assertEqual(result.status_code, expected, (operation, mode, side))
            if expected == 200:
                self.assertEqual(result.content, self.data)

    def test_upscale_accepts_large_download_and_rejects_over_24_mib(self):
        self.data = png(1536, "RGB", compression=0)
        self.assertGreater(len(self.data), local.MAX_PNG)
        self.job.update(operation="upscale", state="completed", image_sha256=hashlib.sha256(self.data).hexdigest())
        self.assertEqual(self.client.get(PATH + "/image", headers=AUTH).content, self.data)
        _, html = asyncio.run(query_local(JOB))
        self.assertEqual(html.count(base64.b64encode(self.data).decode()), 1)
        self.data = self.data.ljust(24 * 1024 * 1024 + 1, b"x")
        self.job.update(image_sha256=hashlib.sha256(self.data).hexdigest())
        self.assertEqual(self.client.get(PATH + "/image", headers=AUTH).status_code, 502)

    def test_ui_processing_upload_and_reuse_checked_job_with_no_prompt(self):
        self.job.update(operation="depth")
        request_id = self.job["request_id"]
        job_id, state, _, retry = asyncio.run(submit_processing("depth", "upload", self.data, "", request_id))
        self.assertEqual((job_id, retry), (JOB, ""))
        self.assertIn("深度图", state)
        payload = dict(operation="depth", image_base64=base64.b64encode(self.data).decode(), request_id=request_id)
        self.assertEqual(json.loads(self.calls[-1].content), payload)
        self.job.update(state="completed", image_sha256=hashlib.sha256(self.data).hexdigest())
        self.job.pop("operation")
        handler = self.handler

        def queue(request):
            if request.method == "POST":
                self.job.update(operation="depth", job_id="b" * 32, state="queued", image_sha256=None)
            return handler(request)

        self.handler = queue
        job_id, _, _, retry = asyncio.run(submit_processing("depth", "job", b"ignored", JOB, request_id))
        self.assertEqual((job_id, retry), ("b" * 32, ""))
        self.assertEqual([req.url.path for req in self.calls[-3:]], [PATH, PATH + "/image", local.JOBS])
        self.assertEqual(json.loads(self.calls[-1].content), payload)
        self.assertTrue(all(req.headers["Authorization"] == AUTH["Authorization"] for req in self.calls))

    def test_ui_processing_does_not_submit_missing_pending_or_corrupt_sources(self):
        for source, data, job in [("upload", None, ""), ("upload", b"bad", ""), ("job", None, ""),
                                  ("job", None, JOB), ("job", None, "../bad")]:
            self.assertEqual(asyncio.run(submit_processing("cutout", source, data, job, ""))[0], "")
        self.job.update(state="completed", image_sha256="0" * 64)
        self.assertEqual(asyncio.run(submit_processing("cutout", "job", None, JOB, ""))[0], "")
        self.assertFalse(any(req.method == "POST" for req in self.calls))
        self.override = httpx.Response(500, text="private")
        job_id, state, _, retry = asyncio.run(submit_processing("cutout", "upload", self.data, "", ""))
        self.assertEqual(job_id, "")
        self.assertNotIn("private", state)
        self.assertEqual(retry, json.loads(self.calls[-1].content)["request_id"])
