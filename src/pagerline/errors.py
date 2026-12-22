"""Domain errors, mapped to HTTP status codes at the API edge."""


class PagerlineError(Exception):
    status_code = 400
    code = "bad_request"


class NotFound(PagerlineError):
    status_code = 404
    code = "not_found"


class Conflict(PagerlineError):
    status_code = 409
    code = "conflict"


class Invalid(PagerlineError):
    status_code = 422
    code = "invalid"


class Unauthorized(PagerlineError):
    status_code = 401
    code = "unauthorized"
