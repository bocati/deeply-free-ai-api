"""OpenAI-compatible `/v1/files` endpoints backed by the local FileStore.

Only the shape clients actually use is implemented: multipart upload, list, fetch
metadata, fetch content, delete. The id can then be referenced from a chat body as
`{"type": "file", "file": {"file_id": "file-…"}}`; `src/proxy/normalize.py` turns it
into text before the request reaches the upstream, which understands no file parts.
"""

from __future__ import annotations

import logging

from flask import Blueprint, Response, current_app, jsonify, request

log = logging.getLogger(__name__)

files_bp = Blueprint("files", __name__)

# One inline attachment limit for the whole API, matching the OpenAI default and
# keeping a single upload from filling the disk.
MAX_UPLOAD_BYTES = 64 * 1024 * 1024


def _error(message: str, status: int, code: str) -> tuple[Response, int]:
    return jsonify({"error": {"message": message, "type": "invalid_request_error", "code": code}}), status


def _store():
    return current_app.config["FILE_STORE"]


@files_bp.route("/v1/files", methods=["POST"])
def upload_file():
    store = _store()
    upload = request.files.get("file")
    if upload is None or not upload.filename:
        return _error("A multipart 'file' field is required.", 400, "missing_file")
    data = upload.read()
    if not data:
        return _error("Uploaded file is empty.", 400, "empty_file")
    if len(data) > MAX_UPLOAD_BYTES:
        return _error(
            f"Uploaded file exceeds the {MAX_UPLOAD_BYTES // (1024 * 1024)} MB limit.",
            413,
            "file_too_large",
        )
    media_type = upload.mimetype or "application/octet-stream"
    purpose = (request.form.get("purpose") or "assistants").strip() or "assistants"
    record = store.add(upload.filename, media_type, data, purpose=purpose)
    log.info("Stored attachment id=%s name=%r bytes=%s", record.id, record.filename, record.bytes)
    return jsonify(record.to_openai()), 200


@files_bp.route("/v1/files", methods=["GET"])
def list_files():
    store = _store()
    purpose = (request.args.get("purpose") or "").strip() or None
    return jsonify({"object": "list", "data": [record.to_openai() for record in store.list(purpose)]})


@files_bp.route("/v1/files/<file_id>", methods=["GET"])
def get_file(file_id: str):
    record = _store().get(file_id)
    if record is None:
        return _error(f"No such file: '{file_id}'", 404, "file_not_found")
    return jsonify(record.to_openai())


@files_bp.route("/v1/files/<file_id>/content", methods=["GET"])
def get_file_content(file_id: str):
    store = _store()
    record = store.get(file_id)
    data = store.read(file_id)
    if record is None or data is None:
        return _error(f"No such file: '{file_id}'", 404, "file_not_found")
    return Response(data, mimetype=record.media_type)


@files_bp.route("/v1/files/<file_id>", methods=["DELETE"])
def delete_file(file_id: str):
    if not _store().delete(file_id):
        return _error(f"No such file: '{file_id}'", 404, "file_not_found")
    return jsonify({"id": file_id, "object": "file", "deleted": True})
