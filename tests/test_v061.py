# tests/test_v061.py
"""v0.6.1: an uploaded file is still open inside the route, a route's status_code is used, and Response
takes FastAPI-style content / media_type (a file download)."""

import io
import json

import frappe
from fastapi import File, UploadFile
from werkzeug.test import EnvironBuilder

from frappeapi import FrappeAPI
from frappeapi.responses import Response

app = FrappeAPI(title="v061", fastapi_path_format=True)


@app.post("/v061/upload")
def upload(file: UploadFile = File(...)) -> dict:
	return {"name": file.filename, "type": file.content_type, "body": file.file.read().decode()}


@app.post("/v061/raw")
def raw(file: bytes = File(...)) -> dict:
	return {"size": len(file)}


@app.post("/v061/accepted", status_code=202)
def accepted() -> dict:
	return {"ok": True}


@app.get("/v061/download")
def download() -> Response:
	return Response(
		content=b"a,b\n", media_type="text/csv", headers={"Content-Disposition": "attachment; filename=x.csv"}
	)


def _raw(path, method="GET", data=None):
	route = next(r for r in app.router.routes if r.user_defined_fastapi_path_segment == path)
	frappe.local.request = EnvironBuilder(path="/api" + path, method=method, data=data).get_request()
	frappe.local.request.path_params = {}
	frappe.local.form_dict = frappe._dict()
	return route.handle_request()


def test_small_upload_is_open_in_the_route():
	r = _raw("/v061/upload", "POST", {"file": (io.BytesIO(b"hello"), "a.csv", "text/csv")})
	assert r.status_code == 200, r.get_data()
	assert json.loads(r.get_data()) == {"name": "a.csv", "type": "text/csv", "body": "hello"}


def test_large_upload_is_open_in_the_route():
	big = b"x" * (2 * 1024 * 1024)
	r = _raw("/v061/upload", "POST", {"file": (io.BytesIO(big), "big.bin", "application/octet-stream")})
	assert r.status_code == 200, r.get_data()
	assert len(json.loads(r.get_data())["body"]) == len(big)


def test_bytes_upload_still_reads():
	r = _raw("/v061/raw", "POST", {"file": (io.BytesIO(b"12345"), "a.bin")})
	assert json.loads(r.get_data()) == {"size": 5}


def test_route_status_code_is_used():
	r = _raw("/v061/accepted", "POST")
	assert r.status_code == 202 and json.loads(r.get_data()) == {"ok": True}


def test_response_takes_content_and_media_type():
	r = _raw("/v061/download")
	assert r.status_code == 200 and r.get_data() == b"a,b\n"
	assert r.mimetype == "text/csv" and "attachment" in r.headers["Content-Disposition"]
