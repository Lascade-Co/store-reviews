import logging
import os
import time

import requests


LOG = logging.getLogger(__name__)


def env_flag(name: str) -> bool:
    """True when env var ``name`` is set to a truthy string (true/1/yes/on)."""
    return os.environ.get(name, "").strip().lower() in {"true", "1", "yes", "on"}


def write_github_output(pairs: dict) -> None:
    """Append ``key=value`` lines to the GitHub Actions step-output file.

    A no-op when ``GITHUB_OUTPUT`` is unset (a local run), so the same scripts
    work in and out of CI. Values must be single-line — JSON is fine, it has no
    raw newlines.
    """
    path = os.environ.get("GITHUB_OUTPUT")
    if not path:
        return
    with open(path, "a", encoding="utf-8") as handle:
        for key, value in pairs.items():
            text = str(value)
            # A newline here would inject an extra output line (output spoofing),
            # so refuse it — callers must use the multiline/heredoc form instead.
            if "\n" in text or "\r" in text:
                raise ValueError(f"GITHUB_OUTPUT value for {key!r} must not contain a newline")
            handle.write(f"{key}={text}\n")


def request_with_retries(method: str, url: str, **kwargs) -> requests.Response:
    """Retry safe transient failures without blindly replaying ambiguous writes."""
    retries = kwargs.pop("retries", 3)
    backoff = kwargs.pop("backoff", 1.0)
    retry_network_errors = kwargs.pop("retry_network_errors", True)
    retry_server_errors = kwargs.pop("retry_server_errors", True)
    operation = kwargs.pop("operation", f"{method} {url}")

    for attempt in range(retries + 1):
        try:
            response = requests.request(method, url, **kwargs)
        except requests.RequestException:
            if not retry_network_errors or attempt == retries:
                raise
            LOG.warning("Transient network error during %s; retry %d/%d", operation, attempt + 1, retries)
            time.sleep(backoff * (2 ** attempt))
            continue

        if response.status_code == 429:
            if attempt == retries:
                return response
            retry_after = response.headers.get("Retry-After")
            try:
                delay = max(0.0, float(retry_after)) if retry_after else backoff * (2 ** attempt)
            except ValueError:
                delay = backoff * (2 ** attempt)
            LOG.warning(
                "Rate limited during %s; retrying in %.1f seconds (%d/%d)",
                operation,
                delay,
                attempt + 1,
                retries,
            )
            time.sleep(delay)
            continue

        if response.status_code >= 500 and retry_server_errors:
            if attempt == retries:
                return response
            LOG.warning("Server error %s during %s; retry %d/%d", response.status_code, operation, attempt + 1, retries)
            time.sleep(backoff * (2 ** attempt))
            continue

        return response

    raise RuntimeError("HTTP request retry loop exited unexpectedly")
