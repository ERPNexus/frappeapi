# tests/test_responses.py
"""Response, JSONResponse and PlainTextResponse, and the status a route answers with."""

import inspect
import json
from http import HTTPStatus

import pytest
from conftest import call_route  # pytest puts tests/ on sys.path (no __init__.py)

import frappeapi
from frappeapi import FrappeAPI
from frappeapi.responses import JSONResponse, PlainTextResponse, Response

app = FrappeAPI(title="responses", fastapi_path_format=True)


@app.post("/responses/accepted", status_code=202)
def accepted() -> dict:
	return {"ok": True}


@app.delete("/responses/gone", status_code=204)
def gone() -> None:
	return None


@app.get("/responses/download")
def download() -> Response:
	return Response(
		content=b"a,b\n", media_type="text/csv", headers={"Content-Disposition": "attachment; filename=x.csv"}
	)


@app.get("/responses/text-body")
def text_body() -> Response:
	return Response(content="مدار", media_type="text/plain")


@app.get("/responses/raw-class", response_class=Response)
def raw_class() -> str:
	return "as is"


def test_route_status_code_is_used():
	r = call_route(app, "/responses/accepted", "POST")
	assert r.status_code == 202
	assert json.loads(r.get_data()) == {"ok": True}


def test_204_route_has_no_body():
	r = call_route(app, "/responses/gone", "DELETE")
	assert r.status_code == 204
	assert r.get_data() == b""


def test_response_takes_content_and_media_type():
	r = call_route(app, "/responses/download")
	assert r.status_code == 200
	assert r.get_data() == b"a,b\n"
	assert r.headers["Content-Type"] == "text/csv; charset=utf-8"
	assert "attachment" in r.headers["Content-Disposition"]


def test_response_str_body_is_utf8():
	r = call_route(app, "/responses/text-body")
	assert r.get_data() == "مدار".encode()
	assert r.headers["Content-Type"] == "text/plain; charset=utf-8"


def test_response_class_response():
	r = call_route(app, "/responses/raw-class")
	assert r.status_code == 200
	assert r.get_data() == b"as is"


def test_openapi_with_response_class_response():
	op = app.openapi()["paths"]["/api/responses/raw-class"]["get"]
	assert "content" not in op["responses"]["200"]  # no media_type, so no schema (as in FastAPI)


@pytest.mark.parametrize("content", [{"a": 1}, ["a"], 7, iter([b"a"])])
def test_response_refuses_content_that_is_not_bytes_or_str(content):
	with pytest.raises(TypeError, match="bytes or str"):
		Response(content=content)


def test_response_defaults():
	r = Response()
	assert r.get_data() == b""
	assert r.status_code == 200
	assert r.headers["Content-Type"] == "text/plain; charset=utf-8"
	assert Response.media_type is None


def test_response_classes_share_the_base():
	assert issubclass(JSONResponse, Response)
	assert issubclass(PlainTextResponse, Response)
	assert frappeapi.Response is Response


# --- JSONResponse and PlainTextResponse behave as in 0.6.0 ---


def test_signatures_unchanged():
	tail = "status_code: int | str | http.HTTPStatus | None = 200, headers: Optional[dict] = None"
	assert str(inspect.signature(JSONResponse.__init__)) == (
		f"(self, content: Any = None, {tail}, media_type: str = 'application/json', **kwargs)"
	)
	assert str(inspect.signature(PlainTextResponse.__init__)) == (
		f"(self, content: Any = None, {tail}, media_type: str = 'text/plain', **kwargs)"
	)


@pytest.mark.parametrize(
	("cls", "content", "body", "content_type"),
	[
		(JSONResponse, None, b"", "application/json"),
		(JSONResponse, {"a": 1}, b'{"a": 1}', "application/json"),
		(JSONResponse, "x", b'"x"', "application/json"),
		(JSONResponse, 7, b"7", "application/json"),
		(JSONResponse, ["é"], b'["\\u00e9"]', "application/json"),
		(PlainTextResponse, None, b"", "text/plain"),
		(PlainTextResponse, {"a": 1}, b"{'a': 1}", "text/plain"),
		(PlainTextResponse, "x", b"x", "text/plain"),
		(PlainTextResponse, 7, b"7", "text/plain"),
		(PlainTextResponse, ["é"], "['é']".encode(), "text/plain"),
	],
)
def test_json_and_text_bodies(cls, content, body, content_type):
	r = cls(content)
	assert r.get_data() == body
	assert r.headers["Content-Type"] == content_type
	assert r.status_code == 200


@pytest.mark.parametrize(
	("cls", "content_type"), [(JSONResponse, "application/json"), (PlainTextResponse, "text/plain; charset=utf-8")]
)
def test_media_type_none(cls, content_type):
	assert cls("x", media_type=None).headers["Content-Type"] == content_type


@pytest.mark.parametrize("cls", [JSONResponse, PlainTextResponse])
def test_status_headers_and_media_type(cls):
	r = cls("x", status_code=HTTPStatus.CREATED, headers={"X-A": "1"}, media_type="application/problem+json")
	assert r.status_code == 201
	assert r.headers["X-A"] == "1"
	assert r.headers["Content-Type"] == "application/problem+json"


def test_json_and_text_accessors():
	r = JSONResponse({"a": 1})
	assert r.json == {"a": 1}
	r.json = {"b": 2}
	assert r.get_data() == b'{"b": 2}'
	t = PlainTextResponse(5)
	assert t.text == "5"
	t.text = 6
	assert t.get_data() == b"6"


@app.post("/responses/json-body")
def json_body(body: dict) -> dict:
	return body


def test_a_body_parse_error_is_rendered_in_a_non_contract_app(monkeypatch):
	"""Body parsing runs inside the route's handled try: its 400 is a response, not an exception."""

	def unreadable(request):
		raise OSError("client went away")

	monkeypatch.setattr("frappeapi.routing._json_body", unreadable)
	r = call_route(app, "/responses/json-body", "POST", "{}", headers={"Content-Type": "application/json"})
	assert r.status_code == 400
	assert json.loads(r.get_data()) == {"detail": "There was an error parsing the body or handling files."}


def test_http_exception_carries_its_code():
	from frappeapi.exceptions import HTTPException

	exc = HTTPException(status_code=400, detail="bad")
	assert exc.code == 400
	assert exc.get_response().status_code == 400
