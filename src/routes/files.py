"""OpenAI-compatible `/v1/files` endpoints backed by the local FileStore.

Only the shape clients actually use is implemented: multipart upload, list, fetch
metadata, fetch content, delete. The id can then be referenced from a chat body as
`{"type": "file", "file": {"file_id": "file-…"}}`; `src/proxy/normalize.py` turns it
into text before the request reaches the upstream, which understands no file parts.

Every route takes the same dashboard token as the admin UI. Without it, anyone who
could reach the port could list, read and delete every attachment, and could upload
`text/html` that the browser then runs on this origin.
"""

from __future__ import annotations

import logging

from flask import Blueprint, Response, current_app, jsonify, request

from src.routes.dashboard import require_dashboard_auth

log = logging.getLogger(__name__)

files_bp = Blueprint("files", __name__)

# One inline attachment limit for the whole API, matching the OpenAI default and
# keeping a single upload from filling the disk.
MAX_UPLOAD_BYTES = 64 * 1024 * 1024

# Types safe to render inline. Anything else downloads, so an uploaded document can
# never execute on this origin.
_INLINE_SAFE_PREFIXES = ("image/", "audio/", "video/")
_INLINE_SAFE_TYPES = {"application/pdf"}


def _error(message: str, status: int, code: str) -> tuple[Response, int]:
    return jsonify({"error": {"message": message, "type": "invalid_request_error", "code": code}}), status


def _store():
    return current_app.config["FILE_STORE"]


def _is_inline_safe(media_type: str) -> bool:
    kind = (media_type or "").split(";", 1)[0].strip().lower()
    return kind in _INLINE_SAFE_TYPES or kind.startswith(_INLINE_SAFE_PREFIXES)


def _too_large():
    return _error(
        f"Uploaded file exceeds the {MAX_UPLOAD_BYTES // (1024 * 1024)} MB limit.",
        413,
        "file_too_large",
    )


@files_bp.route("/v1/files", methods=["POST"])
@require_dashboard_auth
def upload_file():
    store = _store()
    upload = request.files.get("file")
    if upload is None or not upload.filename:
        return _error("A multipart 'file' field is required.", 400, "missing_file")

    # Check the declared size before touching the stream: reading first and testing
    # after means one request can allocate the whole disk or RAM.
    declared = getattr(upload, "content_length", None)
    if declared is not None and declared > MAX_UPLOAD_BYTES:
        return _too_large()
    data = upload.read(MAX_UPLOAD_BYTES + 1)
    if not data:
        return _error("Uploaded file is empty.", 400, "empty_file")
    if len(data) > MAX_UPLOAD_BYTES:
        return _too_large()

    media_type = upload.mimetype or "application/octet-stream"
    purpose = (request.form.get("purpose") or "assistants").strip() or "assistants"
    record = store.add(upload.filename, media_type, data, purpose=purpose)
    log.info("Stored attachment id=%s name=%r bytes=%s", record.id, record.filename, record.bytes)
    return jsonify(record.to_openai()), 200


@files_bp.route("/v1/files", methods=["GET"])
@require_dashboard_auth
def list_files():
    store = _store()
    purpose = (request.args.get("purpose") or "").strip() or None
    return jsonify({"object": "list", "data": [record.to_openai() for record in store.list(purpose)]})


@files_bp.route("/v1/files/<file_id>", methods=["GET"])
@require_dashboard_auth
def get_file(file_id: str):
    record = _store().get(file_id)
    if record is None:
        return _error(f"No such file: '{file_id}'", 404, "file_not_found")
    return jsonify(record.to_openai())


@files_bp.route("/v1/files/<file_id>/content", methods=["GET"])
@require_dashboard_auth
def get_file_content(file_id: str):
    store = _store()
    record = store.get(file_id)
    if record is None:
        return _error(f"No such file: '{file_id}'", 404, "file_not_found")
    data = store.read(file_id)
    if data is None:
        return _error(f"No such file: '{file_id}'", 404, "file_not_found")
    inline = _is_inline_safe(record.media_type)
    disposition = "inline" if inline else "attachment"
    # A client-declared type is only echoed for a type that cannot execute here;
    # everything else is served as an opaque download.
    media_type = record.media_type if inline else "application/octet-stream"
    filename = (record.filename or "attachment").replace('"', "")
    return Response(
        data,
        mimetype=media_type,
        headers={
            "Content-Disposition": f'{disposition}; filename="{filename}"',
            "X-Content-Type-Options": "nosniff",
        },
    )


@files_bp.route("/v1/files/<file_id>", methods=["DELETE"])
@require_dashboard_auth
def delete_file(file_id: str):
    if not _store().delete(file_id):
        return _error(f"No such file: '{file_id}'", 404, "file_not_found")
    return jsonify({"id": file_id, "object": "file", "deleted": True})
