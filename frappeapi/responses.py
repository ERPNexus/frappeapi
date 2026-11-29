import json
from http import HTTPStatus
from typing import Any, Optional, Union

from fastapi.encoders import jsonable_encoder
from werkzeug.wrappers import Response as WerkzeugResponse


class Response(WerkzeugResponse):
	"""A body that goes out as it is, with FastAPI-style arguments:
	Response(content=xlsx_bytes, media_type="application/vnd...", headers={"Content-Disposition": ...}).

	content is bytes or str, as in Starlette; a text/* media_type gets "; charset=utf-8".
	For a streamed or file body, return a werkzeug Response.
	"""

	media_type: Optional[str] = None

	def __init__(
		self,
		content: Any = None,
		status_code: int | str | HTTPStatus | None = 200,
		headers: Optional[dict] = None,
		media_type: Optional[str] = None,
		**kwargs,
	):
		super().__init__(
			response=self.render(content),
			status=status_code,
			headers=headers,
			mimetype=self.media_type if media_type is None else media_type,
			**kwargs,
		)

	def render(self, content: Any) -> Union[str, bytes, bytearray, None]:
		if content is None or isinstance(content, (str, bytes, bytearray)):
			return content
		raise TypeError(f"Response content must be bytes or str, not {type(content).__name__}")


class JSONResponse(Response):
	"""
	A custom Werkzeug Response class for JSON content.
	"""

	media_type = "application/json"
	default_mimetype = "application/json"

	def __init__(
		self,
		content: Any = None,
		status_code: int | str | HTTPStatus | None = 200,
		headers: Optional[dict] = None,
		media_type: str = "application/json",
		**kwargs,
	):
		# The Content-Type is media_type exactly: no charset is added.
		super().__init__(content, status_code, headers, media_type, content_type=media_type, **kwargs)

	def render(self, content: Any) -> Optional[str]:
		return None if content is None else json.dumps(jsonable_encoder(content))

	@property
	def json(self) -> Any:
		"""Get the JSON-decoded data."""
		return json.loads(self.get_data(as_text=True))

	@json.setter
	def json(self, value: Any) -> None:
		"""Set new JSON data."""
		encoded_value = jsonable_encoder(value)
		self.set_data(json.dumps(encoded_value))


class PlainTextResponse(Response):
	"""
	A custom Werkzeug Response class for plain text content.
	"""

	media_type = "text/plain"
	default_mimetype = "text/plain"

	def __init__(
		self,
		content: Any = None,
		status_code: int | str | HTTPStatus | None = 200,
		headers: Optional[dict] = None,
		media_type: str = "text/plain",
		**kwargs,
	):
		# The Content-Type is media_type exactly: no charset is added.
		super().__init__(content, status_code, headers, media_type, content_type=media_type, **kwargs)

	def render(self, content: Any) -> Optional[str]:
		return content if content is None or isinstance(content, str) else str(content)

	@property
	def text(self) -> str:
		"""Get the text data."""
		return self.get_data(as_text=True)

	@text.setter
	def text(self, value: Any) -> None:
		"""Set new text data."""
		if not isinstance(value, str):
			value = str(value)
		self.set_data(value)
