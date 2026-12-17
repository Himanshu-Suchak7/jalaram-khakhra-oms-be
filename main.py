from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse
from starlette.middleware.cors import CORSMiddleware

from routers import auth, users, customers, business, products, orders, inventory, dashboard, profit, sales, whatsapp, catalogue, admin_tenants
from settings import settings, DEVELOPMENT
from utils.ttl_cache import clear_all_caches

app = FastAPI()

app.include_router(auth.router)
app.include_router(users.router)
app.include_router(customers.router)
app.include_router(business.router)
app.include_router(products.router)
app.include_router(orders.router)
app.include_router(inventory.router)
app.include_router(dashboard.router)
app.include_router(profit.router)
app.include_router(sales.router)
app.include_router(whatsapp.router)
app.include_router(catalogue.router)
app.include_router(admin_tenants.router)

# Local file storage is served by the API only in development (production uses Supabase URLs).
if settings.APP_ENV == DEVELOPMENT:
    from routers import local_files

    app.include_router(local_files.router)


@app.get("/")
def greet():
    return {
        "message": "Welcome to Multi-Tenant Order Management System API",
    }


@app.get("/favicon.ico", include_in_schema=False)
async def favicon():
    return Response(status_code=204)


MAINTENANCE_MESSAGE = "The app is being updated. Please try again in a few minutes."


@app.middleware("http")
async def maintenance_freeze(request: Request, call_next):
    # Registered before CORS so CORS wraps it: the browser can read the 503 and its message.
    if settings.MAINTENANCE_MODE and request.method != "OPTIONS" and request.url.path != "/":
        return JSONResponse({"detail": MAINTENANCE_MESSAGE}, status_code=503, headers={"Retry-After": "300"})
    return await call_next(request)


_extra_origins = [
    o.strip().rstrip("/")
    for o in (settings.CORS_ORIGINS or "").split(",")
    if o.strip()
]
_frontend_origin = (settings.FRONTEND_BASE_URL or "").strip().rstrip("/")
if _frontend_origin and _frontend_origin not in _extra_origins:
    _extra_origins.append(_frontend_origin)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:3000",
        "http://127.0.0.1:3000",
        "http://admin.localhost:3000",
        "https://jalaram-khakhra-oms-fe.vercel.app",
        *_extra_origins,
    ],
    # Local Wi-Fi phones, *.localhost:3000, and *.vercel.app (including admin.*.vercel.app)
    allow_origin_regex=(
        r"^(http://(192\.168\.\d{1,3}\.\d{1,3}|10\.\d{1,3}\.\d{1,3}\.\d{1,3}|([a-z0-9-]+\.)?localhost):3000"
        r"|https://([a-z0-9-]+\.)+vercel\.app)$"
    ),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

@app.middleware("http")
async def invalidate_read_caches_on_write(request: Request, call_next):
    # Reads (products, inventory, dashboard) are cached for a few seconds.
    # After any successful write, drop those caches so the UI shows fresh numbers immediately.
    response = await call_next(request)
    if request.method in ("POST", "PATCH", "PUT", "DELETE") and response.status_code < 400:
        clear_all_caches()
    return response


@app.middleware("http")
async def enforce_canonical_host(request: Request, call_next):
    canonical_host = settings.CANONICAL_HOST
    # Avoid redirecting CORS preflight or browser XHR/fetch requests.
    # Redirects on preflight are blocked by browsers.
    if canonical_host and request.method != "OPTIONS" and "origin" not in request.headers:
        req_host = request.url.hostname
        if req_host and req_host != canonical_host:
            port = settings.CANONICAL_PORT or request.url.port
            scheme = settings.CANONICAL_SCHEME or request.url.scheme
            netloc = f"{canonical_host}:{port}" if port else canonical_host
            target = request.url.replace(scheme=scheme, netloc=netloc)
            return RedirectResponse(url=str(target), status_code=307)
    return await call_next(request)
