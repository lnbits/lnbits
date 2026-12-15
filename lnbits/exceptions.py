import sys
import traceback
from http import HTTPStatus
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse, Response
from loguru import logger
from shortuuid import uuid
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from starlette.routing import Mount
from starlette.templating import Jinja2Templates

from lnbits.settings import settings

from .helpers import core_template_context, path_segments, template_renderer

_not_found_templates = Jinja2Templates(directory=Path(__file__).with_name("templates"))
_not_found_templates.env.autoescape = True


class PaymentError(Exception):
    def __init__(self, message: str, status: str = "pending"):
        self.message = message
        self.status = status


class InvoiceError(Exception):
    def __init__(self, message: str, status: str = "pending"):
        self.message = message
        self.status = status


class UnsupportedError(Exception):
    pass


def render_html_error(request: Request, exc: Exception) -> Response | None:
    # Only the browser sends "text/html" request
    # not fail proof, but everything else get's a JSON response

    if not request.headers:
        return None

    if not _is_browser_request(request):
        return None

    if isinstance(exc, HTTPException) and (exc.headers or {}).get(
        "two-factor-required"
    ):
        from urllib.parse import urlencode

        query = (
            urlencode({"usr": request.query_params["usr"]})
            if "usr" in request.query_params
            else ""
        )
        return RedirectResponse("/2fa" + ("?" + query if query else ""))

    if (
        isinstance(exc, HTTPException)
        and exc.headers
        and "token-expired" in exc.headers
    ):
        response = RedirectResponse("/")
        response.delete_cookie("cookie_access_token")
        response.delete_cookie("is_lnbits_user_authorized")
        response.set_cookie("is_access_token_expired", "true")
        return response

    status_code: int = (
        exc.status_code
        if isinstance(exc, HTTPException)
        else HTTPStatus.INTERNAL_SERVER_ERROR
    )

    return template_renderer().TemplateResponse(
        request,
        "error.html",
        {
            "err": f"Error: {exc!s}",
            "status_code": int(status_code),
            "message": str(exc).split(":")[-1].strip(),
        },
        status_code,
    )


def register_exception_handlers(app: FastAPI):  # noqa: C901
    """Register exception handlers for the FastAPI app"""

    @app.exception_handler(Exception)
    async def exception_handler(request: Request, exc: Exception):
        etype, _, tb = sys.exc_info()
        traceback.print_exception(etype, exc, tb)
        exception_id = uuid()
        logger.error(f"Exception ID: {exception_id}\n{exc!s}")
        return render_html_error(request, exc) or JSONResponse(
            status_code=HTTPStatus.INTERNAL_SERVER_ERROR,
            content={"detail": f"Unexpected error! ID: {exception_id}"},
        )

    @app.exception_handler(AssertionError)
    async def assert_error_handler(request: Request, exc: AssertionError):
        etype, _, tb = sys.exc_info()
        traceback.print_exception(etype, exc, tb)
        logger.warning(f"AssertionError: {exc!s}")
        return render_html_error(request, exc) or JSONResponse(
            status_code=HTTPStatus.BAD_REQUEST,
            content={"detail": str(exc)},
        )

    @app.exception_handler(ValueError)
    async def value_error_handler(request: Request, exc: ValueError):
        etype, _, tb = sys.exc_info()
        traceback.print_exception(etype, exc, tb)
        logger.warning(f"ValueError: {exc!s}")
        return render_html_error(request, exc) or JSONResponse(
            status_code=HTTPStatus.BAD_REQUEST,
            content={"detail": str(exc)},
        )

    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(
        request: Request, exc: RequestValidationError
    ):
        # Pydantic 2 includes raw inputs and exception objects in validation errors.
        errors = jsonable_encoder(
            [
                {key: value for key, value in error.items() if key != "input"}
                for error in exc.errors()
            ],
            custom_encoder={Exception: str},
        )
        logger.error(f"RequestValidationError: {errors}")
        return render_html_error(
            request, RequestValidationError(errors)
        ) or JSONResponse(
            status_code=HTTPStatus.BAD_REQUEST,
            content={"detail": errors},
        )

    @app.exception_handler(HTTPException)
    async def http_exception_handler(request: Request, exc: HTTPException):
        logger.error(f"HTTPException {exc.status_code}: {exc.detail}")
        return render_html_error(request, exc) or JSONResponse(
            status_code=exc.status_code,
            content={"detail": exc.detail},
            headers=exc.headers,
        )

    @app.exception_handler(PaymentError)
    async def payment_error_handler(request: Request, exc: PaymentError):
        logger.error(f"{exc.message}, {exc.status}")
        return JSONResponse(
            status_code=520,
            content={"detail": exc.message, "status": exc.status},
        )

    @app.exception_handler(InvoiceError)
    async def invoice_error_handler(request: Request, exc: InvoiceError):
        logger.error(f"{exc.message}, Status: {exc.status}")
        return JSONResponse(
            status_code=520,
            content={"detail": exc.message, "status": exc.status},
        )

    @app.exception_handler(404)
    async def error_handler_404(request: Request, exc: HTTPException):
        if _is_unmatched_route(request):
            handler = getattr(app.state, "unmatched_route_handler", not_found_response)
            try:
                return await handler(request, exc)
            except RateLimitExceeded as limit_exc:
                # Exceptions raised inside an exception handler need handling here.
                return _rate_limit_exceeded_handler(request, limit_exc)
        return await not_found_response(request, exc)


async def not_found_response(request: Request, exc: HTTPException) -> Response:
    if not request.url.path.endswith("routes.json"):
        logger.error(f"404: {request.url.path} {exc.status_code}: {exc.detail}")

    # The full error page runs core scripts that cannot run in the frame sandbox.
    if request.url.path.startswith("/ext-frame/") or not _is_browser_request(request):
        return JSONResponse(
            status_code=exc.status_code,
            content={"detail": exc.detail},
        )

    path = path_segments(request.url.path)[0]
    status_code = HTTPStatus.NOT_FOUND
    message: str = "Page not found."

    if settings.is_ready_to_install_extension_id(path):
        status_code = HTTPStatus.FORBIDDEN
        message = f"Extension '{path}' not installed. Ask the admin to install it."
    elif _is_unmatched_route(request):
        return _not_found_templates.TemplateResponse(
            request,
            "404.html",
            {
                **core_template_context(),
                "status_code": int(status_code),
                "message": message,
            },
            status_code=HTTPStatus.NOT_FOUND,
        )

    return template_renderer().TemplateResponse(
        request,
        "error.html",
        {"status_code": int(status_code), "message": message},
        int(status_code),
    )


def _is_unmatched_route(request: Request) -> bool:
    # A missing static file matches its mount without matching a route inside it.
    route = request.scope.get("route")
    return route is None or isinstance(route, Mount)


def _is_browser_request(request: Request) -> bool:
    # Check a few common browser agents, also not fail proof
    if "api/v1" in request.url.path:
        return False

    browser_agents = ["Mozilla", "Chrome", "Safari"]
    if any(agent in request.headers.get("user-agent", "") for agent in browser_agents):
        return True

    if "text/html" in request.headers.get("accept", ""):
        return True

    return False
