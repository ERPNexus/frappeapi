# tests/test_routing.py
"""Route registration."""

from typing import Annotated

import pytest
from fastapi import Depends

from frappeapi import FrappeAPI
from frappeapi.exceptions import FrappeAPIError

app = FrappeAPI(title="routing", fastapi_path_format=True)


def dep() -> str:
	return "x"


def test_depends_is_refused_at_registration():
	with pytest.raises(FrappeAPIError, match="Depends"):

		@app.get("/routing/depends")
		def with_depends(value: str = Depends(dep)) -> dict:
			return {"value": value}


def test_annotated_depends_is_refused_at_registration():
	with pytest.raises(FrappeAPIError, match="annotated_depends"):

		@app.get("/routing/annotated-depends")
		def annotated_depends(value: Annotated[str, Depends(dep)]) -> dict:
			return {"value": value}


def test_dotted_route_with_depends_is_refused_too():
	dotted = FrappeAPI(title="routing-dotted")
	with pytest.raises(FrappeAPIError, match="Depends"):

		@dotted.get("/routing/dotted-depends")
		def dotted_depends(value: str = Depends(dep)) -> dict:
			return {"value": value}


def test_fastapi_style_routes_are_not_whitelisted():
	"""Their module attribute stays the plain function; no unreachable wrapper is whitelisted (review M3)."""
	import frappe

	before = len(frappe.whitelisted), len(frappe.guest_methods)

	@app.get("/routing/plain")
	def plain() -> dict:
		return {}

	assert (len(frappe.whitelisted), len(frappe.guest_methods)) == before
