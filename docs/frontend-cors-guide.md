# Frontend guide: calling the API from a React app (CORS)

This guide is for a frontend developer who builds a React (or any browser) app on
top of the URL shortener API.

## 1. What CORS is, in one story

Our API is an office building. A browser is a **security guard** standing at the
door of every web page.

- A page from `http://localhost:5173` (your React app) wants to call
  `http://localhost:8000/api/v1/urls/` (our API). Those are **different origins**,
  so the guard stops the call and asks the building: *"Do you accept visitors
  from `localhost:5173`?"*
- The building answers with a list on the door: the `Access-Control-Allow-*`
  headers. If `localhost:5173` is on the list, the guard lets the page read the
  answer. If not, the guard blocks it, and the page sees only "CORS error".

**An origin** = scheme + host + port: `http://localhost:5173`, `https://app.example.com`.
Two URLs with any of the three different are different origins.

Two important facts:

1. **CORS is enforced by the browser, not the server.** `curl`, Postman and other
   backend services ignore it. CORS protects **users**: it stops a malicious site
   open in their browser from reading our API's answers.
2. **CORS is not authentication.** An allowed origin still needs a valid
   access token for protected endpoints.

## 2. Server setup

The allowed origins come from the environment (never hard-coded):

```env
# .env
CORS_ALLOWED_ORIGINS=http://localhost:5173,https://app.example.com
CORS_ALLOW_CREDENTIALS=false
```

- Empty `CORS_ALLOWED_ORIGINS` (the default) = no CORS headers at all: browsers
  block every other site.
- The app refuses to start with `CORS_ALLOWED_ORIGINS=*` **and**
  `CORS_ALLOW_CREDENTIALS=true`. "Every website, with the user's cookies" would let
  any site act as the logged-in user. Browsers also reject that combination.
- We keep credentials **off** because our tokens travel in the `Authorization`
  header, not in cookies. A header we set ourselves in `fetch` needs no
  credentials mode.

Code: `app/core/config.py` (`cors_allowed_origins`, `cors_allow_credentials`) and
`add_cors()` in `app/core/middleware.py`.

## 3. The preflight request

For a "simple" request (a GET with no special headers) the browser sends the call
directly, with an `Origin` header. For anything else, such as a `POST` with a JSON
body or any call with an `Authorization` header, it first sends a **preflight**:
an `OPTIONS` request that asks permission.

```http
OPTIONS /api/v1/urls/ HTTP/1.1
Origin: http://localhost:5173
Access-Control-Request-Method: POST
Access-Control-Request-Headers: authorization, content-type
```

Our answer for an allowed origin:

```http
HTTP/1.1 200 OK
Access-Control-Allow-Origin: http://localhost:5173
Access-Control-Allow-Methods: GET, POST, PUT, DELETE
Access-Control-Allow-Headers: Accept, Accept-Language, Authorization, Content-Language, Content-Type, X-Request-ID
Access-Control-Max-Age: 600
Vary: Origin, Access-Control-Request-Method, Access-Control-Request-Headers, ...
X-Request-ID: 659f91796d5d407e9143a75d3534c397
```

(`Accept`, `Accept-Language` and `Content-Language` are always allowed by browsers;
Starlette lists them too.)

Then the browser sends the real `POST`. The real response carries:

```http
Access-Control-Allow-Origin: http://localhost:5173
Access-Control-Expose-Headers: X-Request-ID, Retry-After, Idempotent-Replayed
Vary: Origin
```

| Header | Meaning |
|---|---|
| `Access-Control-Allow-Origin` | Which origin may read this answer. Exactly yours, or missing (= blocked) |
| `Access-Control-Allow-Methods` | HTTP methods allowed cross-site: `GET, POST, PUT, DELETE` |
| `Access-Control-Allow-Headers` | Request headers the page may send: `Authorization`, `Content-Type`, `X-Request-ID`, `Idempotency-Key` |
| `Access-Control-Allow-Credentials` | `true` only if cookies may be sent. **Not sent by us** (credentials are off) |
| `Access-Control-Max-Age` | Seconds the browser may reuse the preflight answer (600 = 10 minutes) |
| `Access-Control-Expose-Headers` | Our response headers JavaScript may read: `X-Request-ID` (for bug reports), `Retry-After` (after a 429), `Idempotent-Replayed` (a repeated create got the earlier answer) |
| `Vary: Origin` | Tells caches the answer depends on the `Origin` header |

A disallowed origin gets `400` on the preflight and no `Access-Control-Allow-Origin`
header, so the browser blocks the call.

**Trailing slashes.** Every API path answers both with and without the final `/`
(`/api/v1/urls/` and `/api/v1/urls`). That matters for CORS: a browser does not
follow a redirect on a preflight, so a `307` "add the slash" answer would fail.

## 4. React example

```js
// api.js: a tiny API client for the URL shortener
const API = "http://localhost:8000/api/v1";

// Access token in memory only (lost on page reload, safe from other tabs' scripts).
// The refresh token is long-lived: keep it in memory too, or in sessionStorage
// if the user must stay logged in after a reload. Never in a URL.
let accessToken = null;
let refreshToken = null;

// 1. Log in. OAuth2 password flow: a FORM, with the email in "username"
export async function login(email, password) {
  const response = await fetch(`${API}/auth/login/`, {
    method: "POST",
    headers: { "Content-Type": "application/x-www-form-urlencoded" },
    body: new URLSearchParams({ username: email, password }),
  });
  if (!response.ok) throw new Error("Wrong email or password");
  const tokens = await response.json(); // { access_token, refresh_token, token_type }
  accessToken = tokens.access_token;
  refreshToken = tokens.refresh_token;
}

// 2. Get a new token pair. A refresh token works ONCE: always keep the new one
async function refreshTokens() {
  const response = await fetch(`${API}/auth/refresh/`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ refresh_token: refreshToken }),
  });
  if (!response.ok) {
    accessToken = refreshToken = null; // the user must log in again
    throw new Error("Session expired, please log in again");
  }
  const tokens = await response.json();
  accessToken = tokens.access_token;
  refreshToken = tokens.refresh_token;
}

// 3. Any protected call: send the Bearer token; on 401, refresh once and retry
async function authorizedFetch(path, options = {}) {
  const send = () =>
    fetch(`${API}${path}`, {
      ...options,
      headers: {
        ...options.headers,
        Authorization: `Bearer ${accessToken}`,
      },
    });

  let response = await send();
  if (response.status === 401 && refreshToken) {
    await refreshTokens();
    response = await send();
  }
  return response;
}

// 4. Create a short URL
// One key per click of "Shorten", made BEFORE the first try and reused by every
// retry: if the answer was lost, the retry gets the same URL, never a second one
export async function createShortUrl(originalUrl, idempotencyKey = crypto.randomUUID()) {
  const response = await authorizedFetch("/urls/", {
    method: "POST",
    headers: { "Content-Type": "application/json", "Idempotency-Key": idempotencyKey },
    body: JSON.stringify({ original_url: originalUrl }),
  });
  if (!response.ok) {
    const { error } = await response.json(); // { error: { code, message, details } }
    const requestId = response.headers.get("X-Request-ID"); // readable thanks to "expose"
    throw new Error(`${error.message} (request ${requestId})`);
  }
  return response.json(); // { short_code, short_url, original_url, ... }
}
```

In a component:

```jsx
function ShortenForm() {
  const [url, setUrl] = React.useState("");
  const [result, setResult] = React.useState(null);

  async function onSubmit(event) {
    event.preventDefault();
    try {
      setResult(await createShortUrl(url));
    } catch (error) {
      alert(error.message);
    }
  }

  return (
    <form onSubmit={onSubmit}>
      <input value={url} onChange={(e) => setUrl(e.target.value)} placeholder="https://..." />
      <button>Shorten</button>
      {result && <a href={result.short_url}>{result.short_url}</a>}
    </form>
  );
}
```

Notes:

- No `credentials: "include"` anywhere: we don't use cookies.
- If two calls get a `401` at the same moment, both try to refresh, and the second
  refresh fails because a refresh token works only once. A production client
  shares one refresh promise between calls.
- Short links (`GET /{short_code}/`) are opened as normal links (`<a href>`), not with
  `fetch`: they answer with a `302` redirect to another site.

## 5. Troubleshooting

| What you see | Likely cause |
|---|---|
| "No 'Access-Control-Allow-Origin' header" | Your page's origin is not in `CORS_ALLOWED_ORIGINS` (check the port, and `http` vs `https`) |
| Preflight fails with `400` | The method or a request header is not allowed (we allow `GET, POST, PUT, DELETE` and `Authorization, Content-Type, X-Request-ID, Idempotency-Key`) |
| `response.headers.get("X-Request-ID")` is `null` | The response came from somewhere else (a proxy or the browser cache) |
| It works in curl/Postman but not in the browser | That is CORS: only browsers check it |
