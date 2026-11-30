import dataclasses
import inspect
import io
import json
from collections import defaultdict
from contextlib import ExitStack, suppress
from enum import Enum, IntEnum
from typing import Any, Callable, Dict, List, Optional, Pattern, Sequence, Set, Tuple, Type, Union, cast

from typing_extensions import Literal

parse_options_header: Optional[Callable[[str | bytes | None], tuple[bytes, dict[bytes, bytes]]]] = None
with suppress(ModuleNotFoundError):  # pragma: nocover
	from python_multipart.multipart import parse_options_header

try:
	import frappe  # type: ignore[import-not-found]
	from frappe import _, whitelist  # type: ignore[import-not-found]
except ImportError:
	from unittest.mock import MagicMock

	frappe = MagicMock()
	whitelist = MagicMock()

	def _(msg: str, *args, **kwargs) -> str:
		return msg


from fastapi import params
from fastapi._compat import (
	ModelField,
	Undefined,
	get_cached_model_fields,
	get_missing_field_error,
	is_bytes_or_nonable_bytes_annotation,
	is_bytes_sequence_annotation,
	lenient_issubclass,
	sequence_types,
	serialize_sequence_value,
	value_is_sequence,
)
from fastapi.datastructures import Default, DefaultPlaceholder, FormData, Headers, QueryParams, UploadFile
from fastapi.dependencies.models import Dependant
from fastapi.dependencies.utils import (
	SolvedDependency,
	_get_multidict_value,
	_should_embed_body_fields,
	_validate_value_with_model_field,
	get_body_field,
	get_dependant,
	get_flat_dependant,
	get_parameterless_sub_dependant,
	get_typed_return_annotation,
	request_params_to_args,
)
from fastapi.encoders import jsonable_encoder
from fastapi.openapi.utils import get_openapi
from fastapi.routing import APIRoute as FastAPIRoute, BaseRoute as FastAPIBaseRoute
from fastapi.types import IncEx
from fastapi.utils import generate_unique_id, get_value_or_default, is_body_allowed_for_status_code
from pydantic import BaseModel, PydanticSchemaGenerationError
from pydantic.fields import FieldInfo
from starlette.datastructures import UploadFile as StarletteUploadFile
from werkzeug.wrappers import (
	Request as WerkzeugRequest,
	Response as WerkzeugResponse,
)

from frappeapi.exception_handler import (
	http_exception_handler,
	request_validation_exception_handler,
	response_validation_exception_handler,
)
from frappeapi.exceptions import FrappeAPIError, HTTPException, RequestValidationError, ResponseValidationError
from frappeapi.responses import JSONResponse, PlainTextResponse
from frappeapi.utils import extract_endpoint_relative_path


def _prepare_response_content(
	res: Any,
	*,
	exclude_unset: bool,
	exclude_defaults: bool = False,
	exclude_none: bool = False,
) -> Any:
	if isinstance(res, BaseModel):
		return res.model_dump(
			mode="json",
			by_alias=True,
			exclude_unset=exclude_unset,
			exclude_defaults=exclude_defaults,
			exclude_none=exclude_none,
		)
	elif isinstance(res, list):
		return [
			_prepare_response_content(
				item,
				exclude_unset=exclude_unset,
				exclude_defaults=exclude_defaults,
				exclude_none=exclude_none,
			)
			for item in res
		]
	elif isinstance(res, dict):
		return {
			k: _prepare_response_content(
				v,
				exclude_unset=exclude_unset,
				exclude_defaults=exclude_defaults,
				exclude_none=exclude_none,
			)
			for k, v in res.items()
		}
	elif dataclasses.is_dataclass(res):
		return dataclasses.asdict(res)

	return res


def serialize_response(
	*,
	field: Optional[ModelField] = None,
	response_content: Any,
	include: Optional[IncEx] = None,
	exclude: Optional[IncEx] = None,
	by_alias: bool = True,
	exclude_unset: bool = False,
	exclude_defaults: bool = False,
	exclude_none: bool = False,
) -> Any:
	if field:
		errors = []
		if not hasattr(field, "serialize"):
			# pydantic v1
			response_content = _prepare_response_content(
				response_content,
				exclude_unset=exclude_unset,
				exclude_defaults=exclude_defaults,
				exclude_none=exclude_none,
			)

		value, errors_ = field.validate(response_content, {}, loc=("response",))

		if isinstance(errors_, list):
			errors.extend(errors_)
		elif errors_:
			errors.append(errors_)

		if errors:
			raise ResponseValidationError(errors=errors, body=response_content)

		if hasattr(field, "serialize"):
			return field.serialize(
				value,
				include=include,
				exclude=exclude,
				by_alias=by_alias,
				exclude_unset=exclude_unset,
				exclude_defaults=exclude_defaults,
				exclude_none=exclude_none,
			)

		return jsonable_encoder(
			value,
			include=include,
			exclude=exclude,
			by_alias=by_alias,
			exclude_unset=exclude_unset,
			exclude_defaults=exclude_defaults,
			exclude_none=exclude_none,
		)
	else:
		return jsonable_encoder(response_content)


def create_model_field(
	name: str,
	type_: Any,
	default: Optional[Any] = Undefined,
	field_info: Optional[FieldInfo] = None,
	alias: Optional[str] = None,
	mode: Literal["validation", "serialization"] = "validation",
) -> ModelField:
	field_info = field_info or FieldInfo(annotation=type_, default=default, alias=alias)
	kwargs = {"name": name, "field_info": field_info, "mode": mode}

	try:
		return ModelField(**kwargs)  # type: ignore[arg-type]
	except (RuntimeError, PydanticSchemaGenerationError):
		raise FrappeAPIError(
			"Invalid args for response field! Hint: "
			f"check that {type_} is a valid Pydantic field type. "
			"If you are using a return type annotation that is not a valid Pydantic "
			"field (e.g. Union[Response, dict, None]) you can disable generating the "
			"response model from the type annotation with the path operation decorator "
			"parameter response_model=None. Read more: "
			"https://fastapi.tiangolo.com/tutorial/response-model/"
		) from None


def _read_upload(upload: UploadFile) -> bytes:
	"""The whole upload, from its start (a hook may have read frappe.request.files first)."""
	with suppress(AttributeError, OSError):
		upload.file.seek(0)
	return upload.file.read()


def _extract_form_body(
	body_fields: List[ModelField],
	received_body: FormData,
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
	"""(values, errors). Each File field's own annotation decides whether its upload is read into
	bytes, whatever the field order. A text part inside a List[bytes] field is an error."""
	values: Dict[str, Any] = {}
	errors: List[Dict[str, Any]] = []

	for field in body_fields:
		value = _get_multidict_value(field, received_body)
		info = field.field_info

		if isinstance(info, params.File):
			if is_bytes_or_nonable_bytes_annotation(info.annotation) and isinstance(value, UploadFile):
				value = _read_upload(value)
			elif is_bytes_sequence_annotation(info.annotation) and value_is_sequence(value):
				assert isinstance(value, sequence_types)  # type: ignore[arg-type]
				results: List[bytes] = []
				for index, sub_value in enumerate(value):
					if isinstance(sub_value, UploadFile):
						results.append(_read_upload(sub_value))
					else:
						errors.append(
							{
								"type": "value_error",
								"loc": ("body", field.alias, index),
								"msg": "Expected a file, received a text field",
								"input": sub_value,
								"ctx": {"error": "not a file"},
							}
						)
				value = serialize_sequence_value(field=field, value=results)
		if value is not None:
			values[field.alias] = value

	for key, value in received_body.items():
		if key not in values:
			values[key] = value

	return values, errors


def request_body_to_args(
	body_fields: List[ModelField],
	received_body: Optional[Union[Dict[str, Any], FormData]],
	embed_body_fields: bool,
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
	values: Dict[str, Any] = {}
	errors: List[Dict[str, Any]] = []

	assert body_fields, "request_body_to_args() should be called with fields"

	single_not_embedded_field = len(body_fields) == 1 and not embed_body_fields
	first_field = body_fields[0]
	body_to_process = received_body
	fields_to_extract: List[ModelField] = body_fields
	if single_not_embedded_field and lenient_issubclass(first_field.field_info.annotation, BaseModel):
		fields_to_extract = get_cached_model_fields(first_field.field_info.annotation)
	extract_errors: List[Dict[str, Any]] = []
	if isinstance(received_body, FormData):
		body_to_process, extract_errors = _extract_form_body(fields_to_extract, received_body)
	if extract_errors:
		# Those fields are not validated again: one clean error each, not a second "bytes" one.
		errors.extend(extract_errors)
		if single_not_embedded_field:
			return {}, errors
	failed = {error["loc"][1] for error in extract_errors}
	if single_not_embedded_field:
		loc: Tuple[str, ...] = ("body",)
		v_, errors_ = _validate_value_with_model_field(field=first_field, value=body_to_process, values=values, loc=loc)
		return {first_field.name: v_}, errors_

	for field in body_fields:
		if field.alias in failed:
			continue
		loc = ("body", field.alias)
		value: Optional[Any] = None
		if body_to_process is not None:
			try:
				value = body_to_process.get(field.alias)
			# If the received body is a list, not a dict
			except AttributeError:
				errors.append(get_missing_field_error(loc))
				continue
		v_, errors_ = _validate_value_with_model_field(field=field, value=value, values=values, loc=loc)
		if errors_:
			errors.extend(errors_)
		else:
			values[field.name] = v_
	return values, errors


def parse_and_validate_request(
	*,
	request: WerkzeugRequest,
	dependant: Dependant,
	body: Optional[Union[Dict[str, Any], FormData]] = None,
	# TODO: Validate this type
	background_tasks: Optional[Any] = None,
	response: Optional[WerkzeugResponse] = None,
	dependency_overrides_provider: Optional[Any] = None,
	dependency_cache: Optional[Dict[Tuple[Callable[..., Any], Tuple[str]], Any]] = None,
	exit_stack: ExitStack,
	embed_body_fields: bool,
):
	values: Dict[str, Any] = {}
	errors: List[Any] = []
	if response is None:
		response = WerkzeugResponse()
		if "content-length" in response.headers:
			del response.headers["content-length"]

		response.status = 200

	# TODO: Request Query Params
	request_query_params = QueryParams(request.query_string)
	# TODO: Headers
	# Starlette Headers is an immutable, case-insensitive, and a multidict data structure
	# it allows the same header key to have a multiple values (i.e comma-separated)
	# But, Until now, Frappe or something in between
	# choose a single value (e.g., the last occurrence) to represent the header.
	headers_dict = defaultdict(list)
	for key, value in request.headers.items():
		headers_dict[key].append(value)

	combined_headers = {key: ", ".join(values) for key, values in headers_dict.items()}
	request_headers = Headers(combined_headers)

	# TODO: Cookies

	# TODO: Body
	if dependant.body_params:
		(
			body_values,
			body_errors,
		) = request_body_to_args(  # body_params checked above
			body_fields=dependant.body_params,
			received_body=body,
			embed_body_fields=embed_body_fields,
		)
		values.update(body_values)
		errors.extend(body_errors)

	# Simple fix: Get parameters from request.path_params if available, otherwise from form_dict
	_request_path_params_attr = getattr(request, "path_params", None)
	path_params: Dict[str, Any] = (
		cast(Dict[str, Any], _request_path_params_attr) if isinstance(_request_path_params_attr, dict) else {}
	)

	path_values, path_errors = request_params_to_args(dependant.path_params, path_params)

	# Handle query parameters normally
	query_values, query_errors = request_params_to_args(dependant.query_params, request_query_params)
	header_values, header_errors = request_params_to_args(dependant.header_params, request_headers)

	values.update(path_values)
	values.update(query_values)
	values.update(header_values)
	errors += path_errors + query_errors + header_errors

	# TODO: response is expected to be a Starlette Response, but it is WerkzeugResponse
	return SolvedDependency(values=values, errors=errors, background_tasks=None, response=response, dependency_cache={})


def set_request_language() -> None:
	"""Set frappe.local.lang from Accept-Language, for logged-in requests too.

	Frappe reads the header only for Guest requests; a session uses User/System language.
	The first acceptable language (highest q, q > 0, not '*') that is enabled on the site
	wins, exactly or by its parent ('ar-EG' -> 'ar'). An explicit `_lang` form param
	(Frappe's own override) still wins; no header or no match leaves Frappe's choice.
	Never raises: any failure (e.g. a DB error on a cold language cache) leaves Frappe's choice."""
	try:
		from frappe.translate import get_all_languages, get_parent_language

		request = getattr(frappe.local, "request", None)
		if request is None or frappe.form_dict.get("_lang"):
			return
		accepted = [tag for tag, q in request.accept_languages if q > 0 and tag != "*"]
		if not accepted:
			return
		enabled = {code.lower(): code for code in get_all_languages() or []}
		for tag in accepted:
			lang = enabled.get(tag.lower()) or enabled.get((get_parent_language(tag) or "").lower())
			if lang:
				frappe.local.lang = lang
				return
	except Exception:
		with suppress(Exception):
			frappe.logger("frappeapi").warning("Accept-Language ignored", exc_info=True)


def _form_data(request: WerkzeugRequest, uploads: ExitStack) -> FormData:
	"""The request's form fields and files as FormData. `uploads` closes every file."""
	if parse_options_header is None:
		raise RuntimeError("The `python-multipart` library must be installed to use form parsing.")
	request.get_data()  # cached, so werkzeug parses the form from it (Frappe's make_form_dict did this already)
	items: List[Tuple[str, Union[str, StarletteUploadFile]]] = list(request.form.items(multi=True))
	if not items and not request.files:
		_refuse_malformed_multipart(request)
	for name, storage in request.files.items(multi=True):
		# The stream itself, not storage.close: a returned Response detaches it from the storage.
		uploads.callback(storage.stream.close)  # registered first, so nothing below can leave it open
		size = _stream_size(storage.stream)
		if not storage.filename and not size:
			continue  # a browser's empty file input (filename="", no content): no file was chosen
		upload = UploadFile(
			file=storage.stream,
			size=size,
			filename=storage.filename,
			# The part's own headers, as Starlette's parser keeps them: werkzeug decoded them as UTF-8,
			# so encode them back (latin-1 would refuse a non-Latin filename).
			headers=Headers(raw=[(k.lower().encode(), v.encode()) for k, v in storage.headers.items()]),
		)
		items.append((name, upload))
	return FormData(items)


def _refuse_malformed_multipart(request: WerkzeugRequest) -> None:
	"""werkzeug parses forms silently: a multipart body it cannot read (no or wrong boundary, cut
	short, garbage, a non-UTF-8 part header) looks like an empty form, and every field would be
	'Field required'. Re-parse an empty-looking one strictly; a parse error is a 400."""
	if request.mimetype != "multipart/form-data":
		return
	data = request.get_data()
	if not data:
		return
	from werkzeug.formparser import FormDataParser

	try:
		FormDataParser(silent=False).parse(io.BytesIO(data), request.mimetype, len(data), request.mimetype_params)
	except ValueError as e:  # UnicodeDecodeError included
		raise HTTPException(status_code=400, detail=_("Malformed multipart body")) from e


def _describe_uploads(value: Any) -> Any:
	"""value with every upload replaced by {filename, content_type, size}: a validation error must
	not dump an UploadFile's internals, nor make jsonable_encoder iterate (read) the file."""
	if isinstance(value, StarletteUploadFile):
		return {"filename": value.filename, "content_type": value.content_type, "size": value.size}
	if isinstance(value, FormData):
		return FormData([(k, _describe_uploads(v)) for k, v in value.multi_items()])
	if isinstance(value, dict):
		return {k: _describe_uploads(v) for k, v in value.items()}
	if isinstance(value, (list, tuple)):
		return type(value)(_describe_uploads(v) for v in value)
	return value


_MISSING = object()


class _UserState:
	"""Everything frappe.set_user() changes, captured before an authenticate hook runs and put
	back exactly afterwards: the session's user, sid and data (the same object Frappe's
	session_obj.update() persists) and frappe.local's per-user caches."""

	_LOCALS = (
		"cache",
		"form_dict",
		"jenv_restricted",
		"jenv_unrestricted",
		"role_permissions",
		"new_doc_templates",
		"user_perms",
	)
	_SESSION = ("user", "sid", "data")

	def __init__(self) -> None:
		self.session = getattr(frappe.local, "session", None)
		self.session_items = (
			{k: self.session.get(k, _MISSING) for k in self._SESSION} if self.session is not None else {}
		)
		self.locals = {k: getattr(frappe.local, k, _MISSING) for k in self._LOCALS}
		self.form_dict = self.locals["form_dict"] if self.locals["form_dict"] is not _MISSING else frappe._dict()

	def restore(self) -> None:
		if self.session is not None:
			frappe.local.session = self.session
			for key, value in self.session_items.items():
				if value is _MISSING:
					self.session.pop(key, None)
				else:
					self.session[key] = value
		for key, value in self.locals.items():
			if value is _MISSING:
				with suppress(AttributeError):
					delattr(frappe.local, key)
			else:
				setattr(frappe.local, key, value)


def _session_user() -> Optional[str]:
	return getattr(getattr(frappe.local, "session", None), "user", None)


def _hand_over_uploads(request: WerkzeugRequest, body: Any, response: WerkzeugResponse, uploads: ExitStack) -> None:
	"""A returned Response may still read an upload (a streamed body): the files close with the
	response, after it was sent. werkzeug's Request.application (Frappe's WSGI wrapper) closes every
	request.files entry as soon as the app returns, before the server iterates the body, so the
	route's streams are detached from their FileStorage first: werkzeug then closes a stand-in."""
	from werkzeug.wsgi import ClosingIterator

	stack = uploads.pop_all()
	if not isinstance(body, FormData) or not request.files:
		stack.close()  # nothing was uploaded (or only empty inputs): leave the response untouched
		return
	handed = {id(v.file) for _k, v in body.multi_items() if isinstance(v, StarletteUploadFile)}
	for _name, storage in request.files.items(multi=True):
		if id(storage.stream) in handed:
			storage.stream = io.BytesIO()
	response.call_on_close(stack.close)
	if response.direct_passthrough:
		# Only when there are uploads: wrapping hides a FileWrapper from wsgi.file_wrapper (sendfile).
		# werkzeug hands a passthrough body to the server as it is and never calls response.close().
		response.response = ClosingIterator(response.response, stack.close)


def _stream_size(stream) -> Optional[int]:
	try:
		position = stream.tell()
		stream.seek(0, io.SEEK_END)
		size = stream.tell()
		stream.seek(position)
	except (AttributeError, OSError):  # not seekable
		return None
	return size


def _json_body(request: WerkzeugRequest) -> Tuple[Optional[Dict[str, Any]], Any]:
	"""(the body if it is a JSON object, else None; the body to report in a RequestValidationError)."""
	body_bytes = request.get_data()
	if not body_bytes:
		return None, body_bytes
	try:
		parsed: Optional[Dict[str, Any]] = None
		content_type_value = request.headers.get("content-type", "")
		if not content_type_value:
			_json_val = request.get_json(silent=True)
			if isinstance(_json_val, dict):
				parsed = cast(Dict[str, Any], _json_val)
		else:
			import email.message

			message = email.message.Message()
			message["content-type"] = content_type_value
			if message.get_content_maintype() == "application":
				subtype = message.get_content_subtype()
				if subtype == "json" or subtype.endswith("+json"):
					_json_val = request.get_json(silent=True)
					if isinstance(_json_val, dict):
						parsed = cast(Dict[str, Any], _json_val)
	except json.JSONDecodeError as e:
		try:
			body_for_error: Any = body_bytes.decode()
		except UnicodeDecodeError:
			body_for_error = body_bytes
		raise RequestValidationError(
			[
				{
					"type": "json_invalid",
					"loc": ("body", e.pos),
					"msg": "JSON decode error",
					"input": {},
					"ctx": {"error": e.msg},
				}
			],
			body=body_for_error,
		) from e
	return parsed, body_bytes if parsed is None else parsed


class APIRoute(FastAPIRoute):
	contract_app: Optional[str] = None
	authenticate: Optional[Callable[[WerkzeugRequest], None]] = None

	def __init__(
		self,
		endpoint: Callable,
		*,
		response_model: Any = Default(None),
		status_code: Optional[int] = None,
		tags: Optional[List[Union[str, Enum]]] = None,
		dependencies: Optional[Sequence[params.Depends]] = None,
		summary: Optional[str] = None,
		description: Optional[str] = None,
		response_description: str = "Successful Response",
		responses: Optional[Dict[Union[int, str], Dict[str, Any]]] = None,
		deprecated: bool = False,
		name: Optional[str] = None,
		methods: Optional[Union[Set[str], List[str]]] = None,
		operation_id: Optional[str] = None,
		response_model_include: Optional[IncEx] = None,
		response_model_exclude: Optional[IncEx] = None,
		response_model_by_alias: bool = True,
		response_model_exclude_unset: bool = False,
		response_model_exclude_defaults: bool = False,
		response_model_exclude_none: bool = False,
		include_in_schema: bool = True,
		response_class: Union[Type[WerkzeugResponse], DefaultPlaceholder] = Default(JSONResponse),
		dependency_overrides_provider: Optional[Any] = None,
		callbacks: Optional[List[FastAPIBaseRoute]] = None,
		openapi_extra: Optional[Dict[str, Any]] = None,
		generate_unique_id_function: Union[Callable[["APIRoute"], str], DefaultPlaceholder] = Default(
			generate_unique_id
		),
		# Frappe parameters
		exception_handlers: Dict[Type[Exception], Callable[[WerkzeugRequest, Exception], WerkzeugResponse]]
		| None = None,
		# Instance mode: True for FastAPI-style path matching, False for dotted path matching.
		fastapi_path_format_flag: bool = False,
		# The FastAPI-style path template provided by the user, e.g., "/items/{item_id}"
		user_defined_fastapi_path_segment: Optional[str] = None,
		# False: a Guest session gets 401 before frappeapi parses or validates the body.
		allow_guest: bool = False,
		# Bytes; a larger request body gets 413 before frappeapi parses it. None: Frappe's cap only.
		max_upload_size: Optional[int] = None,
	):
		self.endpoint = endpoint
		self.allow_guest = allow_guest
		self.max_upload_size = max_upload_size
		self.fastapi_path_format_flag = fastapi_path_format_flag
		self.user_defined_fastapi_path_segment = user_defined_fastapi_path_segment

		self.prefix = "/api/method"  # For dotted paths
		self.dotted_path = (
			self.prefix + "/" + extract_endpoint_relative_path(self.endpoint) + "." + self.endpoint.__name__
		)

		self.path_for_starlette_matching: Optional[str] = None
		self.full_fastapi_path_for_openapi: Optional[str] = None

		if self.user_defined_fastapi_path_segment:
			self.full_fastapi_path_for_openapi = "/api" + self.user_defined_fastapi_path_segment

		# Determine the primary path for OpenAPI, Dependant, and self.path_format
		if self.fastapi_path_format_flag and self.user_defined_fastapi_path_segment:
			# FastAPI mode is active for this app, and this route has a FastAPI path defined.
			self.path = self.full_fastapi_path_for_openapi
			self.path_for_starlette_matching = (
				self.user_defined_fastapi_path_segment
			)  # Relative path for Starlette matching
		else:
			# Dotted path mode is active for this app, or this route doesn't have a FastAPI path segment defined.
			self.path = self.dotted_path
			# No Starlette matching will be attempted for this route based on a FastAPI path segment.

		if isinstance(response_model, DefaultPlaceholder):
			return_annotation = get_typed_return_annotation(self.endpoint)
			response_model = None if lenient_issubclass(return_annotation, WerkzeugResponse) else return_annotation

		self.response_model = response_model
		self.summary = summary
		self.response_description = response_description
		self.deprecated = deprecated
		self.operation_id = operation_id
		self.response_model_include = response_model_include
		self.response_model_exclude = response_model_exclude
		self.response_model_by_alias = response_model_by_alias
		self.response_model_exclude_unset = response_model_exclude_unset
		self.response_model_exclude_defaults = response_model_exclude_defaults
		self.response_model_exclude_none = response_model_exclude_none
		self.include_in_schema = include_in_schema
		self.response_class = response_class
		self.dependency_overrides_provider = dependency_overrides_provider
		self.callbacks = callbacks
		self.openapi_extra = openapi_extra
		self.generate_unique_id_function = generate_unique_id_function
		self.tags = tags or []
		self.responses = responses or {}
		self.name: Optional[str] = name or getattr(self.endpoint, "__name__", None)  # type: ignore
		self.path_regex: Optional[Pattern[str]] = None  # type: ignore
		self.path_format: str = self.path  # Critical for OpenAPI generation
		self.param_convertors: Dict[str, Any] = {}

		if methods is None:
			methods = ["GET"]
		self.methods: Set[str] = {method.upper() for method in methods}
		if isinstance(generate_unique_id_function, DefaultPlaceholder):
			current_generate_unique_id = generate_unique_id_function.value
		else:
			current_generate_unique_id = generate_unique_id_function
		self.unique_id = self.operation_id or current_generate_unique_id(self)

		# normalize enums e.g. http.HTTPStatus
		if isinstance(status_code, IntEnum):
			status_code = int(status_code)

		self.status_code = status_code
		self.path_format = self.path  # Critical for OpenAPI generation and Dependant path param extraction fields

		if self.response_model:
			assert is_body_allowed_for_status_code(
				status_code
			), f"Status code {status_code} must not have a response body"

			response_name = "Response_" + self.unique_id

			self.response_field = create_model_field(
				name=response_name,
				type_=self.response_model,
				mode="serialization",
			)
			self.secure_cloned_response_field = self.response_field
		else:
			self.response_field = None  # type: ignore
			self.secure_cloned_response_field = None

		self.dependencies = list(dependencies or [])
		self.description = description or inspect.cleandoc(self.endpoint.__doc__ or "")
		# if a "form feed" character (page break) is found in the description text,
		# truncate description text to the content preceding the first "form feed"
		self.description = self.description.split("\f")[0].strip()

		response_fields = {}
		for additional_status_code, response in self.responses.items():
			assert isinstance(response, dict), "An additional response must be a dict"
			model = response.get("model")
			if model:
				assert is_body_allowed_for_status_code(
					additional_status_code
				), f"Status code {additional_status_code} must not have a response body"
				response_name = f"Response_{additional_status_code}_{self.unique_id}"
				response_field = create_model_field(name=response_name, type_=model, mode="serialization")
				response_fields[additional_status_code] = response_field

		if response_fields:
			self.response_fields: Dict[Union[int, str], ModelField] = response_fields
		else:
			self.response_fields = {}
		assert callable(endpoint), "endpoint must be a callable"

		self.dependant = get_dependant(
			path=self.path_format,  # Use the path_format that corresponds to the active routing mode
			call=self.endpoint,
		)
		for depends in self.dependencies[::-1]:
			self.dependant.dependencies.insert(
				0,
				get_parameterless_sub_dependant(depends=depends, path=self.path_format),
			)
		if self.dependant.dependencies:
			# Never solved: the endpoint would get the Depends object itself, and an auth or file
			# check placed in a dependency would silently not run.
			raise FrappeAPIError(
				f"{self.name}: Depends() is not supported by frappeapi yet; "
				"call the dependency inside the endpoint instead."
			)

		self._flat_dependant = get_flat_dependant(self.dependant)
		self._embed_body_fields = _should_embed_body_fields(self._flat_dependant.body_params)
		self.body_field = get_body_field(
			flat_dependant=self._flat_dependant,
			name=self.unique_id,
			embed_body_fields=self._embed_body_fields,
		)

		self.exception_handlers = {} if exception_handlers is None else exception_handlers

	def handle_request(self, *args, **kwargs) -> WerkzeugResponse:
		# First, so _() in the route, in contract.run (426) and in every error handler uses it.
		set_request_language()
		if not self.contract_app:
			response = self._handle_request()
		else:
			from frappeapi import contract

			response = contract.run(self.contract_app, self._handle_request, self.exception_handlers)
		# The body depends on Accept-Language: caches must not serve one user's language to another.
		# HeaderSet.add appends to an existing Vary (case-insensitive, no duplicates).
		if isinstance(response, WerkzeugResponse):
			response.vary.add("Accept-Language")
		return response

	def _handle_request(self) -> WerkzeugResponse:
		self._warn_dotted_path_template()
		request = frappe.request
		saved = _UserState() if self.authenticate else None
		try:
			with ExitStack() as uploads:  # closes the uploaded files, unless a returned Response took them
				response = self._call_endpoint(request, uploads, saved)
		finally:
			# A user the app's authenticate hook set lasts for this route only. The session is put
			# back exactly (user, sid, data and the per-user caches): frappe.set_user(before) would
			# leave sid=user and empty data, which Session.update() then writes over the real
			# cookie session's cache entry, and it skips the session's expiry refresh.
			if saved is not None:
				saved.restore()
		if response is None:
			import traceback

			traceback.print_stack()
			traceback.print_exception(FrappeAPIError("No response object was returned."))
			return PlainTextResponse(content=_("Internal server error"), status_code=500)
		return response

	def _warn_dotted_path_template(self) -> None:
		"""A dotted path call cannot fill the path parameters of a FastAPI-style path template."""
		if (
			not self.fastapi_path_format_flag
			and self.user_defined_fastapi_path_segment
			and "{" in self.user_defined_fastapi_path_segment
			and "}" in self.user_defined_fastapi_path_segment
		):
			import warnings

			warnings.warn(
				f"Dotted path API 'self.dotted_path' called. "
				f"It was defined with FastAPI-style path template ('{self.user_defined_fastapi_path_segment}') "
				f"while 'fastapi_path_format' is False for the app. Path parameters from this template "
				f"are not available for dotted path calls. "
				f"Support for path parameters in dotted paths is planned.",
				UserWarning,
				stacklevel=4,  # the caller of handle_request
			)

	def _refuse_guest(self) -> None:
		"""allow_guest=False: a Guest gets 401 before frappeapi parses or validates the body (Frappe's
		make_form_dict has already buffered and parsed it; only the proxy and max_file_size stop that). Runs inside
		contract.run, so an outdated client gets its 426 first, and the 401 carries the contract
		headers. No session at all counts as Guest."""
		if self.allow_guest:
			return
		user = _session_user()
		if not user or user == "Guest":
			from frappeapi.errors import Unauthenticated

			raise Unauthenticated(_("Authentication required"))

	def _refuse_too_large(self, request: WerkzeugRequest) -> None:
		"""413 for a body over the route's max_upload_size, and for a chunked body werkzeug cut at
		Frappe's max_content_length (it truncates silently; the form would then look empty)."""
		if not self.body_field and self.max_upload_size is None:
			return
		size, cap = request.content_length, request.max_content_length
		if size is None:  # no Content-Length (Transfer-Encoding: chunked): Frappe already read it
			size = len(request.get_data())
			if cap is not None and size >= cap:
				size = cap + 1  # werkzeug stopped reading at the cap; a body of exactly the cap looks the same
		over_cap = cap is not None and size > cap
		if over_cap or (self.max_upload_size is not None and size > self.max_upload_size):
			from frappeapi.errors import PayloadTooLarge

			raise PayloadTooLarge(_("The request is too large"))

	def _parse_body(self, request: WerkzeugRequest, uploads: ExitStack) -> Tuple[Any, Any]:
		"""(body to validate, body to report in a RequestValidationError). Raises HTTPException(400)
		for a body that cannot be read."""
		if not self.body_field:
			return None, None
		try:
			if isinstance(self.body_field.field_info, params.Form):
				form = _form_data(request, uploads)
				return form, form
			return _json_body(request)
		except (HTTPException, RequestValidationError):
			raise
		except Exception as e:
			raise HTTPException(
				status_code=400, detail=_("There was an error parsing the body or handling files.")
			) from e

	def _call_endpoint(
		self, request: WerkzeugRequest, uploads: ExitStack, saved: Optional["_UserState"] = None
	) -> Optional[WerkzeugResponse]:
		"""Parse, validate, call and serialize; every error, body parsing included, is rendered here."""
		with ExitStack() as exit_stack_validation:
			try:
				if self.authenticate:
					self.authenticate(request)  # before the Guest check, and before frappeapi parses the body
					if saved is not None:
						frappe.local.form_dict = saved.form_dict  # frappe.set_user() empties it: request data
				self._refuse_guest()
				self._refuse_too_large(request)
				body, body_for_error = self._parse_body(request, uploads)
				solved_result = parse_and_validate_request(
					request=request,
					dependant=self.dependant,
					body=body,
					exit_stack=exit_stack_validation,
					embed_body_fields=self._embed_body_fields,
				)
				if solved_result.errors:
					raise RequestValidationError(
						[_describe_uploads(error) for error in solved_result.errors],
						body=_describe_uploads(body_for_error),
					)
				raw_response = self.endpoint(**solved_result.values)
				if isinstance(raw_response, WerkzeugResponse):
					_hand_over_uploads(request, body, raw_response, uploads)
					return raw_response
				return self._serialize(raw_response, solved_result.response)
			except Exception as exc:
				return self._error_response(request, exc)

	def _serialize(self, raw_response: Any, sub_response: WerkzeugResponse) -> WerkzeugResponse:
		content = serialize_response(
			field=self.secure_cloned_response_field,
			response_content=raw_response,
			include=self.response_model_include,
			exclude=self.response_model_exclude,
			by_alias=self.response_model_by_alias,
			exclude_unset=self.response_model_exclude_unset,
			exclude_defaults=self.response_model_exclude_defaults,
			exclude_none=self.response_model_exclude_none,
		)

		if isinstance(self.response_class, DefaultPlaceholder):
			actual_response_class = self.response_class.value
		else:
			actual_response_class = self.response_class

		# Nothing sets a status on sub_response (dependencies are not solved), so the route's own counts.
		response = actual_response_class(content, status_code=self.status_code or 200)
		if not is_body_allowed_for_status_code(response.status_code):
			response.data = b""

		for key, value in sub_response.headers.items():
			if key not in response.headers:
				response.headers.add(key, value)
		return response

	def _error_response(self, request: WerkzeugRequest, exc: Exception) -> Optional[WerkzeugResponse]:
		"""The app's handler for exc, else the default one; anything unhandled is a 500."""
		for cls, default in (
			(RequestValidationError, request_validation_exception_handler),
			(ResponseValidationError, response_validation_exception_handler),
			(HTTPException, http_exception_handler),
		):
			if isinstance(exc, cls):
				return (self.exception_handlers.get(cls) or default)(request, exc)
		from frappeapi.errors import ApiError, handle as handle_api_error

		handler = self.exception_handlers.get(type(exc))
		# MRO fallback: ApiError subclasses everywhere; any exception in a contract app
		# (e.g. a frappe.ValidationError subclass first imported mid-request).
		# Opt-out apps keep the exact-type lookup, so their responses are unchanged.
		if not handler and (isinstance(exc, ApiError) or self.contract_app):
			handlers = self.exception_handlers
			handler = next((handlers[c] for c in type(exc).__mro__ if handlers.get(c)), None)
		if not handler and isinstance(exc, ApiError):
			handler = handle_api_error  # a route built without FrappeAPI (no default ApiError handler)
		if handler:
			return handler(request, exc)
		# Unhandled: a 500.
		return JSONResponse(content={"detail": repr(exc)}, status_code=500)

	def __repr__(self) -> str:
		class_name = self.__class__.__name__
		methods = sorted(self.methods or [])
		path, name = self.path, self.name
		return f"{class_name}(path={path!r}, name={name!r}, methods={methods!r})"


class APIRouter:
	def __init__(
		self,
		*,
		title: str,
		version: str,
		openapi_version: str = "3.1.0",
		summary: Optional[str] = None,
		description: Optional[str] = None,
		separate_input_output_schemas: bool = True,
		openapi_tags: Optional[List[Dict[str, Any]]] = None,
		terms_of_service: Optional[str] = None,
		contact: Optional[Dict[str, Union[str, Any]]] = None,
		license_info: Optional[Dict[str, Union[str, Any]]] = None,
		webhooks: Optional[List[Any]] = None,
		servers: Optional[List[Dict[str, Union[str, Any]]]] = None,
		default_response_class: Type[WerkzeugResponse] = Default(WerkzeugResponse),
		exception_handlers: Dict[Type[Exception], Callable[[WerkzeugRequest, Exception], WerkzeugResponse]]
		| None = None,
		fastapi_path_format: bool = False,
	):
		self.default_response_class = default_response_class
		self.routes: List[APIRoute] = []
		self.exception_handlers = exception_handlers
		self.contract_app: Optional[str] = None
		self.authenticate: Optional[Callable[[WerkzeugRequest], None]] = None
		self.title = title
		self.version = version
		self.openapi_version = openapi_version
		self.summary = summary
		self.description = description
		self.separate_input_output_schemas = separate_input_output_schemas
		self.openapi_tags = openapi_tags
		self.terms_of_service = terms_of_service
		self.contact = contact
		self.license_info = license_info
		self.webhooks = webhooks
		self.servers = servers
		self.openapi_schema: Optional[Dict[str, Any]] = None
		self.fastapi_path_format = fastapi_path_format

	def openapi(self) -> Dict[str, Any]:
		if self.openapi_schema is None:
			# Pre-process the routes to ensure all paths are valid
			for route in self.routes:
				if route.path is None:
					# Fallback to dotted path if path is None (should never happen with our fixes)
					route.path = route.dotted_path

				# For FastAPI-style paths, make sure they're properly set if fastapi_path_format is enabled
				if hasattr(route, "fastapi_path") and route.fastapi_path and self.fastapi_path_format:
					route.path = route.rest_path

				# Always make sure path_format matches the path
				route.path_format = route.path

			self.openapi_schema = get_openapi(
				title=self.title,
				version=self.version,
				openapi_version=self.openapi_version,
				summary=self.summary,
				description=self.description,
				routes=self.routes,
				webhooks=self.webhooks,
				tags=self.openapi_tags,
				servers=self.servers,
				terms_of_service=self.terms_of_service,
				contact=self.contact,
				license_info=self.license_info,
				separate_input_output_schemas=self.separate_input_output_schemas,
			)

		return self.openapi_schema

	def api_route(
		self,
		path: str,
		*,
		response_model: Any = Default(None),
		status_code: Optional[int] = None,
		description: Optional[str] = None,
		tags: Optional[List[Union[str, Enum]]] = None,
		summary: Optional[str] = None,
		include_in_schema: bool = True,
		methods: Optional[List[str]] = None,
		response_class: Type[WerkzeugResponse] | DefaultPlaceholder = Default(JSONResponse),
		# Frappe parameters
		allow_guest: bool = False,
		xss_safe: bool = False,
		# Refuse a request body larger than this many bytes (413) before frappeapi parses it.
		max_upload_size: Optional[int] = None,
	):
		def decorator(func: Callable):
			# Register the route

			current_response_class = get_value_or_default(response_class, self.default_response_class)
			route = APIRoute(
				func,
				exception_handlers=self.exception_handlers,
				methods=methods,
				response_model=response_model,
				status_code=status_code,
				description=description,
				tags=tags,
				summary=summary,
				include_in_schema=include_in_schema,
				response_class=current_response_class,
				fastapi_path_format_flag=self.fastapi_path_format,
				user_defined_fastapi_path_segment=path,
				allow_guest=allow_guest,
				max_upload_size=max_upload_size,
			)
			route.contract_app = self.contract_app
			route.authenticate = self.authenticate
			self.routes.append(route)

			def wrapper(*args, **kwargs):
				return route.handle_request(*args, **kwargs)

			if self.fastapi_path_format:
				# The patched frappe.api.handle calls the route; the module keeps the plain function,
				# so whitelisting this wrapper would only add an unreachable guest method.
				return wrapper
			# Dotted path: whitelisted for Guests too, the route itself refuses a Guest (401 in the
			# envelope, like a FastAPI-style route), instead of Frappe's 403 page before frappeapi runs.
			return whitelist(methods=methods, allow_guest=True, xss_safe=xss_safe)(wrapper)

		return decorator

	def get(
		self,
		path: str,
		*,
		response_model: Any = Default(None),
		status_code: Optional[int] = None,
		description: Optional[str] = None,
		tags: Optional[List[Union[str, Enum]]] = None,
		summary: Optional[str] = None,
		include_in_schema: bool = True,
		response_class: Type[WerkzeugResponse] = Default(JSONResponse),
		# Frappe parameters
		allow_guest: bool = False,
		xss_safe: bool = False,
		# Refuse a request body larger than this many bytes (413) before frappeapi parses it.
		max_upload_size: Optional[int] = None,
	):
		return self.api_route(
			path=path,
			methods=["GET"],
			response_model=response_model,
			status_code=status_code,
			description=description,
			tags=tags,
			summary=summary,
			include_in_schema=include_in_schema,
			response_class=response_class,
			allow_guest=allow_guest,
			xss_safe=xss_safe,
			max_upload_size=max_upload_size,
		)

	def post(
		self,
		path: str,
		*,
		response_model: Any = Default(None),
		status_code: Optional[int] = None,
		description: Optional[str] = None,
		tags: Optional[List[Union[str, Enum]]] = None,
		summary: Optional[str] = None,
		include_in_schema: bool = True,
		response_class: Union[Type[WerkzeugResponse], DefaultPlaceholder] = Default(JSONResponse),
		# Frappe parameters
		allow_guest: bool = False,
		xss_safe: bool = False,
		# Refuse a request body larger than this many bytes (413) before frappeapi parses it.
		max_upload_size: Optional[int] = None,
	):
		return self.api_route(
			path=path,
			methods=["POST"],
			response_model=response_model,
			status_code=status_code,
			description=description,
			tags=tags,
			summary=summary,
			include_in_schema=include_in_schema,
			response_class=response_class,
			allow_guest=allow_guest,
			xss_safe=xss_safe,
			max_upload_size=max_upload_size,
		)

	def put(
		self,
		path: str,
		*,
		response_model: Any = Default(None),
		status_code: Optional[int] = None,
		description: Optional[str] = None,
		tags: Optional[List[Union[str, Enum]]] = None,
		summary: Optional[str] = None,
		include_in_schema: bool = True,
		response_class: Union[Type[WerkzeugResponse], DefaultPlaceholder] = Default(JSONResponse),
		# Frappe parameters
		allow_guest: bool = False,
		xss_safe: bool = False,
		# Refuse a request body larger than this many bytes (413) before frappeapi parses it.
		max_upload_size: Optional[int] = None,
	):
		return self.api_route(
			path=path,
			methods=["PUT"],
			response_model=response_model,
			status_code=status_code,
			description=description,
			tags=tags,
			summary=summary,
			include_in_schema=include_in_schema,
			response_class=response_class,
			allow_guest=allow_guest,
			xss_safe=xss_safe,
			max_upload_size=max_upload_size,
		)

	def delete(
		self,
		path: str,
		*,
		response_model: Any = Default(None),
		status_code: Optional[int] = None,
		description: Optional[str] = None,
		tags: Optional[List[Union[str, Enum]]] = None,
		summary: Optional[str] = None,
		include_in_schema: bool = True,
		response_class: Union[Type[WerkzeugResponse], DefaultPlaceholder] = Default(JSONResponse),
		# Frappe parameters
		allow_guest: bool = False,
		xss_safe: bool = False,
		# Refuse a request body larger than this many bytes (413) before frappeapi parses it.
		max_upload_size: Optional[int] = None,
	):
		return self.api_route(
			path=path,
			methods=["DELETE"],
			response_model=response_model,
			status_code=status_code,
			description=description,
			tags=tags,
			summary=summary,
			include_in_schema=include_in_schema,
			response_class=response_class,
			allow_guest=allow_guest,
			xss_safe=xss_safe,
			max_upload_size=max_upload_size,
		)

	def patch(
		self,
		path: str,
		*,
		response_model: Any = Default(None),
		status_code: Optional[int] = None,
		description: Optional[str] = None,
		tags: Optional[List[Union[str, Enum]]] = None,
		summary: Optional[str] = None,
		include_in_schema: bool = True,
		response_class: Union[Type[WerkzeugResponse], DefaultPlaceholder] = Default(JSONResponse),
		# Frappe parameters
		allow_guest: bool = False,
		xss_safe: bool = False,
		# Refuse a request body larger than this many bytes (413) before frappeapi parses it.
		max_upload_size: Optional[int] = None,
	):
		return self.api_route(
			path=path,
			methods=["PATCH"],
			response_model=response_model,
			status_code=status_code,
			description=description,
			tags=tags,
			summary=summary,
			include_in_schema=include_in_schema,
			response_class=response_class,
			allow_guest=allow_guest,
			xss_safe=xss_safe,
			max_upload_size=max_upload_size,
		)

	def options(
		self,
		path: str,
		*,
		response_model: Any = Default(None),
		status_code: Optional[int] = None,
		description: Optional[str] = None,
		tags: Optional[List[Union[str, Enum]]] = None,
		summary: Optional[str] = None,
		include_in_schema: bool = True,
		response_class: Union[Type[WerkzeugResponse], DefaultPlaceholder] = Default(JSONResponse),
		# Frappe parameters
		allow_guest: bool = False,
		xss_safe: bool = False,
		# Refuse a request body larger than this many bytes (413) before frappeapi parses it.
		max_upload_size: Optional[int] = None,
	):
		return self.api_route(
			path=path,
			methods=["OPTIONS"],
			response_model=response_model,
			status_code=status_code,
			description=description,
			tags=tags,
			summary=summary,
			include_in_schema=include_in_schema,
			response_class=response_class,
			allow_guest=allow_guest,
			xss_safe=xss_safe,
			max_upload_size=max_upload_size,
		)

	def head(
		self,
		path: str,
		*,
		response_model: Any = Default(None),
		status_code: Optional[int] = None,
		description: Optional[str] = None,
		tags: Optional[List[Union[str, Enum]]] = None,
		summary: Optional[str] = None,
		include_in_schema: bool = True,
		response_class: Union[Type[WerkzeugResponse], DefaultPlaceholder] = Default(JSONResponse),
		# Frappe parameters
		allow_guest: bool = False,
		xss_safe: bool = False,
		# Refuse a request body larger than this many bytes (413) before frappeapi parses it.
		max_upload_size: Optional[int] = None,
	):
		return self.api_route(
			path=path,
			methods=["HEAD"],
			response_model=response_model,
			status_code=status_code,
			description=description,
			tags=tags,
			summary=summary,
			include_in_schema=include_in_schema,
			response_class=response_class,
			allow_guest=allow_guest,
			xss_safe=xss_safe,
			max_upload_size=max_upload_size,
		)
