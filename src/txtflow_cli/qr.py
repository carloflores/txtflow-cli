"""Terminal QR rendering for pairing payloads."""

from __future__ import annotations

import io

import segno


def render_qr(payload: str) -> str:
    """Render a QR payload as compact Unicode half-blocks with a quiet zone."""

    qr = segno.make(payload, error="m")
    buffer = io.StringIO()
    qr.terminal(out=buffer, compact=True)
    return buffer.getvalue().rstrip("\n")
