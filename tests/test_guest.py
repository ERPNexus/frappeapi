# tests/test_guest.py
"""allow_guest is enforced (0.6.3): a Guest session gets 401 in the envelope on every route
without allow_guest=True, FastAPI-style and dotted alike, before frappeapi parses the body.
Frappe's make_form_dict has buffered the body before frappeapi runs; these tests build a request
frappeapi sees first, so they prove frappeapi's own order only."""

import io
import json

import frappe
import pytest
from conftest import call_route, release
from fastapi import File, UploadFile
from werkzeug.test import EnvironBuilder

from frappeapi import FrappeAPI, errors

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


def test_guest_is_refused_on_a_default_route_before_frappeapi_parses_the_body(guest):
	CALLS.clear()
	r = _spied_call(app, "/guest/private")
	assert r.status_code == 401
	assert json.loads(r.get_data()) == {
		"success": False,
		"message": "Authentication required",
		"error_code": "unauthenticated",
		"data": None,
	}
	assert not SpyStream.touched  # frappeapi never read the body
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


# --- an app's own authenticate hook (0.6.3) ---

TOKENS = {"good-token": "Administrator"}
SEEN_USERS = []


def _authenticate(request):
	"""As an app would: authenticate only when its credential is present, else return."""
	token = request.headers.get("X-App-Token")
	if not token:
		return
	user = TOKENS.get(token)
	if not user:
		raise frappe.AuthenticationError("Bad token")
	frappe.set_user(user)


hooked = FrappeAPI(title="guest-hooked", fastapi_path_format=True, authenticate=_authenticate)
hooked.exception_handler(frappe.AuthenticationError)(
	lambda request, exc: errors.envelope("invalid_token", str(exc), 401)
)


@hooked.post("/guest-hooked/private")
def hooked_private(file: UploadFile = File(...)) -> dict:
	SEEN_USERS.append(frappe.session.user)
	return {"user": frappe.session.user}


@hooked.get("/guest-hooked/public", allow_guest=True)
def hooked_public() -> dict:
	return {"user": frappe.session.user}


def test_hook_that_sets_the_user_lets_a_default_route_through(guest):
	r = call_route(hooked, "/guest-hooked/private", "POST", {"file": _file()}, headers={"X-App-Token": "good-token"})
	assert r.status_code == 200, r.get_data()
	assert json.loads(r.get_data()) == {"user": "Administrator"}


def test_hook_without_credentials_gives_401(guest):
	r = _spied_call(hooked, "/guest-hooked/private")
	assert r.status_code == 401
	assert json.loads(r.get_data())["error_code"] == "unauthenticated"
	assert not SpyStream.touched


def test_hook_with_a_bad_credential_gives_the_hooks_own_error(guest):
	r = _spied_call(hooked, "/guest-hooked/private", headers={"X-App-Token": "forged"})
	assert r.status_code == 401
	assert json.loads(r.get_data()) == {
		"success": False,
		"message": "Bad token",
		"error_code": "invalid_token",
		"data": None,
	}
	assert not SpyStream.touched  # the hook ran before frappeapi read the body


def test_hook_runs_before_frappeapi_parses_the_body(guest):
	order = []

	def spy_hook(request):
		order.append(("hook", SpyStream.touched))
		frappe.set_user("Administrator")

	spied = FrappeAPI(title="guest-hook-order", fastapi_path_format=True, authenticate=spy_hook)

	@spied.post("/guest-hook-order/x")
	def x(file: UploadFile = File(...)) -> dict:
		return {}

	r = _spied_call(spied, "/guest-hook-order/x")
	assert r.status_code == 200, r.get_data()
	assert order == [("hook", False)]
	assert SpyStream.touched  # read afterwards, by the route


@pytest.mark.parametrize(("headers", "user"), [({}, "Guest"), ({"X-App-Token": "good-token"}, "Administrator")])
def test_allow_guest_route_works_with_and_without_credentials(guest, headers, user):
	r = call_route(hooked, "/guest-hooked/public", headers=headers)
	assert r.status_code == 200, r.get_data()
	assert json.loads(r.get_data()) == {"user": user}


def test_a_hooked_user_does_not_leak_into_the_next_request(guest):
	SEEN_USERS.clear()
	r = call_route(hooked, "/guest-hooked/private", "POST", {"file": _file()}, headers={"X-App-Token": "good-token"})
	assert r.status_code == 200
	assert frappe.session.user == "Guest"  # restored when the route returned
	r = call_route(hooked, "/guest-hooked/private", "POST", {"file": _file()})
	assert r.status_code == 401
	assert SEEN_USERS == ["Administrator"]
	assert frappe.session.user == "Guest"


# --- the restore puts back the whole session, not set_user(before) (review I1, M2) ---


def mandoob_like(request):
	"""Like Mandoob's resolve_bearer: reset to Guest first, then the token's user."""
	frappe.set_user("Guest")
	token = request.headers.get("X-App-Token")
	if token == "raise":
		frappe.set_user("Administrator")
		raise errors.Unauthenticated("hook raised after set_user")
	if token == "good-token":
		frappe.set_user("Administrator")


resetting = FrappeAPI(title="guest-resetting", fastapi_path_format=True, authenticate=mandoob_like)


@resetting.get("/guest-resetting/whoami", allow_guest=True)
def resetting_whoami() -> dict:
	return {"user": frappe.session.user, "form_dict": dict(frappe.form_dict)}


@resetting.get("/guest-resetting/boom")
def resetting_boom() -> dict:
	raise RuntimeError("boom")


@pytest.fixture
def cookie_session():
	"""A real frappe.sessions.Session for Administrator, as a cookie request has one."""
	from frappe.sessions import Session

	frappe.local.request = EnvironBuilder(path="/").get_request()
	frappe.local.request_ip = "127.0.0.1"
	frappe.local.form_dict = frappe._dict()
	obj = Session(user="Administrator", resume=False, full_name="Administrator", user_type="System User")
	frappe.local.session_obj = obj
	try:
		yield obj
	finally:
		frappe.cache.hdel("session", obj.sid)
		frappe.set_user("Administrator")


def _state():
	s = frappe.local.session
	return s, s.user, s.sid, s.data, dict(s.data)


@pytest.mark.parametrize("token", [None, "good-token", "raise"])
def test_the_hook_restores_a_cookie_session_exactly(cookie_session, token):
	session, user, sid, data, data_copy = _state()
	assert user == "Administrator"
	assert sid == cookie_session.sid
	assert data_copy
	headers = {"X-App-Token": token} if token else {}
	call_route(resetting, "/guest-resetting/whoami", headers=headers)
	assert frappe.local.session is session
	assert (frappe.session.user, frappe.session.sid) == ("Administrator", cookie_session.sid)
	assert frappe.session.data is data
	assert dict(frappe.session.data) == data_copy
	assert cookie_session.data is frappe.local.session  # Session.update() writes this object


def test_a_route_error_after_the_hook_restores_the_session(cookie_session):
	session, _user, sid, data, _copy = _state()
	r = call_route(resetting, "/guest-resetting/boom", headers={"X-App-Token": "good-token"})
	assert r.status_code == 500
	assert frappe.local.session is session
	assert frappe.session.sid == sid
	assert frappe.session.data is data


def test_a_hook_error_after_set_user_is_rendered_and_restored(guest):
	r = call_route(resetting, "/guest-resetting/whoami", headers={"X-App-Token": "raise"})
	assert r.status_code == 401
	assert json.loads(r.get_data())["message"] == "hook raised after set_user"
	assert frappe.session.user == "Guest"


def test_the_hook_keeps_form_dict_for_the_route(guest):
	frappe.local.form_dict = frappe._dict(x="1")
	route = next(r for r in resetting.router.routes if r.user_defined_fastapi_path_segment == "/guest-resetting/whoami")
	frappe.local.request = EnvironBuilder(path="/api/guest-resetting/whoami", query_string="x=1").get_request()
	frappe.local.request.path_params = {}
	r = route.handle_request()
	assert json.loads(r.get_data()) == {"user": "Guest", "form_dict": {"x": "1"}}


def test_no_session_user_before_the_hook_is_restored_too():
	saved = frappe.local.session.user
	frappe.local.session.user = None
	try:
		call_route(hooked, "/guest-hooked/public", headers={"X-App-Token": "good-token"})
		assert frappe.local.session.user is None
	finally:
		frappe.set_user(saved)
