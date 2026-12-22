"""Errors whose text Huginn wrote itself.

A caller, a job record and a webhook get only such a text. See own_words() in
web_address.py: for any other error they get its kind and the site. So a new
``raise`` with words for the caller uses a class from here, or one of its own.
"""

from __future__ import annotations

from typing import Any

# The kinds StarSearch gives. Any other first word may come from a page.
_DAEMON_KINDS = frozenset(
    "AmbiguousDownload AuditUnavailable AuthenticationFailed BrowserLaunchFailed CapabilityDenied CapacityExceeded CertificateInvalid ClickFailed "
    "ContextAlreadyExists ContextConfigMismatch ContextCorrupt ContextInUse ContextLimitExceeded ContextNotFound "
    "ContextQuarantined ContextRequiresProcessIsolation ContextStoreIO ContextStoreUnsafe DNSResolutionFailed "
    "DaemonShuttingDown DocumentChanged DocumentMismatch DocumentUnknown DownloadListFailed DownloadNotComplete "
    "DownloadNotFound DownloadReadFailed DownloadRefused EgressUnverified ElementNotFound EvaluateFailed "
    "EvaluateSerializationError ForwardSerializeFailed GetContentFailed GetCookiesFailed GoBackFailed GoForwardFailed "
    "HoverFailed IncompatibleProtocol InjectionDetected InvalidContextName InvalidCookie InvalidDownloadId "
    "InvalidNavigationURL InvalidOffset InvalidSelector InvalidTimeout NavigationFailed NavigationMetadataFailed "
    "NavigationTimeout NoBrowserPage ParseError PressKeyFailed ProfileDirectoryFailed ReadFailed "
    "RecoveryConfirmationRequired SSRFBlocked ScreenshotFailed ScrollFailed SessionClosed SessionNotFound "
    "SessionOwnerUnreachable SetCookiesFailed StealthSetupFailed TypeFailed TypeIncomplete UnsupportedVersion WaitForNavigationFailed "
    "WaitForNavigationTimeout WaitForTimeout".split()
)


def text_of(exc: BaseException) -> str:
    """The whole text of an error, for a decision inside Huginn. Empty when it has none to give."""
    try:
        return str.__str__(str(exc))  # A plain str, also when the error made one of a class of its own.
    except Exception:  # Some errors cannot even be printed, and this runs while one is handled.
        return ""


def is_own_fault(exc: BaseException) -> bool:
    """Whether an error is most likely a mistake in Huginn's code, so that the log needs its traceback."""
    return isinstance(exc, (TypeError, AttributeError, NameError, LookupError))


class HuginnValueError(ValueError):
    """Something given to Huginn cannot be used. The words do not repeat what was given."""


class HuginnRuntimeError(RuntimeError):
    """Huginn could not do what was asked."""


class StarSearchError(HuginnRuntimeError):
    """The daemon refused a command.

    The whole text is for decisions inside Huginn. The daemon puts addresses and
    browser messages in it, so a caller gets *public*: the command and the kind.
    """

    def __init__(self, command: str, error: Any, detail: Any = None):
        error = str(error or "unknown daemon error")
        super().__init__(f"StarSearch {command} failed: {error}" + (f": {detail}" if detail else ""))
        kind = error.partition(":")[0]
        self.public = f"StarSearch {command} failed: {kind if kind in _DAEMON_KINDS else 'no known kind of error'}"


class CertificateInvalidError(HuginnRuntimeError):
    """The site's certificate is not valid, and the page was not loaded.

    Asking again gives the same answer. No other browser is asked either, because it could skip the check.
    *advice* tells the caller how the page can be read without the check, or why it cannot.
    """

    public = "The site's certificate is not valid, so the page was not loaded"
    advice = ""


def certificate_refusal(exc: BaseException) -> CertificateInvalidError | None:
    """The error to raise when Chromium or Python's own TLS refused the site's certificate."""
    text = text_of(exc)
    refused = "net::ERR_CERT_" in text or "CERTIFICATE_VERIFY_FAILED" in text
    return CertificateInvalidError(text) if refused else None


def daemon_error(command: str, error: Any, detail: Any = None) -> HuginnRuntimeError:
    """The error for a command that the daemon refused."""
    refused = StarSearchError(command, error, detail)
    is_certificate = str(error).partition(":")[0] == "CertificateInvalid"
    return CertificateInvalidError(text_of(refused)) if is_certificate else refused
