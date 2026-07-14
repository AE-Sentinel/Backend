"""Application error type and error codes used across services and handlers."""
from __future__ import annotations


class AppError(Exception):
    """Domain error carrying a stable code and an HTTP status.

    The REST layer maps this onto the standard error envelope
    ``{"code": ..., "message": ...}``.
    """

    def __init__(self, code: str, message: str, status_code: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code

    def to_dict(self) -> dict:
        return {"code": self.code, "message": self.message}


# --- Error codes -------------------------------------------------------------
VALIDATION_ERROR = "VALIDATION_ERROR"
DUPLICATE_EVENT = "DUPLICATE_EVENT"
LINE_NOT_FOUND = "LINE_NOT_FOUND"
EVENT_NOT_FOUND = "EVENT_NOT_FOUND"
ALERT_NOT_FOUND = "ALERT_NOT_FOUND"
SMS_RECIPIENT_NOT_FOUND = "SMS_RECIPIENT_NOT_FOUND"
VESSEL_NOT_FOUND = "VESSEL_NOT_FOUND"
BOLLARD_NOT_FOUND = "BOLLARD_NOT_FOUND"
BOLLARD_FULL = "BOLLARD_FULL"
BOLLARD_IN_USE = "BOLLARD_IN_USE"
SENSOR_ALREADY_BOUND = "SENSOR_ALREADY_BOUND"
SENSOR_IN_USE = "SENSOR_IN_USE"
SENSOR_NOT_BOUND = "SENSOR_NOT_BOUND"
LINE_SENSOR_NOT_BOUND = "LINE_SENSOR_NOT_BOUND"
SENSOR_LINE_MISMATCH = "SENSOR_LINE_MISMATCH"
LINE_MOORED = "LINE_MOORED"
ALREADY_EXISTS = "ALREADY_EXISTS"
ROUTE_NOT_FOUND = "ROUTE_NOT_FOUND"
INTERNAL_ERROR = "INTERNAL_ERROR"
