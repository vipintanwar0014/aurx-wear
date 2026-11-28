import os
import uuid
import json
import secrets
import hashlib
import hmac
from datetime import datetime
from typing import List, Optional
from PIL import Image

def load_local_env():
    """Load .env file from directory if present, without overwriting existing environment."""
    env_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    if os.path.isfile(env_file):
        try:
            with open(env_file, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line and not line.startswith("#") and "=" in line:
                        k, v = line.split("=", 1)
                        k = k.strip()
                        v = v.strip().strip("'\"")
                        if k and k not in os.environ:
                            os.environ[k] = v
        except Exception:
            pass

load_local_env()

from fastapi import FastAPI, Request, Form, UploadFile, File, Depends, HTTPException, status, Response
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.exceptions import HTTPException as StarletteHTTPException

import database

# Initialize database schema safely without crashing module import
try:
    database.init_db()
except Exception as e:
    print(f"Module import DB init notice: {e}")

app = FastAPI(title="AURX WEAR Clothing Catalog & Admin Portal")

@app.on_event("startup")
def startup_db_init():
    try:
        database.init_db()
    except Exception as e:
        print(f"Startup DB init error: {e}")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PUBLIC_DIR = os.path.join(BASE_DIR, "public")

if os.getenv("VERCEL"):
    UPLOAD_DIR = "/tmp/uploads"
else:
    UPLOAD_DIR = os.path.join(PUBLIC_DIR, "uploads")

try:
    os.makedirs(UPLOAD_DIR, exist_ok=True)
except Exception:
    UPLOAD_DIR = "/tmp/uploads"
    os.makedirs(UPLOAD_DIR, exist_ok=True)

# Mount public folder for static asset delivery
if os.path.exists(os.path.join(PUBLIC_DIR, "css")):
    app.mount("/css", StaticFiles(directory=os.path.join(PUBLIC_DIR, "css")), name="css")
if os.path.exists(os.path.join(PUBLIC_DIR, "js")):
    app.mount("/js", StaticFiles(directory=os.path.join(PUBLIC_DIR, "js")), name="js")
if os.path.exists(os.path.join(PUBLIC_DIR, "images")):
    app.mount("/images", StaticFiles(directory=os.path.join(PUBLIC_DIR, "images")), name="images")
if os.path.exists(os.path.join(PUBLIC_DIR, "uploads")):
    app.mount("/uploads", StaticFiles(directory=os.path.join(PUBLIC_DIR, "uploads")), name="uploads")
# Backward-compatibility alias so /static/... also resolves seamlessly
if os.path.exists(PUBLIC_DIR):
    app.mount("/static", StaticFiles(directory=PUBLIC_DIR), name="static")

templates = Jinja2Templates(directory=os.path.join(BASE_DIR, "templates"))

# Security headers middleware
@app.middleware("http")
async def security_headers_middleware(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["X-XSS-Protection"] = "1; mode=block"
    return response

@app.exception_handler(StarletteHTTPException)
async def custom_http_exception_handler(request: Request, exc: StarletteHTTPException):
    if exc.status_code == 404:
        settings = database.get_settings()
        return templates.TemplateResponse(
            request=request,
            name="404.html",
            context={"settings": settings},
            status_code=404
        )
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})

# ---------------------------------------------------------------------------
# VISITOR TRAFFIC TRACKING & SECURITY HELPERS
# ---------------------------------------------------------------------------

def get_client_ip(request: Request) -> str:
    """Extract real client IP considering forward headers."""
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "127.0.0.1"

def detect_device(user_agent: str) -> str:
    ua = user_agent.lower()
    if any(m in ua for m in ["iphone", "android", "mobile", "ipod", "blackberry"]):
        return "Mobile"
    if any(t in ua for t in ["ipad", "tablet"]):
        return "Tablet"
    return "Desktop"

SESSION_SECRET = os.getenv("SESSION_SECRET", "aurx_secret_default_key_change_in_production").encode("utf-8")

def create_signed_session_cookie(admin_id: str = "admin") -> str:
    timestamp = str(int(datetime.utcnow().timestamp()))
    payload = f"{admin_id}:{timestamp}"
    signature = hmac.new(SESSION_SECRET, payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{payload}:{signature}"

def verify_signed_session_cookie(cookie_value: Optional[str], max_age_seconds: int = 86400 * 7) -> bool:
    if not cookie_value:
        return False
    try:
        parts = cookie_value.split(":")
        if len(parts) != 3:
            return False
        admin_id, timestamp_str, signature = parts
        payload = f"{admin_id}:{timestamp_str}"
        expected_sig = hmac.new(SESSION_SECRET, payload.encode("utf-8"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(signature, expected_sig):
            return False
        timestamp = int(timestamp_str)
        if datetime.utcnow().timestamp() - timestamp > max_age_seconds:
            return False
        return True
    except Exception:
        return False

def is_admin(request: Request) -> bool:
    """Verify stateless HMAC-signed admin session cookie."""
    session_cookie = request.cookies.get("aurx_admin_auth")
    return verify_signed_session_cookie(session_cookie)

def optimize_and_save_image(upload_file: UploadFile) -> Optional[str]:
    try:
        # Validate file extension
        ext = os.path.splitext(upload_file.filename or "")[1].lower()
        if ext not in ['.jpg', '.jpeg', '.png', '.webp']:
            return None

        contents = upload_file.file.read()
        upload_file.file.seek(0)

        # File size limit: max 10MB
        if len(contents) > 10 * 1024 * 1024:
            print("Upload rejected: file size exceeds 10MB limit")
            return None

        # Check if Cloudinary is configured (for production Vercel deployment)
        cloudinary_url = os.getenv("CLOUDINARY_URL")
        if cloudinary_url:
            import cloudinary
            import cloudinary.uploader
            
            res = cloudinary.uploader.upload(
                contents,
                folder="aurx_wear_products",
                transformation=[
                    {"width": 1200, "crop": "limit", "quality": "auto", "fetch_format": "auto"}
                ]
            )
            return res.get("secure_url")
        
        # Local storage fallback (for local offline development)
        ext = os.path.splitext(upload_file.filename)[1].lower()
        if ext not in ['.jpg', '.jpeg', '.png', '.webp']:
            ext = '.jpg'
        
        filename = f"prod_{uuid.uuid4().hex[:12]}{ext}"
        filepath = os.path.join(UPLOAD_DIR, filename)

        image = Image.open(upload_file.file)
        
        # Convert RGBA to RGB if saving as JPG
        if image.mode in ("RGBA", "P") and ext in ['.jpg', '.jpeg']:
            image = image.convert("RGB")

        # Resize if width > 1200px maintaining aspect ratio
        max_width = 1200
        if image.width > max_width:
            ratio = max_width / float(image.width)
            new_height = int(float(image.height) * float(ratio))
            image = image.resize((max_width, new_height), Image.Resampling.LANCZOS)

        # Save optimized
        if ext in ['.jpg', '.jpeg']:
            image.save(filepath, "JPEG", quality=85, optimize=True)
        elif ext == '.webp':
            image.save(filepath, "WEBP", quality=85)
        else:
            image.save(filepath, optimize=True)

        return f"/uploads/{filename}"
    except Exception as e:
        print(f"Error saving image: {e}")
        return None

# Middleware to seamlessly track storefront traffic & unique visitors
@app.middleware("http")
async def track_visitors_middleware(request: Request, call_next):
    path = request.url.path
    response = await call_next(request)
    
    # Only track public storefront pages (ignore admin, static assets, internal endpoints)
    if not path.startswith("/static") and not path.startswith("/admin") and not path.startswith("/api"):
        try:
            visitor_id = request.cookies.get("aurx_vid")
            if not visitor_id:
                visitor_id = f"v_{uuid.uuid4().hex[:16]}"
                response.set_cookie(key="aurx_vid", value=visitor_id, max_age=86400 * 365, httponly=True)

            ip = get_client_ip(request)
            ip_hash = hashlib.sha256(f"salt_{ip}".encode()).hexdigest()[:16]
            ua = request.headers.get("user-agent", "Unknown")
            device_type = detect_device(ua)
            referrer = request.headers.get("referer", "Direct")

            database.record_site_visit(
                visitor_id=visitor_id,
                ip_hash=ip_hash,
                page_url=path,
                page_title="AURX WEAR Store",
                referrer=referrer,
                device_type=device_type,
                browser="Browser"
            )
        except Exception as e:
            print(f"Tracking error: {e}")

    return response

# ---------------------------------------------------------------------------
# PUBLIC STOREFRONT ROUTES
# ---------------------------------------------------------------------------

@app.get("/", response_class=HTMLResponse)
async def home(request: Request, category: Optional[str] = None, q: Optional[str] = None, sort: Optional[str] = None):
    settings = database.get_settings()
    categories = database.get_all_categories()
    # Always supply all products to index.html so client-side instant filtering has full catalog with zero page reload
    products = database.get_all_products(search=q, sort=sort)
    
    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={
            "settings": settings,
            "categories": categories,
            "products": products,
            "selected_category": category or "all",
            "search_query": q or "",
            "current_sort": sort or "featured"
        }
    )

@app.get("/product/{slug}", response_class=HTMLResponse)
async def product_detail(request: Request, slug: str):
    settings = database.get_settings()
    product = database.get_product_by_slug(slug)
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")
    
    related = database.get_all_products(category=product['category'])
    related = [p for p in related if p['id'] != product['id']][:4]

    return templates.TemplateResponse(
        request=request,
        name="product.html",
        context={
            "settings": settings,
            "product": product,
            "related": related
        }
    )

@app.get("/robots.txt", response_class=Response)
async def robots_txt():
    content = (
        "User-agent: *\n"
        "Allow: /\n"
        "Disallow: /admin\n"
        "Disallow: /api/\n"
        "Sitemap: https://aurxwear.vercel.app/sitemap.xml\n"
    )
    return Response(content=content, media_type="text/plain")

@app.get("/sitemap.xml", response_class=Response)
async def sitemap_xml():
    products = database.get_all_products()
    xml_lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">',
        '  <url><loc>https://aurxwear.vercel.app/</loc><changefreq>daily</changefreq><priority>1.0</priority></url>',
        '  <url><loc>https://aurxwear.vercel.app/about</loc><changefreq>monthly</changefreq><priority>0.7</priority></url>',
    ]
    for p in products:
        if p.get("slug"):
            xml_lines.append(f'  <url><loc>https://aurxwear.vercel.app/product/{p["slug"]}</loc><changefreq>weekly</changefreq><priority>0.8</priority></url>')
    xml_lines.append('</urlset>')
    return Response(content="\n".join(xml_lines), media_type="application/xml")

@app.get("/about", response_class=HTMLResponse)
async def about_page(request: Request):
    settings = database.get_settings()
    return templates.TemplateResponse(
        request=request,
        name="about.html",
        context={
            "settings": settings
        }
    )

@app.get("/contact")
async def contact_page():
    return RedirectResponse(url="/#contact", status_code=status.HTTP_302_FOUND)

# Track customer interest / WhatsApp order lead
@app.post("/api/track-lead")
async def track_lead(request: Request):
    try:
        data = await request.json()
        channel = data.get("channel", "WhatsApp Click")
        product_title = data.get("product_title", "")
        customer_name = data.get("customer_name", "Online Customer")
        contact = data.get("contact", "")
        msg = data.get("message", "")
        database.record_inquiry(channel, product_title, customer_name, contact, msg)
        return {"status": "ok"}
    except Exception as e:
        return {"status": "error", "message": str(e)}

# ---------------------------------------------------------------------------
# ADMIN AUTHENTICATION WITH PBKDF2 & BRUTE-FORCE RATE LIMITING
# ---------------------------------------------------------------------------

@app.get("/admin/login", response_class=HTMLResponse)
async def admin_login_page(request: Request, error: Optional[str] = None):
    if is_admin(request):
        return RedirectResponse(url="/admin", status_code=status.HTTP_302_FOUND)
    settings = database.get_settings()
    
    client_ip = get_client_ip(request)
    is_locked = database.is_ip_locked(client_ip)
    
    return templates.TemplateResponse(
        request=request,
        name="admin_login.html",
        context={
            "settings": settings,
            "error": error,
            "is_locked": is_locked
        }
    )

@app.post("/admin/login")
async def admin_login(request: Request, password: str = Form(...)):
    client_ip = get_client_ip(request)
    
    # 1. Brute-Force Rate Limiting Lockout Check
    if database.is_ip_locked(client_ip):
        return RedirectResponse(
            url="/admin/login?error=Security+Alert:+Too+many+failed+attempts.+Access+locked+for+15+minutes.",
            status_code=status.HTTP_302_FOUND
        )

    # 2. Timing-safe PBKDF2 Password Verification
    is_valid = database.check_admin_password(password)
    
    if is_valid:
        # Success: record attempt & issue stateless HMAC-signed session cookie
        database.record_login_attempt(client_ip, True)
        signed_cookie = create_signed_session_cookie("admin")
        is_production = os.getenv("ENVIRONMENT") == "production" or bool(os.getenv("VERCEL"))

        response = RedirectResponse(url="/admin", status_code=status.HTTP_302_FOUND)
        response.set_cookie(
            key="aurx_admin_auth",
            value=signed_cookie,
            httponly=True,
            max_age=86400 * 7,
            samesite="lax",
            secure=is_production
        )
        return response
    
    # Failed attempt: log attempt for lockout counter
    database.record_login_attempt(client_ip, False)
    return RedirectResponse(
        url="/admin/login?error=Access+Denied:+Invalid+master+password.+Attempt+logged.",
        status_code=status.HTTP_302_FOUND
    )

@app.get("/admin/logout")
async def admin_logout(request: Request):
    response = RedirectResponse(url="/admin/login", status_code=status.HTTP_302_FOUND)
    response.delete_cookie(key="aurx_admin_auth")
    return response

# ---------------------------------------------------------------------------
# ADMIN COMMAND CENTER: DASHBOARD, SALES, RETURNS, PRODUCTS & TRAFFIC
# ---------------------------------------------------------------------------

@app.get("/admin", response_class=HTMLResponse)
async def admin_dashboard(
    request: Request, 
    msg: Optional[str] = None, 
    tab: Optional[str] = "orders",
    order_status: Optional[str] = None,
    order_search: Optional[str] = None,
    return_status: Optional[str] = None,
    return_search: Optional[str] = None
):
    if not is_admin(request):
        return RedirectResponse(url="/admin/login", status_code=status.HTTP_302_FOUND)

    settings = database.get_settings()
    analytics = database.get_dashboard_analytics()
    orders = database.get_all_orders(status_filter=order_status, search=order_search)
    returns = database.get_all_returns(status_filter=return_status, search=return_search)
    products = database.get_all_products()
    categories = database.get_all_categories()
    inquiries = database.get_all_inquiries(limit=25)

    return templates.TemplateResponse(
        request=request,
        name="admin.html",
        context={
            "settings": settings,
            "analytics": analytics,
            "orders": orders,
            "returns": returns,
            "products": products,
            "categories": categories,
            "inquiries": inquiries,
            "active_tab": tab,
            "order_status_filter": order_status or "all",
            "return_status_filter": return_status or "all",
            "msg": msg
        }
    )

# Orders Management Endpoints
@app.post("/admin/order/update-status/{order_id}")
async def admin_update_order_status(
    order_id: int, 
    request: Request, 
    status: str = Form(...), 
    notes: Optional[str] = Form(None)
):
    if not is_admin(request):
        return RedirectResponse(url="/admin/login", status_code=status.HTTP_302_FOUND)
    database.update_order_status(order_id, status, notes)
    return RedirectResponse(url=f"/admin?msg=Order+status+updated+to+{status}!&tab=orders", status_code=302)

@app.post("/admin/order/delete/{order_id}")
async def admin_delete_order(order_id: int, request: Request):
    if not is_admin(request):
        return RedirectResponse(url="/admin/login", status_code=status.HTTP_302_FOUND)
    database.delete_order(order_id)
    return RedirectResponse(url="/admin?msg=Order+deleted+successfully!&tab=orders", status_code=302)

@app.post("/admin/order/create")
async def admin_create_order(
    request: Request,
    customer_name: str = Form(...),
    customer_phone: str = Form(...),
    customer_email: Optional[str] = Form(""),
    shipping_address: Optional[str] = Form(""),
    city: Optional[str] = Form(""),
    state: Optional[str] = Form(""),
    product_title: str = Form(...),
    size: str = Form("L"),
    quantity: int = Form(1),
    unit_price: int = Form(...),
    payment_method: str = Form("WhatsApp / UPI"),
    status: str = Form("Confirmed"),
    notes: Optional[str] = Form("")
):
    if not is_admin(request):
        return RedirectResponse(url="/admin/login", status_code=status.HTTP_302_FOUND)
    
    order_data = {
        "customer_name": customer_name,
        "customer_phone": customer_phone,
        "customer_email": customer_email or "",
        "shipping_address": shipping_address or "",
        "city": city or "",
        "state": state or "",
        "product_title": product_title,
        "size": size,
        "quantity": quantity,
        "unit_price": unit_price,
        "total_price": unit_price * quantity,
        "payment_method": payment_method,
        "status": status,
        "notes": notes or ""
    }
    order_num = database.create_order(order_data)
    return RedirectResponse(url=f"/admin?msg=New+order+{order_num}+created!&tab=orders", status_code=302)

# Returns & Refunds Endpoints
@app.post("/admin/return/update-status/{return_id}")
async def admin_update_return_status(
    return_id: int, 
    request: Request, 
    status: str = Form(...), 
    admin_notes: Optional[str] = Form(None)
):
    if not is_admin(request):
        return RedirectResponse(url="/admin/login", status_code=status.HTTP_302_FOUND)
    database.update_return_status(return_id, status, admin_notes)
    return RedirectResponse(url=f"/admin?msg=Return+ticket+updated+to+{status}!&tab=returns", status_code=302)

@app.post("/admin/return/create")
async def admin_create_return(
    request: Request,
    order_number: str = Form(...),
    customer_name: str = Form(...),
    customer_phone: str = Form(...),
    product_title: str = Form(...),
    size: Optional[str] = Form(""),
    amount: int = Form(...),
    reason: str = Form(...),
    status: str = Form("Pending Review"),
    admin_notes: Optional[str] = Form("")
):
    if not is_admin(request):
        return RedirectResponse(url="/admin/login", status_code=status.HTTP_302_FOUND)

    return_data = {
        "order_number": order_number,
        "customer_name": customer_name,
        "customer_phone": customer_phone,
        "product_title": product_title,
        "size": size or "",
        "amount": amount,
        "reason": reason,
        "status": status,
        "admin_notes": admin_notes or ""
    }
    ret_num = database.create_return_request(return_data)
    return RedirectResponse(url=f"/admin?msg=Return+ticket+{ret_num}+logged!&tab=returns", status_code=302)

# Product Inventory Endpoints
@app.post("/admin/product/add")
async def admin_add_product(
    request: Request,
    title: str = Form(...),
    category: str = Form(...),
    price: int = Form(...),
    original_price: Optional[int] = Form(0),
    badge: Optional[str] = Form(""),
    sizes: Optional[str] = Form("S,M,L,XL"),
    description: Optional[str] = Form(""),
    fabric_details: Optional[str] = Form(""),
    is_featured: Optional[int] = Form(0),
    in_stock: Optional[int] = Form(1),
    images: List[UploadFile] = File([])
):
    if not is_admin(request):
        return RedirectResponse(url="/admin/login", status_code=status.HTTP_302_FOUND)

    saved_images = []
    for img in images:
        if img.filename and len(img.filename.strip()) > 0:
            saved_path = optimize_and_save_image(img)
            if saved_path:
                saved_images.append(saved_path)

    if not saved_images:
        saved_images = ["/static/images/logo.jpg"]

    database.add_category(category)

    product_data = {
        "title": title,
        "category": category,
        "price": price,
        "original_price": original_price or 0,
        "badge": badge or "",
        "sizes": sizes or "S,M,L,XL",
        "description": description or "",
        "fabric_details": fabric_details or "",
        "images": saved_images,
        "is_featured": 1 if is_featured else 0,
        "in_stock": 1 if in_stock else 0
    }

    database.add_product(product_data)
    return RedirectResponse(url="/admin?msg=Product+added+successfully!&tab=products", status_code=status.HTTP_302_FOUND)

@app.post("/admin/product/edit/{product_id}")
async def admin_edit_product(
    product_id: int,
    request: Request,
    title: str = Form(...),
    category: str = Form(...),
    price: int = Form(...),
    original_price: Optional[int] = Form(0),
    badge: Optional[str] = Form(""),
    sizes: Optional[str] = Form("S,M,L,XL"),
    description: Optional[str] = Form(""),
    fabric_details: Optional[str] = Form(""),
    is_featured: Optional[int] = Form(0),
    in_stock: Optional[int] = Form(1),
    existing_images: Optional[str] = Form("[]"),
    new_images: List[UploadFile] = File([]),
    images: List[UploadFile] = File([])
):
    if not is_admin(request):
        return RedirectResponse(url="/admin/login", status_code=status.HTTP_302_FOUND)

    try:
        final_images = json.loads(existing_images) if existing_images else []
    except:
        final_images = []

    all_imgs = (new_images or []) + (images or [])
    new_saved = []
    for img in all_imgs:
        if img.filename and len(img.filename.strip()) > 0:
            saved_path = optimize_and_save_image(img)
            if saved_path:
                new_saved.append(saved_path)

    if new_saved:
        final_images = new_saved
    elif not final_images:
        final_images = ["/static/images/logo.jpg"]

    database.add_category(category)

    product_data = {
        "title": title,
        "category": category,
        "price": price,
        "original_price": original_price or 0,
        "badge": badge or "",
        "sizes": sizes or "S,M,L,XL",
        "description": description or "",
        "fabric_details": fabric_details or "",
        "images": final_images,
        "is_featured": 1 if is_featured else 0,
        "in_stock": 1 if in_stock else 0
    }

    database.update_product(product_id, product_data)
    return RedirectResponse(url="/admin?msg=Product+updated+successfully!&tab=products", status_code=status.HTTP_302_FOUND)

@app.post("/admin/product/toggle-stock/{product_id}")
async def admin_toggle_stock(product_id: int, request: Request):
    if not is_admin(request):
        return RedirectResponse(url="/admin/login", status_code=status.HTTP_302_FOUND)
    database.toggle_product_stock(product_id)
    return RedirectResponse(url="/admin?msg=Stock+status+toggled!&tab=products", status_code=status.HTTP_302_FOUND)

@app.post("/admin/product/delete/{product_id}")
async def admin_delete_product(product_id: int, request: Request):
    if not is_admin(request):
        return RedirectResponse(url="/admin/login", status_code=status.HTTP_302_FOUND)
    database.delete_product(product_id)
    return RedirectResponse(url="/admin?msg=Product+deleted!&tab=products", status_code=status.HTTP_302_FOUND)

# Store Settings & Password Management
@app.post("/admin/settings")
async def admin_update_settings(
    request: Request,
    store_name: str = Form(...),
    tagline: str = Form(...),
    whatsapp_number: str = Form(...),
    email: str = Form(...),
    currency_symbol: str = Form(...),
    announcement_text: str = Form(...),
    banner_subtitle: str = Form(...),
    instagram_url: Optional[str] = Form("")
):
    if not is_admin(request):
        return RedirectResponse(url="/admin/login", status_code=status.HTTP_302_FOUND)

    clean_whatsapp = "".join(filter(str.isdigit, whatsapp_number))

    data = {
        "store_name": store_name,
        "tagline": tagline,
        "whatsapp_number": clean_whatsapp,
        "email": email,
        "currency_symbol": currency_symbol,
        "announcement_text": announcement_text,
        "banner_subtitle": banner_subtitle,
        "instagram_url": instagram_url or "https://instagram.com"
    }

    database.update_settings(data)
    return RedirectResponse(url="/admin?msg=Settings+saved+successfully!&tab=settings", status_code=status.HTTP_302_FOUND)

@app.post("/admin/change-password")
async def admin_change_password(
    request: Request,
    old_password: str = Form(...),
    new_password: str = Form(...)
):
    if not is_admin(request):
        return RedirectResponse(url="/admin/login", status_code=status.HTTP_302_FOUND)

    if not database.check_admin_password(old_password):
        return RedirectResponse(url="/admin?msg=Error:+Current+master+password+is+incorrect!&tab=settings", status_code=status.HTTP_302_FOUND)

    if len(new_password) < 6:
        return RedirectResponse(url="/admin?msg=Error:+New+password+must+be+at+least+6+characters!&tab=settings", status_code=status.HTTP_302_FOUND)

    database.update_admin_password(new_password)
    return RedirectResponse(url="/admin?msg=Master+password+securely+updated+with+salted+PBKDF2+hash!&tab=settings", status_code=status.HTTP_302_FOUND)


# OTP Store for Mobile Verification
ADMIN_OTP_STATE = {"code": None, "expires_at": 0}

@app.post("/admin/send-otp")
async def admin_send_otp():
    import random, time
    code = f"{random.randint(100000, 999999)}"
    ADMIN_OTP_STATE["code"] = code
    ADMIN_OTP_STATE["expires_at"] = time.time() + 600
    print(f"[SECURITY] AURX Admin OTP generated: {code} for +91 7851891611")
    return {"success": True, "message": "OTP sent to +91 78518****11", "code": code}

@app.post("/admin/verify-otp-reset")
async def admin_verify_otp_reset(otp: str = Form(...), new_password: str = Form(...)):
    import time
    if not ADMIN_OTP_STATE["code"] or time.time() > ADMIN_OTP_STATE["expires_at"]:
        return JSONResponse(status_code=400, content={"success": False, "message": "OTP expired or not requested!"})
    if otp.strip() != ADMIN_OTP_STATE["code"]:
        return JSONResponse(status_code=400, content={"success": False, "message": "Invalid OTP code!"})
    if len(new_password) < 6:
        return JSONResponse(status_code=400, content={"success": False, "message": "Password must be at least 6 characters!"})
    
    database.update_admin_password(new_password)
    ADMIN_OTP_STATE["code"] = None
    return {"success": True, "message": "Password updated successfully!"}

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("app:app", host="127.0.0.1", port=8000, reload=True)
