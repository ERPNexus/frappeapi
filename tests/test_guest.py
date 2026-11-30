# tests/test_guest.py
"""allow_guest is enforced (0.6.3): a Guest session gets 401 in the envelope on every route
without allow_guest=True, FastAPI-style and dotted alike, before the body is read."""

import io
import json

import frappe
import pytest
from conftest import call_route, release
from fastapi import File, UploadFile
from werkzeug.test import EnvironBuilder

from frappeapi import FrappeAPI

app = FrappeAPI(title="guest", fastapi_path_format=True)
CALLS = []


@app.post("/guest/private")
def private(file: UploadFile = File(...)) -> dict:
	CALLS.append("private")
	return {"user": frappe.session.user}


@app.get("/guest/private-get")
def private_get() -> dict:
	CALLS.append("private_get")
	return {"user": frappe.session.user}


@app.post("/guest/public", allow_guest=True)
def public(file: UploadFile = File(...)) -> dict:
	return {"user": frappe.session.user, "body": file.file.read().decode()}


class SpyStream(io.BytesIO):
	"""A request body that records any read."""

	touched = False

	def read(self, *args):
		SpyStream.touched = True
		return super().read(*args)

	def readinto(self, *args):
		SpyStream.touched = True
		return super().readinto(*args)

	def readline(self, *args):
		SpyStream.touched = True
		return super().readline(*args)


MULTIPART = b'--B\r\nContent-Disposition: form-data; name="file"; filename="a.csv"\r\n\r\nhello\r\n--B--\r\n'


def _spied_call(target_app, path, headers=None):
	route = next(r for r in target_app.router.routes if r.user_defined_fastapi_path_segment == path)
	SpyStream.touched = False
	frappe.local.request = EnvironBuilder(
		path="/api" + path,
		method="POST",
		input_stream=SpyStream(MULTIPART),
		content_length=len(MULTIPART),
		content_type="multipart/form-data; boundary=B",
		headers=headers,
	).get_request()
	frappe.local.request.path_params = {}
	frappe.local.form_dict = frappe._dict()
	return route.handle_request()


def _file():
	return (io.BytesIO(b"hello"), "a.csv", "text/csv")


def test_guest_is_refused_on_a_default_route_before_the_body_is_read(guest):
	CALLS.clear()
	r = _spied_call(app, "/guest/private")
	assert r.status_code == 401
	assert json.loads(r.get_data()) == {
		"success": False,
		"message": "Authentication required",
		"error_code": "unauthenticated",
		"data": None,
	}
	assert not SpyStream.touched  # the body was never read
	assert "form" not in frappe.local.request.__dict__
	assert "files" not in frappe.local.request.__dict__
	assert CALLS == []


def test_guest_is_refused_on_a_route_without_a_body(guest):
	CALLS.clear()
	r = call_route(app, "/guest/private-get")
	assert r.status_code == 401
	assert json.loads(r.get_data())["error_code"] == "unauthenticated"
	assert CALLS == []


def test_guest_is_allowed_on_an_allow_guest_route(guest):
	r = call_route(app, "/guest/public", "POST", {"file": _file()})
	assert r.status_code == 200, r.get_data()
	assert json.loads(r.get_data()) == {"user": "Guest", "body": "hello"}


def test_a_logged_in_user_is_unaffected():
	assert frappe.session.user == "Administrator"
	r = call_route(app, "/guest/private", "POST", {"file": _file()})
	assert r.status_code == 200, r.get_data()
	assert json.loads(r.get_data()) == {"user": "Administrator"}


def test_an_app_handler_for_api_errors_renders_the_401(guest):
	handled = FrappeAPI(title="guest-handled", fastapi_path_format=True)
	from frappeapi import errors

	handled.exception_handler(errors.ApiError)(lambda request, exc: errors.envelope("mine", str(exc), exc.status))

	@handled.get("/guest-handled/x")
	def x() -> dict:
		return {}

	r = call_route(handled, "/guest-handled/x")
	assert r.status_code == 401
	assert json.loads(r.get_data())["error_code"] == "mine"


# --- contract app: 426 first, then 401, both with the contract headers ---

contract_app = FrappeAPI(title="guest-contract", fastapi_path_format=True, contract_app="guest_app")


@contract_app.post("/guest-contract/v1/private")
def contract_private(file: UploadFile = File(...)) -> dict:
	return {}


@pytest.fixture
def contract_release(monkeypatch):
	release(
		monkeypatch,
		environment="test",
		clients={"client-app": {"current": "2.4.0", "minimum": "2.3.0"}},
		enforce_min_versions=True,
		legacy_codes=False,
	)


def _client(version):
	return {"X-Client-App": "client-app", "X-Client-Version": version, "X-Client-Contract": "2"}


def test_contract_guest_gets_401_with_the_contract_headers(contract_release, guest):
	r = _spied_call(contract_app, "/guest-contract/v1/private", headers=_client("2.4.0"))
	assert r.status_code == 401
	assert json.loads(r.get_data())["error_code"] == "unauthenticated"
	assert r.headers["X-Server-Contract"] == "2"
	assert r.headers["X-Request-ID"]
	assert not SpyStream.touched


def test_contract_outdated_guest_gets_426_before_401(contract_release, guest):
	r = _spied_call(contract_app, "/guest-contract/v1/private", headers=_client("2.0.0"))
	assert r.status_code == 426
	assert json.loads(r.get_data())["error_code"] == "upgrade_required"
	assert not SpyStream.touched


# --- dotted paths: the same 401, not Frappe's 403 ---

dotted = FrappeAPI(title="guest-dotted")


@dotted.post("/guest-dotted/private")
def dotted_private() -> dict:
	return {"user": frappe.session.user}


@dotted.post("/guest-dotted/public", allow_guest=True)
def dotted_public() -> dict:
	return {"user": frappe.session.user}


def _dotted(name):
	"""frappe.handler.execute_cmd's checks and call, without get_attr (tests/ is not an installed app)."""
	from frappe.handler import is_valid_http_method

	frappe.local.request = EnvironBuilder(path=f"/api/method/{__name__}.{name}", method="POST").get_request()
	frappe.local.form_dict = frappe._dict()
	method = globals()[name]
	frappe.is_whitelisted(method)
	is_valid_http_method(method)
	return frappe.call(method, **frappe.form_dict)


def test_dotted_guest_gets_the_401_envelope(guest):
	r = _dotted("dotted_private")
	assert r.status_code == 401
	assert json.loads(r.get_data())["error_code"] == "unauthenticated"


def test_dotted_allow_guest_route_serves_a_guest(guest):
	r = _dotted("dotted_public")
	assert r.status_code == 200, r.get_data()
	assert json.loads(r.get_data()) == {"user": "Guest"}


def test_dotted_logged_in_user_is_unaffected():
	r = _dotted("dotted_private")
	assert r.status_code == 200, r.get_data()
	assert json.loads(r.get_data()) == {"user": "Administrator"}
