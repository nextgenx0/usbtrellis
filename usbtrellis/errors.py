# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2026 usbtrellis contributors
"""Stable error codes (protocol v1, see PROTOCOL.md) and the exception that carries them."""

from __future__ import annotations

from typing import Any, Optional

# Protocol v1 error codes; the ones at the end were added later (marked "added by this helper").
RETRYABLE = {
    "busy",
    "timeout",
    "session.not_ready",
    "session.changed",
    "transport.lost",
    "transport.usbmux_unavailable",
    "device.locked",
    "device.not_found",
    "wifi.not_discoverable",
    "media.camera_in_use",
    "fs.io",
    "usb.busy",
}

KNOWN_CODES = {
    "proto.handshake_required", "proto.unknown_op", "proto.bad_args", "proto.duplicate_id", "proto.too_large",
    "busy", "timeout", "cancelled",
    "session.not_ready", "session.stale_epoch", "session.changed", "session.ended",
    "device.not_found", "device.locked", "device.not_trusted", "device.identity_mismatch", "device.unsupported_os",
    "devmode.off", "devmode.restart_required",
    "ddi.required", "ddi.mount_failed", "ddi.invalid",
    "transport.usbmux_unavailable", "transport.lost",
    "wifi.not_discoverable", "wifi.not_enabled", "wifi.not_provisioned",
    "media.camera_in_use",
    "fs.not_found", "fs.exists", "fs.not_dir", "fs.is_dir", "fs.not_empty", "fs.read_only",
    "fs.precondition_failed", "fs.changed_during_read", "fs.too_many_entries", "fs.name_unsupported", "fs.io",
    "app.install_failed", "app.not_found",
    "logs.unavailable",
    "unsupported",
    "internal",
    # added by this helper
    "proto.version_unsupported",   # session.hello asked for a protocol version the helper does not speak
    "data.unavailable",            # bulk data pipes were not supplied or are broken
    "data.hash_mismatch",          # received bytes do not match the host-supplied SHA-256
    "data.length_mismatch",        # received byte count differs from the declared total
    "data.flow_violation",         # host sent more than the granted credit or a wrong offset
    "fs.link_outside_root",        # a symbolic link points outside the root
    # direct USB access (PROTOCOL.md "USB bulk relay")
    "usb.unavailable",             # libusb0.dll is missing, could not be loaded, or a call into it hung
    "usb.ambiguous",               # several phones match; name one
    "usb.open_failed",             # libusb0 could not open the phone
    "usb.claim_failed",            # the interface could not be claimed (held by another driver or program)
    "usb.no_interface",            # no matching interface in the phone's current configuration
    "usb.busy",                    # a relay is already open on this phone
    "usb.io",                      # a USB transfer failed without the phone being lost
}


class HelperError(Exception):
    """An error that becomes an ERR object on the wire."""

    def __init__(self, code: str, message: str = "", *, retryable: Optional[bool] = None,
                 details: Optional[dict[str, Any]] = None) -> None:
        super().__init__(message or code)
        self.code = code
        self.message = message or code
        self.retryable = (code in RETRYABLE) if retryable is None else retryable
        self.details = details

    def to_wire(self, phase: Optional[str] = None) -> dict[str, Any]:
        err: dict[str, Any] = {"code": self.code, "message": self.message, "retryable": self.retryable}
        if phase is not None:
            err["phase"] = phase
        if self.details:
            err["details"] = self.details
        return err


def bad_args(message: str, **details: Any) -> HelperError:
    return HelperError("proto.bad_args", message, details=details or None)
