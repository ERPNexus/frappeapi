# FrappeAPI

Better APIs for Frappe.

FrappeAPI brings FastAPI-style routing and validation to the Frappe Framework. Define endpoints with type hints, get automatic validation and documentation.

## Contract and identity helpers (0.5.0)

Seven opt-in modules. Nothing changes for an app that does not use them.

| Module | Purpose |
|--------|---------|
| `frappeapi.errors` | Core-only error registry (`errors.json`) and `ApiError` types. An app calls `errors.register(app, codes, legacy_codes)` at import to add its own codes and the old spellings its legacy clients expect. |
| `frappeapi.contract` | Client contract and request IDs. Enabled per app with `FrappeAPI(contract_app="myapp")`; apps without it are untouched. Release and client policy come from `frappe.conf.frappeapi_release`; with no config every client is unidentified and gets legacy codes. |
| `frappeapi.idempotency` | `body_hash` and `replay` for `client_operation_id` retries. |
| `frappeapi.state` | Redis connection and key helper shared by the modules below. |
| `frappeapi.identity` | Mobile normalization, unique-mobile checks, and a Redis mobile lock for find-or-create user. |
| `frappeapi.otp` | SMS one-time codes in Redis (hashed, attempt-limited). |
| `frappeapi.ratelimit` | Fixed-window rate limit buckets per identifier and per IP. |

Redis state uses `frappe.conf.frappeapi_redis`, else `redis_queue`; never `redis_cache`, which evicts keys. Any Redis failure (or no Redis configured) fails closed by raising `errors.ServiceUnavailable`.

Every `FrappeAPI` app, with or without `contract_app`, renders an `errors.ApiError` (and any subclass, including your own `class TenantSuspended(errors.ApiError): code, status = "tenant_suspended", 403`) as the `{success, message, error_code, data}` envelope with its status: 503 `service_unavailable`, 429 `rate_limited`, 409 `idempotency_conflict`, 426 `upgrade_required`. Only contract apps also get the contract headers and legacy-code rewrite, and (0.5.2) resolve every exception handler by the exception's MRO, so one `frappe.ValidationError` handler covers subclasses imported later; opt-out apps keep the exact-type lookup. A plain `@frappe.whitelist` endpoint gets the status (via `http_status_code`) but Frappe's own error body.

Mobile numbers: `identity.normalize_mobile(value, default_country_code=None)` turns national forms (`010…`, `05…`) into `+CC…` using, in order: the `default_country_code` argument (e.g. the Company's country), `frappe.conf.frappeapi_default_country_code`, then the dial code of System Settings > Country (from Frappe's `country_info.json`). With none of them, only international forms (`+CC…` or `00CC…`) are accepted.

## Response language

Every `FrappeAPI` route, logged-in or Guest, sets `frappe.local.lang` from the request's `Accept-Language` header before the route runs. Frappe itself reads the header only for Guest requests.

- The first tag in q-value order that is enabled on the site wins; `q=0` and `*` are skipped.
- A tag can match exactly or through its parent language, so `ar-EG` gives `ar`.
- That language applies to everything the route does in that request, not only the response: `_()` in route code, `ApiError` messages, the contract's 426, and any translated text the route saves or sends (titles, comments, notifications, `msgprint`, after-request hooks).
- For Guests the header beats Frappe's `preferred_language` cookie on these routes.
- A `_lang` request parameter blocks the header, even one Frappe rejects as unknown; then the user gets their User or System language.
- With no header, no enabled match, or any error while matching, the language stays as Frappe chose it: User language, then System Settings.
- Browsers send this header automatically, so a desk user calling a FrappeAPI route gets the browser's language rather than their User language.
- Every FrappeAPI response carries `Vary: Accept-Language`, appended to any `Vary` already set, so shared caches keep the languages apart.

## Changes in 0.6.3

- **BREAKING: `allow_guest` is enforced.** A Guest session now gets `401 {"success": false, "error_code": "unauthenticated", ...}` on every route without `allow_guest=True`, FastAPI-style and dotted alike. Until 0.6.2 a FastAPI-style route never checked the flag (Guests reached every route), and a dotted route answered Frappe's 403 page. The default stays `allow_guest=False`: mark every route a Guest must reach (login, OTP, sign-up, password reset, public data, webhooks, health checks) with `allow_guest=True`. An app that authenticates inside the route itself (its own token header, a webhook signature) leaves `frappe.session.user` as Guest when frappeapi checks, so its routes need `allow_guest=True` too, and their own check stays in the route. The check runs before frappeapi parses or validates the body (Frappe itself has already buffered and parsed it: see "Guest access"); in a contract app it runs after the 426 for an outdated client, and the 401 carries the contract headers. It is an `errors.Unauthenticated`, so the app's `ApiError` handler renders it. Dotted routes are now whitelisted for Guests (they appear in `frappe.guest_methods`) and refuse them themselves.
- New `FrappeAPI(..., authenticate=hook)`: an app that authenticates with its own credentials (a token header) passes a hook that runs on every route of the app, after the contract's 426 and before the Guest check and before frappeapi parses the body. It sets the caller with `frappe.set_user()`; frappeapi puts the session back exactly as it was (user, sid, session data, per-user caches) when the route returns. See "Guest access".
- A route that returns a werkzeug `Response` streaming an upload works in production. werkzeug's `Request.application` (Frappe's WSGI wrapper) closes `request.files` before the body is sent, which broke it with "I/O operation on closed file"; the route's streams are now detached from `request.files` and close with the response, `direct_passthrough` included.
- `bytes` and `List[bytes]` File params work whatever the field order (they needed to be the first body field). A text part inside a `List[bytes]` field is a 422 instead of a 500. A `bytes` param is read from the start of the upload.
- A validation error never contains an `UploadFile`: a file input is `{"filename", "content_type", "size"}` in `errors()` and in the error's `body`, and the file is not read to build the error.
- `Depends()` (as a default or in `Annotated`) raises `FrappeAPIError` when the route is registered. It was accepted and never solved: the endpoint got the `Depends` object itself.
- New per-route `max_upload_size` (bytes, the whole request body): a larger body gets `413 {"error_code": "payload_too_large"}` before frappeapi parses it (Frappe has already read it, up to `max_file_size`). See "Upload size" below for the outer limits.
- A chunked request (no `Content-Length`) that reaches Frappe's size cap is 413; werkzeug cut it silently and it answered 422 "Field required".
- A multipart body that cannot be parsed (no or wrong boundary, cut short, garbage, a non-UTF-8 part header) is `400 {"detail": "Malformed multipart body"}` instead of 422 "Field required".
- A browser's empty file input (`filename=""`, no content) is no file: `Optional[UploadFile] = File(None)` is `None` and `File(...)` is missing. A named 0-byte file is still a file.
- Body parsing errors are rendered by the route (they escaped a non-contract app as an exception), and `HTTPException` sets werkzeug's `code` to its `status_code`.

## Changes in 0.6.2

- `responses.Response` is the base of `JSONResponse` and `PlainTextResponse`, has `media_type = None` (so `response_class=Response` works with `openapi()`), and is exported as `frappeapi.Response`. Its `content` is bytes or str, as in Starlette; anything else raises `TypeError` (a dict used to become its keys). For a streamed or file body, return a werkzeug `Response`.
- `Response(response=..., status=...)` (werkzeug's arguments) now raises `TypeError`: in 0.6.0 `frappeapi.responses.Response` was werkzeug's own class. Use `content=` and `status_code=`, or import werkzeug's `Response`.
- Repeated form fields are all kept: `tags: List[str] = Form()` with `tags=a&tags=b` gives `["a", "b"]` (it gave `["a"]`). A single-value field sent twice gets the last value, as in FastAPI (it got the first).
- An `UploadFile` has its `size`, the part's own headers (not only `Content-Type`), and `content_type` `None` when the part sends none (it was `""`).
- When a route returns a `Response`, its uploads close when that response is closed, so its body can stream an upload. Otherwise they close when the route returns, errors included.
- A serialized response's status is the route's `status_code`, else 200; a returned `Response` keeps its own.

## Changes in 0.6.1

- Every uploaded file reaches the route as an open `UploadFile`, whatever its size; `bytes = File()` still gets the content. Files close after the route returns. (0.6.0 read files up to 1 MB into memory and closed the larger ones before the route ran.)
- A route's `status_code` (for example `202`) is used for its response.
- `responses.Response(content=..., media_type=..., headers=...)` sends a body as it is, such as a file download.

## Changes in 0.6.0

- User-visible messages in frappeapi are wrapped in `_()` and translatable.
- `internal_error` (500) is a core error code; apps can no longer register it as their own code or legacy spelling.
- Importing frappeapi with no site bound (e.g. `bench generate-pot-file`) no longer crashes; the patch install is skipped.
- The test suite requires `FRAPPEAPI_TEST_SITE`; there is no default site.
- `Accept-Language` sets the request language on every FrappeAPI route, logged-in requests included (see Response language).
- Every FrappeAPI response carries `Vary: Accept-Language`.
- `identity.check_password` refuses an empty user or password and checks that the authenticated user is the one asked for.

## Documentation

[Documentation](https://0xsirsaif.github.io/frappeapi/)

## Installation

```bash
pip install frappeapi
```

## Quick Start

```python
from frappeapi import FrappeAPI

app = FrappeAPI()

@app.get()
def hello(name: str = "World"):
    return {"message": f"Hello, {name}!"}
```

## Examples

### Path Parameters

Enable FastAPI-style paths for cleaner URLs:

```python
from frappeapi import FrappeAPI

app = FrappeAPI(fastapi_path_format=True)

@app.get("/items/{item_id}")
def get_item(item_id: str):
    return {"id": item_id}

# GET /api/items/abc123
# Response: {"id": "abc123"}
```

Multiple path parameters:

```python
@app.get("/users/{user_id}/orders/{order_id}")
def get_user_order(user_id: str, order_id: int):
    return {"user_id": user_id, "order_id": order_id}

# GET /api/users/john/orders/42
# Response: {"user_id": "john", "order_id": 42}
```

Combine path and query parameters:

```python
@app.get("/products/{category}")
def list_products(
    category: str,           # Path parameter
    sort_by: str = "name",   # Query parameter
    limit: int = 10          # Query parameter
):
    return {"category": category, "sort_by": sort_by, "limit": limit}

# GET /api/products/electronics?sort_by=price&limit=20
```

### Query Parameters

Automatic type parsing:

```python
@app.get()
def get_product_details(
    product_id: int,
    unit_price: float,
    in_stock: bool
):
    return {
        "product_id": product_id,  # "123" -> 123
        "unit_price": unit_price,  # "9.99" -> 9.99
        "in_stock": in_stock       # "true" -> True
    }
```

Optional parameters with defaults:

```python
@app.get()
def list_products(
    category: str = "all",
    page: int = 1,
    search: str | None = None
):
    return {"category": category, "page": page, "search": search}
```

Enum parameters:

```python
from enum import Enum

class OrderStatus(str, Enum):
    pending = "pending"
    processing = "processing"
    completed = "completed"

@app.get()
def list_orders(status: OrderStatus = OrderStatus.pending):
    return {"status": status}
```

List parameters:

```python
from frappeapi import Query

@app.get()
def search_products(
    tags: List[str] = Query(default=[]),
    categories: List[int] = Query(default=[])
):
    return {"tags": tags, "categories": categories}

# GET ?tags=electronics&tags=sale&categories=1&categories=2
# Response: {"tags": ["electronics", "sale"], "categories": [1, 2]}
```

Aliased parameters:

```python
from typing import Annotated
from frappeapi import Query

@app.get()
def search_items(
    search_text: Annotated[str, Query(alias="q")] = "",
    page_number: Annotated[int, Query(alias="p")] = 1
):
    return {"search": search_text, "page": page_number}

# GET ?q=laptop&p=2
```

Query parameter models:

```python
from pydantic import BaseModel, Field

class ProductFilter(BaseModel):
    search: str | None = None
    category: str = "all"
    min_price: float = Field(0, ge=0)
    in_stock: bool = True

@app.get()
def filter_products(filters: Annotated[ProductFilter, Query()]):
    return filters
```

### Request Body

Single model:

```python
from pydantic import BaseModel, Field

class Item(BaseModel):
    name: str = Field(..., min_length=1, max_length=50)
    description: str | None = None
    price: float = Field(..., gt=0)

@app.post()
def create_item(item: Item):
    return item
```

Multiple body parameters:

```python
class User(BaseModel):
    username: str
    email: str

class Item(BaseModel):
    name: str
    price: float

@app.post()
def create_user_item(user: User, item: Item):
    return {"user": user, "item": item}

# Request body:
# {
#     "user": {"username": "john", "email": "john@example.com"},
#     "item": {"name": "Laptop", "price": 999.99}
# }
```

Nested models:

```python
from pydantic import HttpUrl

class Image(BaseModel):
    url: HttpUrl
    name: str

class Product(BaseModel):
    name: str
    price: float
    images: List[Image]

@app.post()
def create_product(product: Product):
    return product
```

### Form Data

```python
from typing import Annotated
from frappeapi import Form

@app.post()
def create_user_profile(
    username: Annotated[str, Form()],
    email: Annotated[str, Form()],
    bio: Annotated[str | None, Form()] = None
):
    return {"username": username, "email": email, "bio": bio}
```

### File Uploads

Every uploaded file reaches the route open, whatever its size. Take it as `bytes` for the content, or as `UploadFile` for the file and its metadata:

```python
from typing import Annotated, List
from frappeapi import File, Form, UploadFile

@app.post()
def upload_document(
    file: Annotated[bytes, File()],
    description: Annotated[str | None, Form()] = None
):
    return {"file_size": len(file), "description": description}

@app.post()
def upload_sheet(file: UploadFile, attachments: Annotated[List[UploadFile], File()] = []):
    return {
        "filename": file.filename,
        "content_type": file.content_type,  # None when the part sends none
        "size": file.size,
        "first_line": file.file.readline().decode(),
        "attachments": [a.filename for a in attachments],
    }
```

`Optional[UploadFile] = File(None)` is `None` when the file is not sent, or sent empty from a browser's file input. Files close when the route returns, or, when the route returns a werkzeug `Response` (for example `Response(wrap_file(frappe.request.environ, file.file), direct_passthrough=True)` to stream an upload back), when that response has been sent.

- Read the file through `file.file` (`.read()`, `.readline()`): `await file.read()` is not available in a sync route.
- The filename is the client's, unchanged (`../x`, backslashes, NUL included). Use `werkzeug.utils.secure_filename` before it touches a path.
- `bytes = File()` also accepts a plain text field as the content, as in FastAPI; a `List[bytes]` field refuses one.
- A form field named `cmd` makes Frappe dispatch the request to `frappe.handler` instead of the route; `_lang` and `csrf_token` are Frappe's too.

#### Upload size

There are three limits, from the outside in:

1. The proxy: nginx `client_max_body_size` (per `location` if one route needs more or less). It is the only one that refuses a body before the server buffers it.
2. Frappe: the site's `max_file_size` (else 25 MB) is `request.max_content_length`. Frappe reads, parses and spools the whole body before frappeapi runs, for Guests too; over the cap it answers werkzeug's HTML 413.
3. The route: `max_upload_size` (bytes, the whole request body, multipart framing included) answers `413 {"error_code": "payload_too_large"}` in the envelope, before the form is validated or a `bytes` param is read:

```python
@app.post("/items/import", max_upload_size=2 * 1024 * 1024)
def import_items(file: UploadFile = File(...)) -> dict:
    ...
```

`max_upload_size` cannot be larger than Frappe's cap, and it does not stop Frappe's own read: set the proxy limit for a real guard.

### Guest access

Every route refuses a Guest with `401 {"error_code": "unauthenticated"}` unless it is declared with `allow_guest=True`:

```python
@app.post("/myapp/v1/auth/login", allow_guest=True)
def login(body: LoginIn) -> LoginOut:
    ...
```

The route sees `frappe.session.user` as Frappe set it (session cookie, `Authorization: token`, OAuth).

**What the 401 does not stop.** The Guest check runs before frappeapi parses or validates the body and before any upload is read into a `bytes` param. It does not stop the server from receiving the body: Frappe's `make_form_dict` has already read the whole request into memory and parsed the form (spooling files to disk) before frappeapi runs, for Guests too. Only two limits stop a Guest's large upload: the proxy (nginx `client_max_body_size`, for example a small one on the `location` of the Guest routes) and the site's `max_file_size` (Frappe answers its own HTML 413 above it). See "Upload size".

#### The authenticate hook

An app with its own credentials (for example a token in a custom header) passes an `authenticate` hook instead of marking every route `allow_guest=True`. frappeapi calls it as `authenticate(request)` with the werkzeug request, so a function that takes no argument must be wrapped. It must:

- authenticate only when its own credential is present, and otherwise return without touching the session, so `allow_guest=True` routes work and a user already signed in by a cookie or `Authorization` header stays signed in;
- set the caller with `frappe.set_user()`;
- refuse a bad credential by raising an `errors.ApiError` (for example `errors.Unauthenticated`), or an exception the app has a handler for. Anything else is a 500.

```python
from frappeapi import FrappeAPI, errors

def authenticate(request) -> None:
    token = request.headers.get("X-MyApp-Token")
    if not token:
        return  # no credential: leave the session as Frappe set it (Guest or a cookie user)
    user = verify(token)  # the app's own check
    if not user:
        raise errors.Unauthenticated(_("Invalid token"))
    frappe.set_user(user)

app = FrappeAPI(title="My API", fastapi_path_format=True, authenticate=authenticate)
```

An app whose token check takes no argument and resets to Guest first (Mandoob's `resolve_bearer()`) wraps it so that it only runs when its header is sent:

```python
def authenticate(request) -> None:
    if request.headers.get("X-Mandoob-Token"):
        resolve_bearer()  # resets to Guest, then sets the rep only for a live token

app = FrappeAPI(..., authenticate=authenticate)  # not authenticate=resolve_bearer: that is a TypeError (500) on every route
```

- It runs on every route of the app, `allow_guest=True` ones included.
- Order: `Accept-Language`, the contract's 426, the hook, the Guest check (401), the size check (413), then frappeapi's body parsing.
- `frappe.set_user()` empties `frappe.form_dict`; frappeapi gives the route its `form_dict` back after the hook. frappeapi's own parameters come from `frappe.request` either way.
- The user it sets lasts for that route only. When the route returns (or raises), frappeapi puts the session back exactly as it was before the hook: user, sid, session data and the per-user caches. So Frappe's session refresh (`Session.update()`, the session expiry and `User.last_active`) applies to the cookie session if there was one, and the next request on the same worker never sees the hooked user.
- Code that runs after the route returns runs as the previous user (Guest, or the cookie user): `frappe.db.after_commit` callbacks, a lazily generated response body (a generator), and Frappe's after-request hooks. Do that work inside the route.

A route that checks a credential frappeapi cannot see beforehand (a webhook signature over the body) must be `allow_guest=True` and keep its own check.

### Responses

A route's return value is serialized to JSON with its `status_code`. Return a `Response` to send a body as it is:

```python
from frappeapi import Response

@app.get()
def export_items() -> Response:
    return Response(
        content=xlsx_bytes,  # bytes or str
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="items.xlsx"'},
    )
```

`JSONResponse` and `PlainTextResponse` (in `frappeapi.responses`) subclass `Response`. A returned `Response` keeps its own status. For a streamed or file body, return a werkzeug `Response`.

### Response Models

Filter response data:

```python
class UserResponse(BaseModel):
    id: int
    username: str
    email: str

@app.get(response_model=UserResponse)
def get_user(user_id: int):
    return {
        "id": user_id,
        "username": "john_doe",
        "email": "john@example.com",
        "password": "secret"  # Filtered out
    }
```

List responses:

```python
class Product(BaseModel):
    id: int
    name: str
    price: float

@app.get(response_model=List[Product])
def list_products():
    return [
        {"id": 1, "name": "Laptop", "price": 999.99},
        {"id": 2, "name": "Mouse", "price": 24.99}
    ]
```

### Error Handling

Raise HTTP exceptions:

```python
from frappeapi.exceptions import HTTPException

@app.get()
def get_item(item_id: int):
    if item_id < 0:
        raise HTTPException(status_code=400, detail="Item ID must be positive")
    return {"id": item_id}
```

Custom exception handlers:

```python
from frappeapi import JSONResponse, Request

class ItemNotFound(Exception):
    def __init__(self, item_id: int):
        self.item_id = item_id

@app.exception_handler(ItemNotFound)
def item_not_found_handler(request: Request, exc: ItemNotFound):
    return JSONResponse(
        status_code=404,
        content={"error": "ITEM_NOT_FOUND", "detail": f"Item {exc.item_id} not found"}
    )
```

Override validation error handler:

```python
from frappeapi.exceptions import RequestValidationError

@app.exception_handler(RequestValidationError)
def validation_error_handler(request: Request, exc: RequestValidationError):
    return JSONResponse(
        status_code=422,
        content={
            "error": "VALIDATION_ERROR",
            "details": [{"field": e["loc"][-1], "message": e["msg"]} for e in exc.errors()]
        }
    )
```

### Header Parameters

```python
from typing import Annotated
from frappeapi import Header

@app.get()
def get_user_info(
    user_agent: Annotated[str, Header()],
    x_custom_header: Annotated[str, Header()]
):
    return {"user_agent": user_agent, "custom_header": x_custom_header}

# Headers: User-Agent, X-Custom-Header (hyphen converted to underscore)
```

### Field Validation

String validation:

```python
class Product(BaseModel):
    name: str = Field(min_length=3, max_length=50)
    sku: str = Field(pattern="^[A-Z]{2}-[0-9]{4}$")  # Format: XX-0000
```

Numeric validation:

```python
class Order(BaseModel):
    quantity: int = Field(gt=0, le=100)
    unit_price: float = Field(gt=0)
    discount_percent: float = Field(ge=0, le=100)
```

## Version Compatibility

FrappeAPI automatically detects your Frappe version:

| Frappe Version | Support |
|---------------|---------|
| v14.x | Stable |
| v15.x | Stable |
| v16.x | Beta |

Check detected version:

```python
import frappeapi
print(frappeapi.get_detected_frappe_version())  # Returns: 14, 15, or 16
```

## Documentation

FrappeAPI follows FastAPI's interface. For detailed information, see [FastAPI's documentation](https://fastapi.tiangolo.com/).

## Roadmap

### Frappe Versions

- [x] Frappe V14 support
- [x] Frappe V15 support
- [x] Frappe V16 support (develop branch)

### Methods

- [x] `app.get(...)`
- [x] `app.post(...)`
- [x] `app.put(...)`
- [x] `app.patch(...)`
- [x] `app.delete(...)`

### Query Parameters

- [x] Automatic type parsing based on type hints
- [x] Required parameters (`needy: str`, `needy: str = ...`)
- [x] Optional parameters with defaults (`skip: int = 0`)
- [x] Optional parameters without defaults (`limit: int | None = None`)
- [x] Enum support
- [x] Boolean parameters
- [x] List parameters (`?q=foo&q=bar`)
- [x] Aliased parameters (`Query(alias="query")`)
- [x] Query parameter models
- [x] Automatic documentation generation

### Body Parameters

- [x] Pydantic model body (`item: Item`)
- [x] Multiple body parameters
- [x] Singular values with `Body()`
- [x] Embed body parameter
- [x] Nested models
- [x] Automatic type parsing

### Header Parameters

- [x] Basic header support
- [ ] Header parameter models
- [ ] Duplicate headers
- [ ] Forbid extra headers

### Cookie Parameters

- [ ] Cookie parameter support

### Form Data

- [x] Form fields with `Form()`
- [x] Multiple form fields
- [x] Form data as Pydantic model
- [ ] Forbid extra form fields

### File Uploads

- [x] Files as `bytes` with `File()`
- [x] Files as `UploadFile`
- [x] Optional file uploads
- [x] Multiple file uploads
- [x] Per-route upload size (`max_upload_size`)

### Error Handling

- [x] HTTPException
- [x] RequestValidationError
- [x] ResponseValidationError
- [x] Custom exception handlers
- [x] Override default handlers
- [ ] Frappe transaction management

### Response Models

- [x] `response_model` parameter
- [x] Return type annotations
- [x] Output filtering
- [x] `response_model` takes precedence over return type

### Validation

- [x] String validations (`min_length`, `max_length`, `pattern`)
- [x] Numeric validations (`gt`, `ge`, `lt`, `le`)
- [x] Metadata (`title`, `description`, `deprecated`)
- [x] `include_in_schema`

### Planned

- [ ] Rate limiting
- [ ] Dependencies (`Depends()` is refused at registration until then)
- [ ] Middleware
- [ ] Debugging capabilities
- [ ] Dotted path parameters

## Related

- [PR #23135](https://github.com/frappe/frappe/pull/23135): Type hints for API functions
- [PR #22300](https://github.com/frappe/frappe/pull/22300): Enhanced `frappe.whitelist()`
- [PR #19029](https://github.com/frappe/frappe/pull/19029): Type safety improvements
- [Issue #14905](https://github.com/frappe/frappe/issues/14905): API documentation discussion
