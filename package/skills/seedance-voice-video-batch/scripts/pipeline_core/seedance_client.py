"""Seedance HTTP transport with endpoint validation and paid-submit safety."""
from __future__ import annotations

import json
import mimetypes
import os
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Callable

from manage_api_pool import BalanceExhaustedError, raise_if_balance_error, sanitize_error
from .schema import validate_transport_url

RETRYABLE_HTTP_CODES = {408, 429, 500, 502, 503, 504}
RequestFn = Callable[[str, str, dict[str, str], bytes | None, float], Any]


class HTTPStatusError(RuntimeError):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def _default_request(method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: float) -> Any:
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    return urllib.request.urlopen(request, timeout=timeout)


def _send(
    method: str,
    url: str,
    headers: dict[str, str],
    body: bytes | None,
    timeout: float,
    request_fn: RequestFn | None,
) -> Any:
    return (request_fn or _default_request)(method, url, headers, body, timeout)


def _status(response: Any) -> int:
    return int(getattr(response, "status", getattr(response, "code", 200)))


def _read(response: Any, size: int = -1) -> bytes:
    value = response.read(size)
    return value if isinstance(value, bytes) else str(value).encode("utf-8")


def _close(response: Any) -> None:
    close = getattr(response, "close", None)
    if callable(close):
        close()


def _safe_message(message: str, api_key: str) -> str:
    return sanitize_error(message, (api_key,))


def _raise_response_error(status: int, body: bytes, api_key: str, prefix: str = "HTTP") -> None:
    message = _safe_message(f"{prefix} {status}: {body[:1000].decode('utf-8', 'replace')}", api_key)
    raise_if_balance_error(message, status)
    raise HTTPStatusError(status, message)


def _url(url: str) -> str:
    validate_transport_url(url)
    return url.strip()


def multipart_upload(
    url: str,
    api_key: str,
    file_path: Path,
    fields: dict[str, str],
    max_retries: int = 2,
    *,
    request_fn: RequestFn | None = None,
    retry_safe: bool = True,
) -> dict[str, Any]:
    url = _url(url)
    boundary = "----MediaKit" + uuid.uuid4().hex
    parts = [
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{value}\r\n".encode("utf-8")
        for name, value in fields.items()
    ]
    mime = mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"
    prefix = b"".join(parts) + (
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{file_path.name}\"\r\n"
        f"Content-Type: {mime}\r\n\r\n"
    ).encode("utf-8")
    suffix = f"\r\n--{boundary}--\r\n".encode("utf-8")
    body = prefix + file_path.read_bytes() + suffix
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": f"multipart/form-data; boundary={boundary}",
        "Content-Length": str(len(body)),
    }
    retries = max(0, max_retries) if retry_safe else 0
    last_error: Exception | None = None
    for attempt in range(retries + 1):
        response = None
        try:
            response = _send("POST", url, headers, body, 180, request_fn)
            status = _status(response)
            result_body = _read(response)
            if status >= 400:
                message = _safe_message(
                    f"Upload HTTP {status}: {result_body[:500].decode('utf-8', 'replace')}", api_key
                )
                try:
                    raise_if_balance_error(message, status)
                except BalanceExhaustedError:
                    raise
                if status in RETRYABLE_HTTP_CODES and attempt < retries:
                    time.sleep(min(4.0, 0.5 * (2 ** attempt)))
                    continue
                raise HTTPStatusError(status, message)
            try:
                return json.loads(result_body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                raise RuntimeError("Upload returned invalid JSON") from None
        except urllib.error.HTTPError as exc:
            status = int(exc.code)
            body = exc.read(1000)
            message = _safe_message(
                f"Upload HTTP {status}: {body.decode('utf-8', 'replace')}; URL {exc.geturl()}", api_key
            )
            try:
                raise_if_balance_error(message, status)
            except BalanceExhaustedError:
                raise
            if status in RETRYABLE_HTTP_CODES and attempt < retries:
                time.sleep(min(4.0, 0.5 * (2 ** attempt)))
                continue
            raise HTTPStatusError(status, message) from exc
        except (BalanceExhaustedError, HTTPStatusError):
            raise
        except Exception as exc:
            last_error = exc
            if attempt < retries:
                time.sleep(min(4.0, 0.5 * (2 ** attempt)))
                continue
            raise RuntimeError(_safe_message(f"Upload connection failed: {exc}", api_key)) from exc
        finally:
            if response is not None:
                _close(response)
    raise RuntimeError(_safe_message(f"Upload failed: {last_error}", api_key))


def json_request(
    method: str,
    url: str,
    api_key: str,
    payload: dict[str, Any] | None = None,
    max_retries: int | None = None,
    *,
    idempotency_key: str | None = None,
    request_fn: RequestFn | None = None,
) -> dict[str, Any]:
    method = method.upper()
    url = _url(url)
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    headers = {"Authorization": f"Bearer {api_key}"}
    if data is not None:
        headers["Content-Type"] = "application/json; charset=utf-8"
    if idempotency_key:
        if "\r" in idempotency_key or "\n" in idempotency_key:
            raise ValueError("Invalid idempotency key")
        headers["Idempotency-Key"] = idempotency_key

    retry_contract = method == "GET" or (method == "POST" and bool(idempotency_key))
    if not retry_contract:
        retries = 0
    elif max_retries is None:
        retries = 2
    else:
        retries = max(0, max_retries)

    last_error: Exception | None = None
    for attempt in range(retries + 1):
        response = None
        try:
            response = _send(method, url, headers, data, 180, request_fn)
            status = _status(response)
            result_body = _read(response)
            if status >= 400:
                message = _safe_message(
                    f"HTTP {status}: {result_body[:1000].decode('utf-8', 'replace')}", api_key
                )
                try:
                    raise_if_balance_error(message, status)
                except BalanceExhaustedError:
                    raise
                if status in RETRYABLE_HTTP_CODES and attempt < retries:
                    time.sleep(min(4.0, 0.5 * (2 ** attempt)))
                    continue
                raise HTTPStatusError(status, message)
            try:
                parsed = json.loads(result_body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                raise RuntimeError("API returned invalid JSON") from None
            if not isinstance(parsed, dict):
                raise RuntimeError("API returned a non-object JSON response")
            return parsed
        except urllib.error.HTTPError as exc:
            body = exc.read(1000)
            status = int(exc.code)
            message = _safe_message(
                f"HTTP {status}: {body.decode('utf-8', 'replace')}; URL {exc.geturl()}", api_key
            )
            try:
                raise_if_balance_error(message, status)
            except BalanceExhaustedError:
                raise
            if status in RETRYABLE_HTTP_CODES and attempt < retries:
                time.sleep(min(4.0, 0.5 * (2 ** attempt)))
                continue
            raise HTTPStatusError(status, message) from exc
        except (BalanceExhaustedError, HTTPStatusError):
            raise
        except Exception as exc:
            last_error = exc
            if attempt < retries:
                time.sleep(min(4.0, 0.5 * (2 ** attempt)))
                continue
            raise RuntimeError(_safe_message(f"Request failed: {exc}; URL {url}", api_key)) from exc
        finally:
            if response is not None:
                _close(response)
    raise RuntimeError(_safe_message(f"Request failed: {last_error}; URL {url}", api_key))


def download(
    url: str,
    api_key: str,
    destination: Path,
    max_retries: int = 2,
    *,
    request_fn: RequestFn | None = None,
) -> None:
    url = _url(url)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temp = destination.with_suffix(destination.suffix + ".part")
    headers = {"Authorization": f"Bearer {api_key}"}
    for attempt in range(max(0, max_retries) + 1):
        response = None
        try:
            response = _send("GET", url, headers, None, 300, request_fn)
            status = _status(response)
            if status >= 400:
                body = _read(response, 1000)
                message = _safe_message(
                    f"Download HTTP {status}: {body.decode('utf-8', 'replace')}; URL {url}", api_key
                )
                try:
                    raise_if_balance_error(message, status)
                except BalanceExhaustedError:
                    raise
                if status in RETRYABLE_HTTP_CODES and attempt < max_retries:
                    time.sleep(min(4.0, 0.5 * (2 ** attempt)))
                    continue
                raise HTTPStatusError(status, message)
            with temp.open("wb") as output:
                while True:
                    chunk = _read(response, 1024 * 1024)
                    if not chunk:
                        break
                    output.write(chunk)
            os.replace(temp, destination)
            return
        except urllib.error.HTTPError as exc:
            status = int(exc.code)
            body = exc.read(1000)
            message = _safe_message(
                f"Download HTTP {status}: {body.decode('utf-8', 'replace')}; URL {exc.geturl()}", api_key
            )
            try:
                raise_if_balance_error(message, status)
            except BalanceExhaustedError:
                raise
            if status in RETRYABLE_HTTP_CODES and attempt < max_retries:
                time.sleep(min(4.0, 0.5 * (2 ** attempt)))
                continue
            raise HTTPStatusError(status, message) from exc
        except (BalanceExhaustedError, HTTPStatusError):
            raise
        except Exception as exc:
            try:
                temp.unlink()
            except FileNotFoundError:
                pass
            if attempt < max_retries:
                time.sleep(min(4.0, 0.5 * (2 ** attempt)))
                continue
            raise RuntimeError(_safe_message(f"Download connection failed: {exc}; URL {url}", api_key)) from exc
        finally:
            if response is not None:
                _close(response)
