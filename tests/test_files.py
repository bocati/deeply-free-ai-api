"""Tests for the OpenAI-compatible `/v1/files` shape."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from pathlib import Path

from flask import Flask

from src.files.store import FileStore
from src.routes.files import files_bp


class FilesApiTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        app = Flask(__name__)
        self.store = FileStore(Path(self._tmp.name))
        app.config["FILE_STORE"] = self.store
        app.register_blueprint(files_bp)
        self.client = app.test_client()

    def _upload(self, name: str, data: bytes, purpose: str):
        return self.client.post(
            "/v1/files",
            data={"file": (io.BytesIO(data), name), "purpose": purpose},
            content_type="multipart/form-data",
        )

    def test_upload_returns_the_openai_file_object(self):
        resp = self._upload("notes.txt", b"hello", "batch")

        self.assertEqual(resp.status_code, 200)
        body = resp.get_json()
        self.assertEqual(body["object"], "file")
        self.assertEqual(body["filename"], "notes.txt")
        self.assertEqual(body["bytes"], 5)
        self.assertEqual(body["purpose"], "batch")
        self.assertEqual(body["status"], "processed")

    def test_list_filters_by_purpose_and_defaults_to_all(self):
        self._upload("a.txt", b"a", "assistants")
        self._upload("b.txt", b"b", "batch")

        everything = self.client.get("/v1/files").get_json()["data"]
        batches = self.client.get("/v1/files?purpose=batch").get_json()["data"]

        self.assertEqual(len(everything), 2)
        self.assertEqual([item["filename"] for item in batches], ["b.txt"])
        self.assertEqual(batches[0]["purpose"], "batch")

    def test_legacy_metadata_without_purpose_defaults_to_assistants(self):
        record = self.store.add("old.txt", "text/plain", b"old")
        meta_path = self.store.directory / f"{record.id}.json"
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        meta.pop("purpose", None)
        meta_path.write_text(json.dumps(meta), encoding="utf-8")

        self.assertEqual(self.store.get(record.id).purpose, "assistants")
        body = self.client.get(f"/v1/files/{record.id}").get_json()
        self.assertEqual(body["purpose"], "assistants")
        self.assertEqual(body["status"], "processed")


if __name__ == "__main__":
    unittest.main()
