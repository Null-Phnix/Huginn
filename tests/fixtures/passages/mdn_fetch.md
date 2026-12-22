# Window: fetch() method

Baseline

Widely available

\*

This feature is well established and works across many devices and browser versions. It’s been available across browsers since March 2017.

\* Some parts of this feature may have varying levels of support.

- See full compatibility
- [Learn more](https://developer.mozilla.org/en-US/docs/Glossary/Baseline/Compatibility)

 

The **`fetch()`** method of the [`Window`](https://developer.mozilla.org/en-US/docs/Web/API/Window) interface starts the process of fetching a resource from the network, returning a promise that is fulfilled once the response is available.

The promise resolves to the [`Response`](https://developer.mozilla.org/en-US/docs/Web/API/Response) object representing the response to your request.

A `fetch()` promise only rejects when the request fails, for example, because of a badly-formed request URL or a network error.
A `fetch()` promise *does not* reject if the server responds with HTTP status codes that indicate errors (`404`, `504`, etc.).
Instead, a `then()` handler must check the [`Response.ok`](https://developer.mozilla.org/en-US/docs/Web/API/Response/ok) and/or [`Response.status`](https://developer.mozilla.org/en-US/docs/Web/API/Response/status) properties.

The `fetch()` method is controlled by the `connect-src` directive of [Content Security Policy](https://developer.mozilla.org/en-US/docs/Web/HTTP/Reference/Headers/Content-Security-Policy) rather than the directive of the resources it's retrieving.

**Note:**
The `fetch()` method's parameters are identical to those of the [`Request()`](https://developer.mozilla.org/en-US/docs/Web/API/Request/Request "Request()") constructor.

## Syntax

js

```
fetch(resource)
fetch(resource, options)
```

### Parameters

`resource`
:   This defines the resource that you wish to fetch. This can either be:

### Return value

A [`Promise`](https://developer.mozilla.org/en-US/docs/Web/JavaScript/Reference/Global_Objects/Promise) that resolves to a [`Response`](https://developer.mozilla.org/en-US/docs/Web/API/Response) object.

### Exceptions

`AbortError` [`DOMException`](https://developer.mozilla.org/en-US/docs/Web/API/DOMException)
:   The request was aborted due to a call to the [`AbortController`](https://developer.mozilla.org/en-US/docs/Web/API/AbortController) [`abort()`](https://developer.mozilla.org/en-US/docs/Web/API/AbortController/abort "abort()") method.

`NotAllowedError` [`DOMException`](https://developer.mozilla.org/en-US/docs/Web/API/DOMException)
:   Use of the [Private State Token API](https://developer.mozilla.org/en-US/docs/Web/API/Private_State_Token_API) operations is specifically disallowed by a [`private-state-token-issuance`](https://developer.mozilla.org/en-US/docs/Web/HTTP/Reference/Headers/Permissions-Policy/private-state-token-issuance) or [`private-state-token-redemption`](https://developer.mozilla.org/en-US/docs/Web/HTTP/Reference/Headers/Permissions-Policy/private-state-token-redemption) [Permissions Policy](https://developer.mozilla.org/en-US/docs/Web/HTTP/Guides/Permissions_Policy), and the `privateToken` option is specified, including a disallowed `privateToken.operation` type.

`TimeoutError` [`DOMException`](https://developer.mozilla.org/en-US/docs/Web/API/DOMException)
:   The request was aborted because the timeout of a signal created using [`AbortSignal.timeout()`](https://developer.mozilla.org/en-US/docs/Web/API/AbortSignal/timeout_static "AbortSignal.timeout()") elapsed.

[`TypeError`](https://developer.mozilla.org/en-US/docs/Web/JavaScript/Reference/Global_Objects/TypeError)
:   Can occur for the following reasons:

    - The requested URL is invalid.
    - The requested URL includes credentials (username and password).
    - The [`RequestInit`](https://developer.mozilla.org/en-US/docs/Web/API/RequestInit) object passed as the value of `options` included properties with invalid values.
    - The request is blocked, for example by a [Content Security Policy](https://developer.mozilla.org/en-US/docs/Web/HTTP/Guides/CSP) or because it's [mixed content](https://developer.mozilla.org/en-US/docs/Web/Security/Defenses/Mixed_content).
    - There is a network error (for example, because the device does not have connectivity).
    - The method is `GET` or `HEAD`, and the request has a body (either the `body` option is set to a value other than `null`, or `resource` is a `Request` that has a `body`).
    - The `body` option is a [`ReadableStream`](https://developer.mozilla.org/en-US/docs/Web/API/ReadableStream), and any of the following are true:
      - The `duplex` option isn't set.
      - The `mode` option is `no-cors`.
      - The `keepalive` option is `true`.
      - The stream is [locked or disturbed](https://developer.mozilla.org/en-US/docs/Web/API/Fetch_API/Using_Fetch#locked_and_disturbed_streams).
      - The connection to the server uses HTTP/1.x.
      - The server responds with a redirect other than [`303`](https://developer.mozilla.org/en-US/docs/Web/HTTP/Reference/Status/303), and the [`redirect`](https://developer.mozilla.org/en-US/docs/Web/API/RequestInit#redirect) option is `follow` (the default).
      - The stream produces a chunk that isn't a [`Uint8Array`](https://developer.mozilla.org/en-US/docs/Web/JavaScript/Reference/Global_Objects/Uint8Array).
      - The stream errors while the request is being sent.
    - The `privateToken` option is specified, including a `privateToken.operation` type of `send-redemption-record`, and the `privateToken.issuers` array is empty or not set, or one or more of the specified `issuers` aren't trustworthy HTTPS URLs.

## Examples

In our [Fetch Request example](https://github.com/mdn/dom-examples/tree/main/fetch/fetch-request "External link (opens in new tab)") (see [Fetch Request live](https://mdn.github.io/dom-examples/fetch/fetch-request/ "External link (opens in new tab)")) we
create a new [`Request`](https://developer.mozilla.org/en-US/docs/Web/API/Request) object using the relevant constructor, then fetch it
using a `fetch()` call. Since we are fetching an image, we run

## Specifications

| Specification |
| --- |
| [Fetch  # fetch-method](https://fetch.spec.whatwg.org/#fetch-method) |

## Browser compatibility

Enable JavaScript to view this browser compatibility table.

## See also

- [`WorkerGlobalScope.fetch()`](https://developer.mozilla.org/en-US/docs/Web/API/WorkerGlobalScope/fetch)
- [Fetch API](https://developer.mozilla.org/en-US/docs/Web/API/Fetch_API)
- [ServiceWorker API](https://developer.mozilla.org/en-US/docs/Web/API/Service_Worker_API)
- [HTTP access control (CORS)](https://developer.mozilla.org/en-US/docs/Web/HTTP/Guides/CORS)
- [HTTP](https://developer.mozilla.org/en-US/docs/Web/HTTP)

## Help improve MDN

Was this page helpful to you?

Yes

No

[Learn how to contribute](https://developer.mozilla.org/en-US/docs/MDN/Community/Getting_started)

This page was last modified on Dec 20, 2026 by [MDN contributors](https://developer.mozilla.org/en-US/docs/Web/API/Window/fetch/contributors.txt).
