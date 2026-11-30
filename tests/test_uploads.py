# tests/test_uploads.py
"""Form data and uploaded files: every file is an UploadFile that stays open until the endpoint
has returned (or, for a Response the endpoint returns, until that response is closed)."""

import io
import json
from typing import List, Optional

import frappe
import pytest
from conftest import call_route, release, wsgi_route  # pytest puts tests/ on sys.path (no __init__.py)
from fastapi import File, Form, UploadFile
from werkzeug.wrappers import Response as WerkzeugResponse

from frappeapi import FrappeAPI
from frappeapi.exceptions import RequestValidationError
from frappeapi.responses import JSONResponse, Response

app = FrappeAPI(title="uploads", fastapi_path_format=True)


@app.post("/uploads/one")
def one(file: UploadFile = File(...)) -> dict:
	return {
		"name": file.filename,
		"type": file.content_type,
		"size": file.size,
		"disposition": file.headers.get("content-disposition"),
		"body": file.file.read().decode(),
	}


@app.post("/uploads/raw")
def raw(file: bytes = File(...)) -> dict:
	return {"size": len(file)}


@app.post("/uploads/many")
def many(files: List[UploadFile] = File(...)) -> dict:
	return {"names": [f.filename for f in files], "bodies": [f.file.read().decode() for f in files]}


@app.post("/uploads/many-bytes")
def many_bytes(files: List[bytes] = File(...)) -> dict:
	return {"bodies": [f.decode() for f in files]}


@app.post("/uploads/form-then-bytes")
def form_then_bytes(note: str = Form(...), file: bytes = File(...)) -> dict:
	return {"note": note, "file": file.decode()}


@app.post("/uploads/form-then-bytes-list")
def form_then_bytes_list(note: str = Form(...), files: List[bytes] = File(...)) -> dict:
	return {"note": note, "files": [f.decode() for f in files]}


@app.post("/uploads/form-then-optional-bytes")
def form_then_optional_bytes(note: str = Form(...), file: Optional[bytes] = File(None)) -> dict:
	return {"note": note, "file": file.decode() if file is not None else None}


@app.post("/uploads/optional")
def optional(note: str = Form(...), file: Optional[UploadFile] = File(None)) -> dict:
	return {"note": note, "file": file.filename if file else None}


@app.post("/uploads/optional-only")
def optional_only(note: Optional[str] = Form(None), file: Optional[UploadFile] = File(None)) -> dict:
	return {"note": note, "file": file.filename if file else None}


@app.post("/uploads/with-count")
def with_count(count: int = Form(...), file: UploadFile = File(...)) -> dict:
	return {"count": count}


@app.post("/uploads/fails")
def fails(file: UploadFile = File(...)) -> dict:
	raise ValueError("boom")


HANDED = []  # the real streams a returned Response took (request.files then holds stand-ins)


@app.post("/uploads/echo")
def echo(file: UploadFile = File(...)) -> WerkzeugResponse:
	HANDED[:] = [file.file]
	return WerkzeugResponse(file.file, mimetype="application/octet-stream")  # read when the body is sent


@app.post("/uploads/echo-passthrough")
def echo_passthrough(file: UploadFile = File(...)) -> WerkzeugResponse:
	HANDED[:] = [file.file]
	return WerkzeugResponse(file.file, mimetype="application/octet-stream", direct_passthrough=True)


@app.post("/uploads/echo-wrapped")
def echo_wrapped(file: UploadFile = File(...)) -> WerkzeugResponse:
	from werkzeug.wsgi import wrap_file

	HANDED[:] = [file.file]
	return WerkzeugResponse(wrap_file(frappe.request.environ, file.file), direct_passthrough=True)


@app.post("/uploads/ack")
def ack(file: UploadFile = File(...)) -> Response:
	HANDED[:] = [file.file]
	return Response(content=b"ok")


@app.post("/uploads/tags")
def tags(tags: List[str] = Form(...)) -> dict:
	return {"tags": tags}


def _file(body=b"hello", name="a.csv", content_type="text/csv"):
	return (io.BytesIO(body), name, content_type)


def _stored(field="file"):
	return frappe.local.request.files.getlist(field)


def test_upload_is_open_in_the_route():
	r = call_route(app, "/uploads/one", "POST", {"file": _file()})
	assert r.status_code == 200, r.get_data()
	body = json.loads(r.get_data())
	assert body["name"] == "a.csv"
	assert body["type"] == "text/csv"
	assert body["body"] == "hello"


def test_large_upload_is_open_in_the_route():
	big = b"x" * (2 * 1024 * 1024)
	r = call_route(app, "/uploads/one", "POST", {"file": _file(big, "big.bin", "application/octet-stream")})
	assert r.status_code == 200, r.get_data()
	assert len(json.loads(r.get_data())["body"]) == len(big)


def test_upload_has_size_and_part_headers():
	r = call_route(app, "/uploads/one", "POST", {"file": _file(b"12345")})
	body = json.loads(r.get_data())
	assert body["size"] == 5
	assert body["disposition"] == 'form-data; name="file"; filename="a.csv"'


def test_arabic_filename():
	r = call_route(app, "/uploads/one", "POST", {"file": _file(name="أصناف.xlsx")})
	assert r.status_code == 200, r.get_data()
	assert json.loads(r.get_data())["name"] == "أصناف.xlsx"


def test_content_type_is_none_when_the_part_has_none():
	multipart = b'--B\r\nContent-Disposition: form-data; name="file"; filename="a.bin"\r\n\r\nhello\r\n--B--\r\n'
	r = call_route(app, "/uploads/one", "POST", multipart, headers={"Content-Type": "multipart/form-data; boundary=B"})
	assert r.status_code == 200, r.get_data()
	body = json.loads(r.get_data())
	assert body["type"] is None
	assert body["body"] == "hello"


def test_bytes_upload_still_reads():
	r = call_route(app, "/uploads/raw", "POST", {"file": (io.BytesIO(b"12345"), "a.bin")})
	assert json.loads(r.get_data()) == {"size": 5}


def test_closed_after_the_request():
	call_route(app, "/uploads/one", "POST", {"file": _file()})
	assert _stored()[0].stream.closed


def test_many_files_in_one_field():
	r = call_route(app, "/uploads/many", "POST", {"files": [_file(b"1", "a.csv"), _file(b"2", "b.csv")]})
	assert r.status_code == 200, r.get_data()
	assert json.loads(r.get_data()) == {"names": ["a.csv", "b.csv"], "bodies": ["1", "2"]}
	assert all(f.stream.closed for f in _stored("files"))


def test_many_files_as_bytes():
	r = call_route(app, "/uploads/many-bytes", "POST", {"files": [_file(b"1"), _file(b"2")]})
	assert r.status_code == 200, r.get_data()
	assert json.loads(r.get_data()) == {"bodies": ["1", "2"]}


def test_optional_file_not_sent():
	r = call_route(app, "/uploads/optional", "POST", {"note": "n"})
	assert r.status_code == 200, r.get_data()
	assert json.loads(r.get_data()) == {"note": "n", "file": None}


def test_closed_on_422():
	r = call_route(app, "/uploads/with-count", "POST", {"count": "x", "file": _file()})
	assert r.status_code == 422
	assert _stored()[0].stream.closed


def test_closed_when_the_endpoint_raises():
	r = call_route(app, "/uploads/fails", "POST", {"file": _file()})
	assert r.status_code == 500
	assert _stored()[0].stream.closed


def test_a_returned_response_can_stream_the_upload():
	r = call_route(app, "/uploads/echo", "POST", {"file": _file(b"streamed")})
	assert r.get_data() == b"streamed"
	r.close()
	assert HANDED[0].closed


def test_a_returned_response_closes_the_uploads():
	r = call_route(app, "/uploads/ack", "POST", {"file": _file()})
	assert r.get_data() == b"ok"
	assert not HANDED[0].closed
	r.close()
	assert HANDED[0].closed


@pytest.mark.parametrize("size", [5, 700_000])  # in memory, and rolled over to a temp file
@pytest.mark.parametrize("path", ["/uploads/echo", "/uploads/echo-passthrough", "/uploads/echo-wrapped"])
def test_a_returned_response_streams_the_upload_through_the_wsgi_wrapper(path, size):
	"""werkzeug's Request.application closes request.files when Frappe's app returns, before
	the server sends the body: the upload must still stream, and close once it was sent."""
	body = b"z" * size
	status, _headers, sent = wsgi_route(app, path, data={"file": _file(body, "a.bin")})
	assert status.startswith("200"), sent[:300]
	assert sent == body
	assert HANDED[0].closed


def test_uploads_close_through_the_wsgi_wrapper():
	status, _headers, sent = wsgi_route(app, "/uploads/one", data={"file": _file()})
	assert status.startswith("200"), sent
	assert json.loads(sent)["body"] == "hello"


def test_repeated_form_fields():
	r = call_route(app, "/uploads/tags", "POST", {"tags": ["a", "b"]})
	assert r.status_code == 200, r.get_data()
	assert json.loads(r.get_data()) == {"tags": ["a", "b"]}


# --- contract app ---

contract_app = FrappeAPI(title="uploads-contract", fastapi_path_format=True, contract_app="uploads_app")


@contract_app.post("/uploads-contract/v1/one")
def contract_one(file: UploadFile = File(...)) -> dict:
	return {"body": file.file.read().decode()}


@pytest.fixture
def contract_release(monkeypatch):
	release(
		monkeypatch,
		environment="test",
		clients={"client-app": {"current": "2.4.0", "minimum": "2.3.0"}},
		enforce_min_versions=True,
		legacy_codes=False,
	)


def test_contract_app_upload(contract_release):
	headers = {"X-Client-App": "client-app", "X-Client-Version": "2.4.0", "X-Client-Contract": "2"}
	r = call_route(contract_app, "/uploads-contract/v1/one", "POST", {"file": _file()}, headers=headers)
	assert r.status_code == 200, r.get_data()
	assert json.loads(r.get_data()) == {"body": "hello"}
	assert r.headers["X-Server-Contract"] == "2"
	assert _stored()[0].stream.closed


# --- bytes params, whatever the field order (study I1) ---


def test_bytes_after_a_form_field():
	r = call_route(app, "/uploads/form-then-bytes", "POST", {"note": "n", "file": _file(b"abc")})
	assert r.status_code == 200, r.get_data()
	assert json.loads(r.get_data()) == {"note": "n", "file": "abc"}


def test_bytes_list_after_a_form_field():
	r = call_route(app, "/uploads/form-then-bytes-list", "POST", {"note": "n", "files": [_file(b"1"), _file(b"2")]})
	assert r.status_code == 200, r.get_data()
	assert json.loads(r.get_data()) == {"note": "n", "files": ["1", "2"]}


def test_optional_bytes_after_a_form_field():
	r = call_route(app, "/uploads/form-then-optional-bytes", "POST", {"note": "n", "file": _file(b"abc")})
	assert json.loads(r.get_data()) == {"note": "n", "file": "abc"}
	r = call_route(app, "/uploads/form-then-optional-bytes", "POST", {"note": "n"})
	assert json.loads(r.get_data()) == {"note": "n", "file": None}


def test_a_text_part_in_a_bytes_list_is_a_422():
	r = call_route(app, "/uploads/form-then-bytes-list", "POST", {"note": "n", "files": [_file(b"1"), "text"]})
	assert r.status_code == 422, r.get_data()
	(error,) = json.loads(r.get_data())["detail"]
	# werkzeug keeps text parts and files apart, so the index counts text parts first
	assert error["loc"] == ["body", "files", 0]
	assert error["type"] == "value_error"
	assert error["input"] == "text"


def test_bytes_are_read_from_the_start_even_after_someone_read_the_stream():
	from werkzeug.test import EnvironBuilder

	route = next(r for r in app.router.routes if r.user_defined_fastapi_path_segment == "/uploads/raw")
	frappe.local.request = EnvironBuilder(
		path="/api/uploads/raw", method="POST", data={"file": _file(b"12345")}
	).get_request()
	frappe.local.request.path_params = {}
	frappe.local.form_dict = frappe._dict()
	frappe.local.request.files["file"].read()  # e.g. a before_request hook
	r = route.handle_request()
	assert json.loads(r.get_data()) == {"size": 5}


# --- a 422 describes an upload, never dumps or reads it (study I3) ---

SEEN = {}
described = FrappeAPI(title="uploads-described", fastapi_path_format=True)


@described.exception_handler(RequestValidationError)
def _record(request, exc):
	SEEN.update(errors=exc.errors(), body=exc.body, position=request.files["note"].stream.tell())
	return JSONResponse(content={"detail": exc.errors()}, status_code=422)


@described.post("/uploads-described/note")
def described_note(note: str = Form(...)) -> dict:
	return {"note": note}


@app.post("/uploads/note")
def note_only(note: str = Form(...)) -> dict:
	return {"note": note}


def test_a_file_where_text_is_expected_is_described_not_dumped():
	r = call_route(app, "/uploads/note", "POST", {"note": _file(b"a\n" * 1000)})
	assert r.status_code == 422
	(error,) = json.loads(r.get_data())["detail"]
	assert error["loc"] == ["body", "note"]
	assert error["input"] == {"filename": "a.csv", "content_type": "text/csv", "size": 2000}


def test_the_validation_error_never_reads_the_upload():
	SEEN.clear()
	r = call_route(described, "/uploads-described/note", "POST", {"note": _file(b"a\n" * 1000)})
	assert r.status_code == 422
	assert SEEN["position"] == 0  # nothing iterated the upload to build the error
	assert SEEN["errors"][0]["input"] == {"filename": "a.csv", "content_type": "text/csv", "size": 2000}
	assert not any(isinstance(v, UploadFile) for _k, v in SEEN["body"].multi_items())


# --- size: a route's max_upload_size, and a chunked body werkzeug cut at the cap (study I2, M2) ---


@app.post("/uploads/small", max_upload_size=1000)
def small(file: UploadFile = File(...)) -> dict:
	return {"size": file.size}


def _envelope(r):
	return json.loads(r.get_data())


def test_max_upload_size_refuses_a_larger_body_with_413():
	r = call_route(app, "/uploads/small", "POST", {"file": _file(b"x" * 2000)})
	assert r.status_code == 413
	assert _envelope(r) == {
		"success": False,
		"message": "The request is too large",
		"error_code": "payload_too_large",
		"data": None,
	}


def test_max_upload_size_accepts_a_smaller_body():
	r = call_route(app, "/uploads/small", "POST", {"file": _file(b"x" * 100)})
	assert r.status_code == 200, r.get_data()
	assert _envelope(r) == {"size": 100}


def test_a_guest_gets_401_before_the_size_check(guest):
	r = call_route(app, "/uploads/small", "POST", {"file": _file(b"x" * 2000)})
	assert r.status_code == 401


def _chunked(route_path, body, cap):
	"""A Transfer-Encoding: chunked request (no Content-Length) under Frappe's max_content_length."""
	from werkzeug.test import EnvironBuilder
	from werkzeug.wrappers import Request

	route = next(r for r in app.router.routes if r.user_defined_fastapi_path_segment == route_path)
	env = EnvironBuilder(path="/api" + route_path, method="POST").get_environ()
	env.pop("CONTENT_LENGTH", None)
	env.update(
		CONTENT_TYPE="multipart/form-data; boundary=B",
		HTTP_TRANSFER_ENCODING="chunked",
		**{"wsgi.input": io.BytesIO(body), "wsgi.input_terminated": True},
	)
	frappe.local.request = request = Request(env)
	request.max_content_length = cap  # frappe.app.init_request: site max_file_size or 25 MB
	request.path_params = {}
	frappe.local.form_dict = frappe._dict()
	request.get_data()  # frappe.app.make_form_dict
	request.form
	return route.handle_request()


def _multipart(content):
	return b'--B\r\nContent-Disposition: form-data; name="file"; filename="a.bin"\r\n\r\n' + content + b"\r\n--B--\r\n"


def test_a_chunked_body_cut_at_the_cap_is_413_not_field_required():
	r = _chunked("/uploads/one", _multipart(b"0" * 5000), cap=1000)
	assert r.status_code == 413, r.get_data()
	assert _envelope(r)["error_code"] == "payload_too_large"


def test_a_chunked_body_under_the_cap_is_read():
	r = _chunked("/uploads/one", _multipart(b"0" * 100), cap=100_000)
	assert r.status_code == 200, r.get_data()
	assert _envelope(r)["size"] == 100


# --- a body that is not multipart, and an empty file input (study M1, M3) ---

_PART = b'--B\r\nContent-Disposition: form-data; name="file"; filename="a.bin"\r\n\r\nx\r\n--B--\r\n'


@pytest.mark.parametrize(
	("content_type", "body"),
	[
		("multipart/form-data", _PART),  # no boundary
		("multipart/form-data; boundary=C", _PART),  # wrong boundary
		("multipart/form-data; boundary=B", _PART[:-12]),  # truncated, no closing boundary
		("multipart/form-data; boundary=B", b"--B\r\nContent-Dispos"),  # cut in the part headers
		("multipart/form-data; boundary=B", b"hello world"),  # garbage
		("multipart/form-data; boundary=B", _PART.replace(b"a.bin", b"\xe9.bin")),  # Latin-1 header
	],
)
def test_malformed_multipart_is_400(content_type, body):
	r = call_route(app, "/uploads/one", "POST", body, headers={"Content-Type": content_type})
	assert r.status_code == 400, r.get_data()
	assert json.loads(r.get_data()) == {"detail": "Malformed multipart body"}


def test_an_empty_multipart_form_is_not_malformed():
	r = call_route(
		app, "/uploads/optional-only", "POST", b"--B--\r\n", headers={"Content-Type": "multipart/form-data; boundary=B"}
	)
	assert r.status_code == 200, r.get_data()


_EMPTY_INPUT = (
	b'--B\r\nContent-Disposition: form-data; name="file"; filename=""\r\n'
	b"Content-Type: application/octet-stream\r\n\r\n\r\n"
)


def test_an_empty_file_input_is_none_for_an_optional_file():
	body = _EMPTY_INPUT + b'--B\r\nContent-Disposition: form-data; name="note"\r\n\r\nn\r\n--B--\r\n'
	r = call_route(app, "/uploads/optional", "POST", body, headers={"Content-Type": "multipart/form-data; boundary=B"})
	assert r.status_code == 200, r.get_data()
	assert json.loads(r.get_data()) == {"note": "n", "file": None}
	assert _stored()[0].stream.closed  # skipped, still closed


def test_an_empty_file_input_is_missing_for_a_required_file():
	r = call_route(
		app,
		"/uploads/one",
		"POST",
		_EMPTY_INPUT + b"--B--\r\n",
		headers={"Content-Type": "multipart/form-data; boundary=B"},
	)
	assert r.status_code == 422
	assert json.loads(r.get_data())["detail"][0]["type"] == "missing"


def test_an_empty_file_with_a_name_is_still_a_file():
	r = call_route(app, "/uploads/one", "POST", {"file": _file(b"", "empty.csv")})
	assert r.status_code == 200, r.get_data()
	assert json.loads(r.get_data())["size"] == 0


@app.get("/uploads/download-passthrough")
def download_passthrough() -> WerkzeugResponse:
	from werkzeug.wsgi import wrap_file

	return WerkzeugResponse(wrap_file(frappe.request.environ, io.BytesIO(b"file")), direct_passthrough=True)


def test_a_passthrough_response_without_uploads_is_not_wrapped():
	"""So a server's wsgi.file_wrapper (sendfile) still sees its FileWrapper (review M4)."""
	from werkzeug.wsgi import FileWrapper

	r = call_route(app, "/uploads/download-passthrough")
	assert isinstance(r.response, FileWrapper)
