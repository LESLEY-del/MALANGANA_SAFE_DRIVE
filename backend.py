import os, re, math, time, base64, secrets, threading, hashlib, hmac, urllib.parse, html as htmllib
import bcrypt, resend
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from flask import Flask, request, jsonify, g, render_template, abort
from flask_cors import CORS
from supabase import create_client, Client, ClientOptions
from httpx import Timeout
from dotenv import load_dotenv
from auth import issue_token, require_auth, require_role

load_dotenv()
try:
    from waitress import serve
except ImportError:
    print("Install waitress: pip install waitress"); raise SystemExit(1)

app = Flask(__name__)
app.config['MAX_CONTENT_LENGTH'] = 10 * 1024 * 1024
SA_TIMEZONE = ZoneInfo("Africa/Johannesburg")

ALLOWED_ORIGINS = ["http://localhost:8000", "http://127.0.0.1:8000"] + \
    [o for o in os.getenv("EXTRA_ORIGINS", "").split(",") if o]
CORS(app, resources={r"/api/*": {"origins": ALLOWED_ORIGINS}})

SUPABASE_URL = os.getenv("SUPABASE_URL")
SUPABASE_KEY = os.getenv("SUPABASE_SERVICE_KEY")
resend.api_key = os.environ.get("RESEND_API_KEY")
MAIL_FROM = os.getenv("MAIL_FROM", "Safe Drive <noreply@yourdomain.com>")
BUCKET = "profile pictures"
PLANS = {'card': 30, 'card_tracker': 50}       # rand per child per month (card_tracker = card + tracker together)
PLAN_DAYS = 30
FAMILY_TRACKER_PRICE = int(os.getenv('FAMILY_TRACKER_PRICE', '50'))
PLAN_NAMES = {'card': 'Student card', 'card_tracker': 'Student card + tracker'}
CARD_SECRET = os.getenv('CARD_SECRET') or hashlib.sha256((SUPABASE_KEY or 'x').encode()).hexdigest()   # signs the live phone card
thread_local = threading.local()

def get_db() -> Client:
    if not hasattr(thread_local, "sb"):
        opts = ClientOptions(postgrest_client_timeout=Timeout(30.0, connect=30.0, read=60.0, write=30.0), schema="public")
        thread_local.sb = create_client(SUPABASE_URL, SUPABASE_KEY, options=opts)
    return thread_local.sb

# ---------------- helpers ----------------
def current_sa_time():
    return datetime.now(SA_TIMEZONE).replace(microsecond=0).isoformat(timespec="seconds")

def _expiry(minutes=15):
    return (datetime.now(SA_TIMEZONE) + timedelta(minutes=minutes)).isoformat()

def _is_expired(s):
    if not s: return False
    try: return datetime.fromisoformat(s) < datetime.now(SA_TIMEZONE)
    except Exception: return False

def _h(s): return htmllib.escape(str(s or ''))

def _clean(q):  # safe for PostgREST .or_() filters
    return re.sub(r'[^\w\s\-\.]', '', q or '').strip()[:60]

def _name_key(s): return re.sub(r'\s+', ' ', (s or '').strip().lower())

_attempts = {}
def _too_many(key, limit=5, window=900):
    now = time.time()
    lst = [t for t in _attempts.get(key, []) if now - t < window]
    if len(lst) >= limit:
        _attempts[key] = lst; return True
    lst.append(now); _attempts[key] = lst; return False

def _haversine(a, b, c, d):
    R = 6371000; p1, p2 = math.radians(a), math.radians(c)
    x = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(d - b) / 2) ** 2
    return 2 * R * math.asin(math.sqrt(x))

def _upload_bytes(data, name, ctype="image/jpeg"):
    get_db().storage.from_(BUCKET).upload(path=name, file=data, file_options={"content-type": ctype})
    return get_db().storage.from_(BUCKET).get_public_url(name)

def _upload_data_url(data_url, prefix):
    if not data_url: return None
    raw = data_url.split(',', 1)[1] if ',' in data_url else data_url
    return _upload_bytes(base64.b64decode(raw), f"{prefix}_{int(time.time())}_{secrets.token_hex(4)}.jpg")

def _img_ext(f):
    return {'image/jpeg': 'jpg', 'image/jpg': 'jpg', 'image/png': 'png', 'image/webp': 'webp', 'image/gif': 'gif'}.get((f.content_type or '').lower())

def _remove_file(url):
    if url and 'supabase.co' in url:
        try: get_db().storage.from_(BUCKET).remove([url.split('/')[-1]])
        except Exception as e: print("cleanup:", e)

# ---------------- email ----------------
def generate_email_wrapper(content, subtitle="Security Notification"):
    return f"""
    <div style="background:#010409;padding:40px 16px;font-family:Segoe UI,Roboto,Arial,sans-serif">
      <div style="max-width:620px;margin:auto;background:#0d1117;border-radius:18px;overflow:hidden;border:1px solid #30363d">
        <div style="background:#020218;padding:34px;text-align:center;border-bottom:3px solid #10b981">
          <h1 style="margin:0;color:#fff;font-size:28px;letter-spacing:5px">SAFE <span style="color:#10b981">DRIVE</span></h1>
          <p style="margin:8px 0 0;color:#10b981;font-size:11px;letter-spacing:3px">{_h(subtitle)}</p></div>
        <div style="padding:36px;color:#c9d1d9;line-height:1.7;font-size:16px">{content}
          <p style="margin-top:36px;padding-top:18px;border-top:1px solid #30363d;font-size:12px;color:#8b949e">
          Automated message from Safe Drive. Questions: safedrive@gmail.com</p></div>
        <div style="background:#161b22;padding:18px;text-align:center;color:#8b949e;font-size:12px">© 2026 SAFE DRIVE</div>
      </div></div>"""

def send_mail(to_email, subject, body_content, subtitle="Security Notification"):
    if not to_email: return False
    try:
        resend.Emails.send({"from": MAIL_FROM, "to": [to_email], "subject": subject,
                            "html": generate_email_wrapper(body_content, subtitle)})
        return True
    except Exception as e:
        print("[EMAIL FAIL]", e); return False

def notify_parent(parent_u, subject, text_html, photo_url=None):
    try:
        r = get_db().table("users").select("email").eq("username", parent_u).execute()
        if not r.data: return
        img = f'<p><img src="{_h(photo_url)}" style="max-width:100%;border-radius:12px"></p>' if photo_url else ''
        threading.Thread(target=send_mail, args=(r.data[0]['email'], subject, f"<p style='font-size:18px'>{text_html}</p>{img}", "Child Alert")).start()
    except Exception as e: print("notify_parent:", e)

def send_whatsapp(group_id, text):
    # TODO: connect WhatsApp Cloud API / Twilio. Needs a business number + approved template.
    print("[WHATSAPP STUB]", group_id, text)

# ---------------- pages ----------------
PAGES = {'index', 'login', 'signup', 'terms', 'privacy', 'reset_password',
         'parent_dashboard', 'station_dashboard', 'admin_dashboard', 'print_kiosk'}

@app.route('/')
def home(): return render_template('index.html')

@app.route('/<page>.html')
@app.route('/<page>')
def pages(page):
    if page not in PAGES: abort(404)
    return render_template(f'{page}.html')

# ---------------- availability ----------------
@app.route('/api/check_availability', methods=['POST', 'OPTIONS'])
def check_availability():
    if request.method == 'OPTIONS': return jsonify({'status': 'ok'}), 200
    try:
        u = (request.json or {}).get('username', '').strip().lower()
        taken = False
        if u:
            taken = bool(get_db().table("users").select("username").eq("username", u).execute().data) or \
                    bool(get_db().table("admins").select("username").eq("username", u).execute().data)
        return jsonify({'status': 'success', 'username_taken': taken})
    except Exception as e:
        return jsonify({'status': 'error', 'message': str(e)}), 500

# ---------------- login ----------------
@app.route('/api/login', methods=['POST', 'OPTIONS'])
def login():
    if request.method == 'OPTIONS': return jsonify({'status': 'ok'}), 200
    try:
        d = request.json or {}
        u = d.get('username', '').lower().strip(); p = d.get('password', '')
        if _too_many('l:' + u, limit=10):
            return jsonify({'status': 'error', 'msg': 'Too many attempts. Try again in 15 minutes.'}), 429
        user = None; table = "users"
        r = get_db().table("users").select("*").eq("username", u).execute()
        if r.data: user = r.data[0]
        else:
            a = get_db().table("admins").select("*").eq("username", u).execute()
            if a.data: user, table = a.data[0], "admins"
        if not user:
            return jsonify({'status': 'error', 'msg': 'Wrong username or password.'}), 401
        stored = user.get('password', '') or ''
        ok = False
        try:
            ok = bcrypt.checkpw(p.encode(), stored.encode())
        except ValueError:   # legacy plain-text password: accept once, then hash it
            if stored == p:
                ok = True
                get_db().table(table).update({"password": bcrypt.hashpw(p.encode(), bcrypt.gensalt()).decode()}).eq("username", u).execute()
        if not ok:
            return jsonify({'status': 'error', 'msg': 'Wrong username or password.'}), 401
        role = user.get('role') or ('admin' if table == "admins" else None)
        return jsonify({'status': 'success', 'token': issue_token(username=u, role=role), 'role': role,
                        'name': user.get('name') or u, 'username': u,
                        'school_code': (user.get('school_code') or '').upper() or None})
    except Exception as e:
        return jsonify({'status': 'error', 'msg': f'Login failed: {e}'}), 500

# ---------------- signup (parent / school station) ----------------
@app.route('/api/<role>/signup', methods=['POST', 'OPTIONS'])
def signup(role):
    if request.method == 'OPTIONS': return jsonify({'status': 'ok'}), 200
    if role != 'general': abort(404)   # schools/stations are created by Safe Drive staff only
    try:
        d = request.json or {}
        u = d.get('username', '').lower().strip()
        email = d.get('email', '').strip()
        pw = d.get('password', '')
        if not d.get('terms_accepted'):
            return jsonify({'status': 'error', 'message': 'You must accept the Terms and Privacy Policy.'}), 400
        if not re.fullmatch(r'[a-z0-9_.\-]{3,30}', u):
            return jsonify({'status': 'error', 'message': 'Username: 3-30 letters, numbers, dot, dash or underscore.'}), 400
        if not re.fullmatch(r'[^@\s]+@[^@\s]+\.[^@\s]+', email):
            return jsonify({'status': 'error', 'message': 'Enter a valid email address.'}), 400
        if len(pw) < 8:
            return jsonify({'status': 'error', 'message': 'Password needs at least 8 characters.'}), 400
        if get_db().table("users").select("username").eq("username", u).execute().data or \
           get_db().table("admins").select("username").eq("username", u).execute().data:
            return jsonify({'status': 'error', 'message': 'Username already registered.'}), 400

        payload = {"name": d.get('name', '').strip(), "email": email, "role": role,
                   "password": bcrypt.hashpw(pw.encode(), bcrypt.gensalt()).decode(),
                   "terms_accepted_at": current_sa_time(), "terms_version": "2026-11"}
        if role == 'principal':
            sc = re.sub(r'\s+', '', str(d.get('school_code', ''))).upper()
            sn = d.get('school_name', '').strip()
            if not re.fullmatch(r'[A-Z0-9\-]{3,20}', sc) or not sn:
                return jsonify({'status': 'error', 'message': 'Add the school name and a code (3-20 letters or numbers).'}), 400
            if get_db().table("schools").select("school_code").eq("school_code", sc).execute().data:
                return jsonify({'status': 'error', 'message': 'That school code is already taken.'}), 400
            payload.update({"school_code": sc, "school_name": sn})

        otp = str(secrets.randbelow(9000) + 1000)
        get_db().table("pending_signups").upsert({"username": u, "payload": payload, "v_code": otp,
            "created_at": current_sa_time(), "expires_at": _expiry()}).execute()
        body = f"""<p>Your verification code:</p><div style="background:#161b22;padding:22px;border-radius:10px;border-left:4px solid #10b981;text-align:center">
                   <h2 style="margin:0;font-size:32px;color:#10b981;letter-spacing:8px">{otp}</h2></div><p>It expires in 15 minutes.</p>"""
        threading.Thread(target=send_mail, args=(email, "Safe Drive verification code", body, "Account Verification")).start()
        return jsonify({'status': 'pending', 'username': u})
    except Exception as e:
        return jsonify({'status': 'error', 'message': str(e)}), 500

@app.route('/api/verify-and-save', methods=['POST', 'OPTIONS'])
def verify_and_save():
    if request.method == 'OPTIONS': return jsonify({'status': 'ok'}), 200
    try:
        d = request.get_json(silent=True) or {}
        u = str(d.get('username', '')).lower().strip(); code = str(d.get('code', '')).strip()
        if not u or not code: return jsonify({'status': 'error', 'message': 'Missing data'}), 400
        if _too_many('v:' + u):
            return jsonify({'status': 'error', 'message': 'Too many tries. Sign up again later.'}), 429
        r = get_db().table("pending_signups").select("*").eq("username", u).execute()
        if not r.data: return jsonify({'status': 'error', 'message': 'Session expired'}), 400
        row = r.data[0]
        if _is_expired(row.get('expires_at')):
            get_db().table("pending_signups").delete().eq("username", u).execute()
            return jsonify({'status': 'error', 'message': 'Session expired'}), 400
        if not secrets.compare_digest(str(row.get('v_code', '')), code):
            return jsonify({'status': 'error', 'message': 'Invalid code'}), 400
        p = row.get('payload') or {}
        get_db().table("users").insert({"username": u, "password": p.get('password'), "name": p.get('name'),
            "email": p.get('email'), "role": p.get('role'), "school_code": p.get('school_code'),
            "terms_accepted_at": p.get('terms_accepted_at'), "terms_version": p.get('terms_version')}).execute()
        if p.get('role') == 'principal':
            try:
                get_db().table("schools").insert({"school_code": p['school_code'], "school_name": p['school_name'],
                                                  "principal_username": u}).execute()
            except Exception as e:
                get_db().table("users").delete().eq("username", u).execute()
                return jsonify({'status': 'error', 'message': 'That school code was just taken. Sign up again.'}), 400
        get_db().table("pending_signups").delete().eq("username", u).execute()
        return jsonify({'status': 'success'})
    except Exception as e:
        print("verify error:", e)
        return jsonify({'status': 'error', 'message': 'Server error'}), 500

# ---------------- password reset ----------------
@app.route('/api/forgot-password', methods=['POST', 'OPTIONS'])
def forgot_password():
    if request.method == 'OPTIONS': return jsonify({'status': 'ok'}), 200
    try:
        u = (request.json or {}).get('username', '').lower().strip()
        r = get_db().table("users").select("email").eq("username", u).execute()
        if not r.data: return jsonify({'status': 'error', 'message': 'Username not found.'}), 404
        otp = str(secrets.randbelow(900000) + 100000)
        get_db().table("password_reset_codes").upsert({"username": u, "code": otp,
            "created_at": current_sa_time(), "expires_at": _expiry()}).execute()
        body = f"""<p>Password reset for <b>{_h(u)}</b>.</p><div style="background:#161b22;padding:22px;border-radius:10px;border-left:4px solid #f59e0b;text-align:center">
                   <h2 style="margin:0;font-size:32px;color:#f59e0b;letter-spacing:8px">{otp}</h2></div>"""
        threading.Thread(target=send_mail, args=(r.data[0]['email'], "Password reset code", body, "Account Recovery")).start()
        return jsonify({'status': 'success', 'message': 'Code sent to registered email.'})
    except Exception as e:
        return jsonify({'status': 'error', 'msg': str(e)}), 500

@app.route('/api/reset-password', methods=['POST', 'OPTIONS'])
def reset_password():
    if request.method == 'OPTIONS': return jsonify({'status': 'ok'}), 200
    try:
        d = request.json or {}
        u = d.get('username', '').lower().strip(); code = str(d.get('code', '')).strip(); new = d.get('newPassword', '')
        if _too_many('r:' + u): return jsonify({'status': 'error', 'message': 'Too many tries. Try later.'}), 429
        if len(new) < 8: return jsonify({'status': 'error', 'message': 'Password needs at least 8 characters.'}), 400
        r = get_db().table("password_reset_codes").select("*").eq("username", u).execute()
        row = r.data[0] if r.data else None
        if row and secrets.compare_digest(str(row.get('code', '')), code) and not _is_expired(row.get('expires_at')):
            get_db().table("users").update({"password": bcrypt.hashpw(new.encode(), bcrypt.gensalt()).decode()}).eq("username", u).execute()
            get_db().table("password_reset_codes").delete().eq("username", u).execute()
            return jsonify({'status': 'success'})
        return jsonify({'status': 'error', 'message': 'Invalid or expired code.'}), 400
    except Exception as e:
        return jsonify({'status': 'error', 'msg': str(e)}), 500

# ---------------- profile ----------------
@app.route('/api/profile/get_self', methods=['POST', 'OPTIONS'])
@require_auth
def get_self_profile():
    r = None
    for cols in ("username, name, email, role, school_code, photo, wallpaper, chat_bg, theme, created_at",
                 "username, name, email, role, school_code, photo, theme, created_at", "username, name, email, role, school_code"):
        try:
            r = get_db().table("users").select(cols).eq("username", g.current_user).execute(); break
        except Exception as e:
            print("get_self fallback:", e)
    if not r or not r.data: return jsonify({'status': 'error', 'message': 'Not found'}), 404
    return jsonify({'status': 'success', 'profile': r.data[0]})

@app.route('/api/profile/update_self', methods=['POST', 'OPTIONS'])
@require_auth
def update_self_profile():
    upd = {k: v for k, v in (request.json or {}).items() if k in {'theme'}}
    if not upd: return jsonify({'status': 'error', 'message': 'No valid fields'}), 400
    get_db().table("users").update(upd).eq("username", g.current_user).execute()
    return jsonify({'status': 'success'})

@app.route('/api/profile/upload_photo', methods=['POST', 'OPTIONS'])
@require_auth
def upload_profile_photo():
    try:
        f = request.files.get('photo')
        if not f: return jsonify({'status': 'error', 'message': 'No file'}), 400
        old = get_db().table("users").select("photo").eq("username", g.current_user).execute()
        if old.data: _remove_file(old.data[0].get('photo'))
        ext = _img_ext(f)
        if not ext: return jsonify({'status': 'error', 'message': 'Use a JPG, PNG or WEBP image.'}), 400
        url = _upload_bytes(f.read(), f"{g.current_user}_{int(time.time())}.{ext}", f.content_type or "image/jpeg")
        get_db().table("users").update({"photo": url}).eq("username", g.current_user).execute()
        return jsonify({'status': 'success', 'photo_url': url})
    except Exception as e:
        return jsonify({'status': 'error', 'message': str(e)}), 500

@app.route('/api/profile/upload_wallpaper', methods=['POST', 'OPTIONS'])
@require_auth
def upload_wallpaper():
    try:
        col = {'home': 'wallpaper', 'chat': 'chat_bg'}.get(request.form.get('kind'))
        f = request.files.get('file')
        if not col or not f: return jsonify({'status': 'error', 'message': 'Missing file'}), 400
        ext = _img_ext(f)
        if not ext: return jsonify({'status': 'error', 'message': 'Use a JPG, PNG or WEBP image.'}), 400
        old = get_db().table("users").select(col).eq("username", g.current_user).execute()
        if old.data: _remove_file(old.data[0].get(col))
        url = _upload_bytes(f.read(), f"{col}_{g.current_user}_{int(time.time())}.{ext}", f.content_type or "image/jpeg")
        get_db().table("users").update({col: url}).eq("username", g.current_user).execute()
        return jsonify({'status': 'success', 'url': url})
    except Exception as e:
        return jsonify({'status': 'error', 'message': str(e)}), 500

@app.route('/api/profile/delete_wallpaper', methods=['POST', 'OPTIONS'])
@require_auth
def delete_wallpaper():
    col = {'home': 'wallpaper', 'chat': 'chat_bg'}.get((request.json or {}).get('kind'))
    if not col: return jsonify({'status': 'error'}), 400
    old = get_db().table("users").select(col).eq("username", g.current_user).execute()
    if old.data: _remove_file(old.data[0].get(col))
    get_db().table("users").update({col: None}).eq("username", g.current_user).execute()
    return jsonify({'status': 'success'})

@app.route('/api/profile/delete_photo', methods=['POST', 'OPTIONS'])
@require_auth
def delete_profile_photo():
    old = get_db().table("users").select("photo").eq("username", g.current_user).execute()
    if old.data: _remove_file(old.data[0].get('photo'))
    get_db().table("users").update({"photo": None}).eq("username", g.current_user).execute()
    return jsonify({'status': 'success'})

@app.route('/api/delete_account', methods=['POST', 'OPTIONS'])
@require_auth
def delete_account():
    try:
        u = g.current_user
        r = get_db().table("users").select("role").eq("username", u).execute()
        if not r.data: return jsonify({'status': 'error', 'message': 'Profile not found.'}), 404
        if r.data[0]['role'] == 'principal':
            get_db().table("schools").delete().eq("principal_username", u).execute()
        get_db().table("users").delete().eq("username", u).execute()   # children, memberships cascade
        return jsonify({'status': 'success'})
    except Exception as e:
        return jsonify({'status': 'error', 'message': str(e)}), 500

# ---------------- schools ----------------
@app.route('/api/schools/search', methods=['POST', 'OPTIONS'])
@require_auth
def schools_search():
    q = _clean((request.json or {}).get('q'))
    if len(q) < 2: return jsonify({'status': 'success', 'schools': []})
    r = get_db().table("schools").select("school_code, school_name").or_(f"school_name.ilike.%{q}%,school_code.ilike.{q}%").limit(10).execute()
    return jsonify({'status': 'success', 'schools': r.data or []})

# ---------------- children (parent) ----------------
CHILD_EDIT = {'name', 'surname', 'grade', 'tracker_device_id', 'notify_school', 'notify_home', 'notify_zone',
              'call_confirm', 'home_lat', 'home_lng', 'school_lat', 'school_lng', 'zone_radius'}

@app.route('/api/children/add', methods=['POST', 'OPTIONS'])
@require_auth
@require_role('general')
def children_add():
    d = request.json or {}
    name, surname = d.get('name', '').strip(), d.get('surname', '').strip()
    idn = re.sub(r'\D', '', str(d.get('id_number', '')))
    if not name or not surname or len(idn) < 6:
        return jsonify({'status': 'error', 'message': 'Name, surname and ID number are required.'}), 400
    raw = str(d.get('school_code', '')).strip()
    row = None
    for cand in (raw, raw.upper()):                      # exact first, then UPPERCASE
        r = get_db().table("schools").select("school_code, school_name").eq("school_code", cand).execute().data
        if r: row = r[0]; break
    if not row and raw:                                  # last try: ignore upper/lower case
        r = get_db().table("schools").select("school_code, school_name").ilike("school_code", raw.replace('%', '').replace('*', '')).execute().data
        if r: row = r[0]
    if not row:
        print("[children_add] school not found for code:", repr(raw))
        return jsonify({'status': 'error', 'message': 'School not found. Pick it from the search list.'}), 404
    sc = row['school_code']                              # always save the code exactly as stored on the school
    res = get_db().table("children").insert({"parent_username": g.current_user, "school_code": sc,
        "school_name": row['school_name'], "name": name, "surname": surname, "id_last4": idn[-4:],
        "grade": d.get('grade', '').strip(), "qr_token": secrets.token_urlsafe(24)}).execute()
    return jsonify({'status': 'success', 'child': res.data[0]})

@app.route('/api/children/list', methods=['POST', 'OPTIONS'])
@require_auth
@require_role('general')
def children_list():
    r = get_db().table("children").select("*").eq("parent_username", g.current_user).order("created_at").execute()
    kids = r.data or []
    ps = _print_state([k['id'] for k in kids])
    for k in kids:
        k['card_active'] = _active(k); k['tracker_active'] = _active(k, True)
        k['print_status'] = ps.get(k['id'], {}).get('status', 'none'); k['printed_at'] = ps.get(k['id'], {}).get('printed_at')
    return jsonify({'status': 'success', 'children': kids})

@app.route('/api/children/update', methods=['POST', 'OPTIONS'])
@require_auth
@require_role('general')
def children_update():
    d = request.json or {}
    upd = {k: v for k, v in d.items() if k in CHILD_EDIT}
    cur0 = get_db().table("children").select("verify_status").eq("id", d.get('id')).eq("parent_username", g.current_user).execute().data
    if cur0 and cur0[0].get('verify_status') == 'verified':      # identity is locked once staff confirmed the learner
        upd.pop('name', None); upd.pop('surname', None)
    if 'tracker_device_id' in upd: upd['tracker_device_id'] = (upd['tracker_device_id'] or '').strip() or None
    if 'zone_radius' in upd: upd['zone_radius'] = max(50, min(int(upd['zone_radius'] or 150), 2000))
    if not upd: return jsonify({'status': 'error', 'message': 'Nothing to update'}), 400
    if upd.get('tracker_device_id'):
        cur = get_db().table("children").select("plan, paid_until").eq("id", d.get('id')).eq("parent_username", g.current_user).execute().data
        if not cur or not _active(cur[0], True):
            return jsonify({'status': 'error', 'message': 'A tracker needs an active Card + tracker plan (R50 per month).'}), 400
        if get_db().table("family_trackers").select("id").eq("tracker_device_id", upd['tracker_device_id']).execute().data:
            return jsonify({'status': 'error', 'message': 'That tracker ID is already in use.'}), 400
    try:
        r = get_db().table("children").update(upd).eq("id", d.get('id')).eq("parent_username", g.current_user).execute()
    except Exception as e:
        return jsonify({'status': 'error', 'message': 'That tracker ID may already be in use.'}), 400
    return (jsonify({'status': 'success'}), 200) if r.data else (jsonify({'status': 'error'}), 404)

@app.route('/api/children/photo', methods=['POST', 'OPTIONS'])
@require_auth
@require_role('general')
def children_photo():
    f = request.files.get('photo'); cid = request.form.get('id')
    if not f or not cid: return jsonify({'status': 'error', 'message': 'Missing file'}), 400
    own = get_db().table("children").select("photo").eq("id", cid).eq("parent_username", g.current_user).execute()
    if not own.data: return jsonify({'status': 'error'}), 404
    _remove_file(own.data[0].get('photo'))
    url = _upload_bytes(f.read(), f"child_{cid}_{int(time.time())}.jpg", f.content_type or "image/jpeg")
    get_db().table("children").update({"photo": url}).eq("id", cid).execute()
    return jsonify({'status': 'success', 'photo_url': url})

@app.route('/api/children/delete', methods=['POST', 'OPTIONS'])
@require_auth
@require_role('general')
def children_delete():
    cid = (request.json or {}).get('id')
    own = get_db().table("children").select("photo").eq("id", cid).eq("parent_username", g.current_user).execute()
    if own.data: _remove_file(own.data[0].get('photo'))
    get_db().table("children").delete().eq("id", cid).eq("parent_username", g.current_user).execute()
    return jsonify({'status': 'success'})

@app.route('/api/parent/arrivals', methods=['POST', 'OPTIONS'])
@require_auth
@require_role('general')
def parent_arrivals():
    r = get_db().table("arrivals").select("*").eq("parent_username", g.current_user).order("timestamp", desc=True).limit(100).execute()
    return jsonify({'status': 'success', 'logs': r.data or []})

@app.route('/api/parent/get_child_location', methods=['POST', 'OPTIONS'])
@require_auth
@require_role('general')
def get_child_location():
    cid = (request.json or {}).get('child_id')
    own = get_db().table("children").select("id").eq("id", cid).eq("parent_username", g.current_user).execute()
    if not own.data: return jsonify({'status': 'error', 'message': 'Not authorized'}), 403
    r = get_db().table("child_locations").select("latitude, longitude, updated_at, battery, stay_since, speed, left_lat, left_lng, left_at").eq("child_id", cid).execute()
    return jsonify({'status': 'success', 'location': r.data[0] if r.data else None})

# ---------------- school station ----------------
def _my_codes():
    a = get_db().table("schools").select("school_code").eq("principal_username", g.current_user).execute().data or []
    c = get_db().table("school_staff").select("school_code").eq("username", g.current_user).execute().data or []
    return list({x['school_code'] for x in a + c})

@app.route('/api/station/roster', methods=['POST', 'OPTIONS'])
@require_auth
@require_role('principal')
def station_roster():
    codes = _my_codes()
    if not codes: return jsonify({'status': 'success', 'children': []})
    r = get_db().table("children").select("id, name, surname, grade, photo, school_code").in_("school_code", codes).eq("verify_status", "verified").order("name").execute()
    return jsonify({'status': 'success', 'children': r.data or []})

@app.route('/api/station/logs', methods=['POST', 'OPTIONS'])
@require_auth
@require_role('principal')
def station_logs():
    codes = _my_codes()
    if not codes: return jsonify({'status': 'success', 'logs': []})
    r = get_db().table("arrivals").select("id, child_name, status, photo_url, timestamp").in_("school_code", codes).order("timestamp", desc=True).limit(200).execute()
    return jsonify({'status': 'success', 'logs': r.data or []})

def _card_sig(cid, ts):
    return hmac.new(CARD_SECRET.encode(), f"{cid}.{ts}".encode(), hashlib.sha256).hexdigest()[:20]

def _child_from_code(code):
    """Live phone card = SDC.<child>.<time>.<signature> (valid ~90 s). Printed card = static qr_token."""
    if code.startswith('SDC.'):
        parts = code.split('.')
        if len(parts) != 4 or not parts[2].isdigit(): return None, 'Not a Safe Drive card.'
        _, cid, ts, sig = parts
        if not hmac.compare_digest(sig, _card_sig(cid, ts)): return None, 'Invalid card.'
        age = time.time() - int(ts)
        if age > 180 or age < -15: return None, 'Code expired. Ask the parent to refresh the card on the phone.'
        r = get_db().table("children").select("*").eq("id", cid).execute().data
    else:
        r = get_db().table("children").select("*").eq("qr_token", code).execute().data
    return (r[0], None) if r else (None, 'Unknown card.')

@app.route('/api/station/lookup', methods=['POST', 'OPTIONS'])
@require_auth
@require_role('principal')
def station_lookup():
    ch, err = _child_from_code(str((request.json or {}).get('qr_token', '')))
    if err: return jsonify({'status': 'error', 'message': err}), 400
    if ch['school_code'] not in _my_codes(): return jsonify({'status': 'error', 'message': 'This child is not registered at your school.'}), 403
    if ch.get('verify_status') != 'verified': return jsonify({'status': 'error', 'message': f"{ch['name']}: not confirmed by Safe Drive staff yet."}), 403
    if not _active(ch): return jsonify({'status': 'error', 'message': f"{ch['name']}: card is not active (unpaid)."}), 402
    return jsonify({'status': 'success', 'child': {"name": ch['name'], "surname": ch['surname'], "grade": ch.get('grade'),
                    "photo": ch.get('verified_photo') or ch.get('photo')}})

@app.route('/api/principal/scan_attendance', methods=['POST', 'OPTIONS'])
@require_auth
@require_role('principal')
def station_scan():
    d = request.json or {}
    status = 'DISMISSED' if str(d.get('status', '')).upper().startswith(('DISMISS', 'SCHOOL OUT')) else 'ARRIVED'
    ch, err = _child_from_code(str(d.get('qr_token', '')))
    if err: return jsonify({'status': 'error', 'message': err}), 400
    if ch['school_code'] not in _my_codes():
        return jsonify({'status': 'error', 'message': 'This child is not registered at your school.'}), 403
    if ch.get('verify_status') != 'verified':
        return jsonify({'status': 'error', 'message': f"{ch['name']}: not confirmed by Safe Drive staff yet."}), 403
    if not _active(ch):
        return jsonify({'status': 'error', 'message': f"{ch['name']}: card is not active (unpaid)."}), 402
    last = get_db().table("arrivals").select("status, timestamp").eq("child_id", ch['id']).order("timestamp", desc=True).limit(1).execute().data
    if last and last[0]['status'] == status and _dt(last[0]['timestamp']) and (_now() - _dt(last[0]['timestamp'])).total_seconds() < 120:
        return jsonify({'status': 'success', 'student_name': f"{ch['name']} {ch['surname']}", 'attendance_status': status,
                        'child_photo': ch.get('verified_photo') or ch.get('photo'), 'note': 'Already recorded'})
    if not d.get('photo'): return jsonify({'status': 'error', 'message': 'Take a photo of the child first.'}), 400
    photo = None
    try: photo = _upload_data_url(d.get('photo'), "scan")
    except Exception as e: print("scan photo:", e)
    full = f"{ch['name']} {ch['surname']}"
    get_db().table("arrivals").insert({"child_id": ch['id'], "parent_username": ch['parent_username'], "school_code": ch['school_code'],
        "child_name": full, "status": status, "photo_url": photo, "station_username": g.current_user}).execute()
    word = "has arrived at school" if status == 'ARRIVED' else "has been dismissed from school"
    if ch.get('notify_school', True):
        notify_parent(ch['parent_username'], f"{ch['name']} {word}", f"<b>{_h(full)}</b> {word}. Open Safe Drive to see the photo taken at the station.")
    return jsonify({'status': 'success', 'student_name': full, 'attendance_status': status, 'child_photo': ch.get('verified_photo') or ch.get('photo')})

@app.route('/api/principal/school_out', methods=['POST', 'OPTIONS'])
@require_auth
@require_role('principal')
def school_out_all():
    codes = _my_codes()
    if not codes: return jsonify({'status': 'success', 'notified': 0})
    kids = get_db().table("children").select("*").in_("school_code", codes).execute().data or []
    rows = [{"child_id": c['id'], "parent_username": c['parent_username'], "school_code": c['school_code'],
             "child_name": f"{c['name']} {c['surname']}", "status": "DISMISSED", "station_username": g.current_user} for c in kids]
    if rows: get_db().table("arrivals").insert(rows).execute()
    for c in kids:
        if c.get('notify_school', True):
            notify_parent(c['parent_username'], "School is out", f"School is out. <b>{_h(c['name'])}</b> has been dismissed.")
    return jsonify({'status': 'success', 'notified': len(kids)})

# ---------------- tracker ingest + zones ----------------
@app.route('/api/gps/ingest', methods=['POST', 'OPTIONS'])
def gps_ingest():
    if request.method == 'OPTIONS': return jsonify({'status': 'ok'}), 200
    try:
        secret = os.getenv("TRACCAR_INGEST_SECRET")
        if not secret or request.args.get('secret') != secret:
            return jsonify({'status': 'error', 'message': 'Unauthorized'}), 401
        d = request.json or {}; dev = d.get('device') or {}
        lid = str(dev.get('uniqueId') or d.get('uniqueId') or dev.get('id') or d.get('deviceId') or '').strip()
        lat = d.get('latitude', d.get('lat')); lng = d.get('longitude', d.get('lon', d.get('lng')))
        if not lid or lat is None or lng is None: return jsonify({'status': 'error', 'message': 'Missing data'}), 400
        lat, lng = float(lat), float(lng)
        c = get_db().table("children").select("*").eq("tracker_device_id", lid).execute()
        if not c.data: return _family_tracker_ingest(lid, lat, lng, d)
        ch = c.data[0]
        if not _active(ch, True): return jsonify({'status': 'ignored', 'message': 'Tracker plan not active'}), 200
        bat = (d.get('attributes') or {}).get('batteryLevel', d.get('batteryLevel'))
        now = current_sa_time()
        prev = get_db().table("child_locations").select("stay_lat, stay_lng, stay_since, left_lat, left_lng, left_at").eq("child_id", ch['id']).execute().data
        kmh = _kmh(d.get('speed'), 1.852)            # Traccar sends knots; we keep km/h
        get_db().table("child_locations").upsert({"child_id": ch['id'], "tracker_device_id": lid, "latitude": lat, "longitude": lng,
            "speed": kmh, "updated_at": now, "battery": int(float(bat)) if bat is not None else None,
            **_stay(prev[0] if prev else None, lat, lng, now)}).execute()
        _trail_add('c:' + str(ch['id']), lat, lng, kmh)
        state = dict(ch.get('zone_state') or {}); rad = ch.get('zone_radius') or 150; changed = False
        for zone, flag in (('school', 'notify_school'), ('home', 'notify_home')):
            zl, zg = ch.get(f'{zone}_lat'), ch.get(f'{zone}_lng')
            if zl is None or zg is None: continue
            inside = _haversine(lat, lng, zl, zg) <= rad; was = state.get(zone)
            if was is not None and inside != was:
                if ch.get(flag, True):
                    verb = 'arrived at' if inside else 'left'
                    notify_parent(ch['parent_username'], f"{ch['name']} {verb} {zone}", f"<b>{_h(ch['name'])}</b> {verb} the {zone} zone.")
                if not inside and ch.get('call_confirm'):
                    print(f"[STAFF CALL TASK] confirm child {ch['id']} left {zone}")  # TODO: staff queue
            if was != inside: state[zone] = inside; changed = True
        zchanged = False                              # no-go zones the parent drew on the map
        for z in (get_db().table("child_zones").select("id, name, lat, lng, radius").eq("child_id", ch['id']).execute().data or []):
            inside = _haversine(lat, lng, z['lat'], z['lng']) <= (z.get('radius') or 200); k2 = 'z:' + str(z['id']); was = bool(state.get(k2))
            if inside and not was:
                notify_parent(ch['parent_username'], f"{ch['name']} entered a no-go zone", f"<b>{_h(ch['name'])}</b> went inside the zone you marked: <b>{_h(z['name'])}</b>.")
            if inside != was: state[k2] = inside; zchanged = True
        if changed or zchanged:
            base = [v for k2, v in state.items() if not k2.startswith('z:')]
            if changed and base and not any(base) and ch.get('notify_zone', True):
                notify_parent(ch['parent_username'], f"{ch['name']} is outside the safe zones",
                              f"<b>{_h(ch['name'])}</b> is outside every zone you set.")
            get_db().table("children").update({"zone_state": state}).eq("id", ch['id']).execute()
        return jsonify({'status': 'success'})
    except Exception as e:
        print("GPS:", e); return jsonify({'status': 'error', 'message': str(e)}), 500

# ---------------- community groups ----------------
def _member(cid, u):
    r = get_db().table("community_members").select("*").eq("community_id", cid).eq("username", u).execute().data
    return r[0] if r else None

def _is_admin(cid):
    m = _member(cid, g.current_user)
    return bool(m and m.get('role') == 'admin')

def _fix_admins(cid):
    ms = get_db().table("community_members").select("username, role").eq("community_id", cid).order("joined_at").execute().data or []
    if not ms:
        get_db().table("communities").delete().eq("id", cid).execute(); return
    if not any(m['role'] == 'admin' for m in ms):
        get_db().table("community_members").update({"role": "admin"}).eq("community_id", cid).eq("username", ms[0]['username']).execute()

def _sender_name(u):
    nm = get_db().table("users").select("name").eq("username", u).execute()
    return nm.data[0]['name'] if nm.data else u

@app.route('/api/groups/create', methods=['POST', 'OPTIONS'])
@require_auth
def groups_create():
    d = request.json or {}
    name = re.sub(r'\s+', ' ', d.get('name', '').strip())
    if len(name) < 3: return jsonify({'status': 'error', 'message': 'Group name is too short.'}), 400
    if get_db().table("communities").select("id").eq("name_key", _name_key(name)).execute().data:
        return jsonify({'status': 'error', 'message': 'A group with this exact name exists. Add a section or suburb to the name.'}), 409
    try:
        r = get_db().table("communities").insert({"name": name, "name_key": _name_key(name), "suburb": d.get('suburb', '').strip(),
            "town": d.get('town', '').strip(), "province": d.get('province', '').strip(), "rules": d.get('rules', '').strip()[:1000],
            "created_by": g.current_user}).execute()
    except Exception:
        return jsonify({'status': 'error', 'message': 'A group with this name already exists.'}), 409
    get_db().table("community_members").insert({"community_id": r.data[0]['id'], "username": g.current_user,
        "agreed_terms": True, "role": "admin"}).execute()
    return jsonify({'status': 'success', 'group': r.data[0]})

@app.route('/api/groups/search', methods=['POST', 'OPTIONS'])
@require_auth
def groups_search():
    q = _clean((request.json or {}).get('q'))
    mine = {m['community_id'] for m in (get_db().table("community_members").select("community_id").eq("username", g.current_user).execute().data or [])}
    qry = get_db().table("communities").select("*")
    if q: qry = qry.or_(f"name.ilike.%{q}%,suburb.ilike.%{q}%,town.ilike.%{q}%,province.ilike.%{q}%")
    rows = [x for x in (qry.order("name").limit(100).execute().data or []) if x['id'] not in mine]   # hide groups I am already in
    return jsonify({'status': 'success', 'groups': rows[:30]})

@app.route('/api/groups/join', methods=['POST', 'OPTIONS'])
@require_auth
def groups_join():
    d = request.json or {}
    if not d.get('agreed_terms'): return jsonify({'status': 'error', 'message': 'You must agree to the group terms.'}), 400
    get_db().table("community_members").upsert({"community_id": d.get('group_id'), "username": g.current_user, "agreed_terms": True,
        "share_location": bool(d.get('share_location')), "share_child_photo": bool(d.get('share_child_photo'))}).execute()
    return jsonify({'status': 'success'})

@app.route('/api/groups/leave', methods=['POST', 'OPTIONS'])
@require_auth
def groups_leave():
    cid = (request.json or {}).get('group_id')
    get_db().table("community_members").delete().eq("community_id", cid).eq("username", g.current_user).execute()
    _fix_admins(cid)      # promotes the longest-standing member if no admin is left; deletes an empty group
    return jsonify({'status': 'success'})

@app.route('/api/groups/mine', methods=['POST', 'OPTIONS'])
@require_auth
def groups_mine():
    m = get_db().table("community_members").select("community_id, role, share_location, share_child_photo").eq("username", g.current_user).execute().data or []
    if not m: return jsonify({'status': 'success', 'groups': []})
    gs = get_db().table("communities").select("*").in_("id", [x['community_id'] for x in m]).execute().data or []
    opt = {x['community_id']: x for x in m}
    for x in gs:
        x['my_role'] = opt[x['id']].get('role') or 'member'; x['my_opts'] = opt[x['id']]
    return jsonify({'status': 'success', 'groups': gs})

@app.route('/api/groups/messages', methods=['POST', 'OPTIONS'])
@require_auth
def groups_messages():
    d = request.json or {}; cid = d.get('group_id')
    mem = _member(cid, g.current_user)
    if not mem: return jsonify({'status': 'error', 'messages': []}), 403
    lim = 50
    q = get_db().table("community_messages").select("*").eq("community_id", cid).gte("created_at", mem['joined_at'])  # history from the day you joined
    if d.get('before'): q = q.lt("created_at", d['before'])
    rows = q.order("created_at", desc=True).limit(lim + 1).execute().data or []
    more = len(rows) > lim; msgs = rows[:lim][::-1]
    names = list({m['sender_username'] for m in msgs})
    photos = {u['username']: u.get('photo') for u in (get_db().table("users").select("username, photo").in_("username", names).execute().data or [])} if names else {}
    for m in msgs: m['sender_photo'] = photos.get(m['sender_username'])
    return jsonify({'status': 'success', 'messages': msgs, 'has_more': more})

@app.route('/api/groups/send', methods=['POST', 'OPTIONS'])
@require_auth
def groups_send():
    d = request.json or {}; cid = d.get('group_id'); body = (d.get('body') or '').strip()
    mem = _member(cid, g.current_user)
    if not body or not mem: return jsonify({'status': 'error', 'message': 'Not allowed.'}), 403
    grp = get_db().table("communities").select("locked").eq("id", cid).execute().data
    if grp and grp[0].get('locked') and mem.get('role') != 'admin':
        return jsonify({'status': 'error', 'message': 'Only admins can send messages in this group.'}), 403
    get_db().table("community_messages").insert({"community_id": cid, "sender_username": g.current_user,
        "sender_name": _sender_name(g.current_user), "body": body[:1000]}).execute()
    return jsonify({'status': 'success'})

@app.route('/api/groups/call', methods=['POST', 'OPTIONS'])
@require_auth
def groups_call():
    cid = (request.json or {}).get('group_id')
    mem = _member(cid, g.current_user)
    if not mem: return jsonify({'status': 'error'}), 403
    grp = get_db().table("communities").select("locked").eq("id", cid).execute().data
    if grp and grp[0].get('locked') and mem.get('role') != 'admin':
        return jsonify({'status': 'error', 'message': 'Only admins can start calls in a locked group.'}), 403
    url = f"https://meet.jit.si/SafeDrive-{secrets.token_hex(8)}#config.startWithVideoMuted=true&config.startAudioOnly=true&config.prejoinPageEnabled=false"
    get_db().table("community_messages").insert({"community_id": cid, "sender_username": g.current_user,
        "sender_name": _sender_name(g.current_user), "body": "📞 Voice call started", "kind": "call", "link": url}).execute()
    return jsonify({'status': 'success', 'url': url})

@app.route('/api/groups/members', methods=['POST', 'OPTIONS'])
@require_auth
def groups_members():
    cid = (request.json or {}).get('group_id')
    if not _member(cid, g.current_user): return jsonify({'status': 'error', 'members': []}), 403
    ms = get_db().table("community_members").select("username, role, joined_at").eq("community_id", cid).order("joined_at").execute().data or []
    us = {u['username']: u for u in (get_db().table("users").select("username, name, photo").in_("username", [m['username'] for m in ms]).execute().data or [])} if ms else {}
    return jsonify({'status': 'success', 'members': [{"username": m['username'], "role": m.get('role') or 'member',
        "name": us.get(m['username'], {}).get('name') or m['username'], "photo": us.get(m['username'], {}).get('photo')} for m in ms]})

@app.route('/api/groups/set_role', methods=['POST', 'OPTIONS'])
@require_auth
def groups_set_role():
    d = request.json or {}; cid = d.get('group_id')
    if not _is_admin(cid) or d.get('role') not in ('admin', 'member'): return jsonify({'status': 'error', 'message': 'Admins only.'}), 403
    get_db().table("community_members").update({"role": d['role']}).eq("community_id", cid).eq("username", d.get('username')).execute()
    _fix_admins(cid)
    return jsonify({'status': 'success'})

@app.route('/api/groups/remove_member', methods=['POST', 'OPTIONS'])
@require_auth
def groups_remove_member():
    d = request.json or {}; cid = d.get('group_id')
    if not _is_admin(cid) or d.get('username') == g.current_user: return jsonify({'status': 'error', 'message': 'Admins only.'}), 403
    get_db().table("community_members").delete().eq("community_id", cid).eq("username", d.get('username')).execute()
    return jsonify({'status': 'success'})

@app.route('/api/groups/settings', methods=['POST', 'OPTIONS'])
@require_auth
def groups_settings():
    d = request.json or {}; cid = d.get('group_id')
    if not _is_admin(cid): return jsonify({'status': 'error', 'message': 'Admins only.'}), 403
    upd = {}
    if 'locked' in d: upd['locked'] = bool(d['locked'])
    if 'rules' in d: upd['rules'] = str(d['rules'])[:1000]
    if upd: get_db().table("communities").update(upd).eq("id", cid).execute()
    return jsonify({'status': 'success'})

@app.route('/api/groups/photo', methods=['POST', 'OPTIONS'])
@require_auth
def groups_photo():
    cid = request.form.get('group_id'); f = request.files.get('photo')
    if not f or not cid or not _is_admin(cid): return jsonify({'status': 'error', 'message': 'Admins only.'}), 403
    ext = _img_ext(f)
    if not ext: return jsonify({'status': 'error', 'message': 'Use a JPG, PNG or WEBP image.'}), 400
    old = get_db().table("communities").select("photo").eq("id", cid).execute()
    if old.data: _remove_file(old.data[0].get('photo'))
    url = _upload_bytes(f.read(), f"group_{cid}_{int(time.time())}.{ext}", f.content_type)
    get_db().table("communities").update({"photo": url}).eq("id", cid).execute()
    return jsonify({'status': 'success', 'photo_url': url})

@app.route('/api/groups/emergency', methods=['POST', 'OPTIONS'])
@require_auth
def groups_emergency():
    d = request.json or {}; cid = d.get('group_id')
    opts = _member(cid, g.current_user)
    if not opts: return jsonify({'status': 'error'}), 403
    lat = lng = photo = None
    if opts.get('share_location'): lat, lng = d.get('lat'), d.get('lng')
    if opts.get('share_child_photo') and d.get('child_id'):
        ch = get_db().table("children").select("photo").eq("id", d['child_id']).eq("parent_username", g.current_user).execute()
        photo = ch.data[0].get('photo') if ch.data else None
    note = (d.get('note') or 'Emergency, please help.')[:300]
    get_db().table("community_messages").insert({"community_id": cid, "sender_username": g.current_user, "sender_name": _sender_name(g.current_user),
        "body": "🚨 EMERGENCY: " + note, "kind": "emergency", "lat": lat, "lng": lng, "photo_url": photo}).execute()
    send_whatsapp(cid, f"EMERGENCY: {note} " + (f"https://maps.google.com/?q={lat},{lng}" if lat else ""))
    # TODO: police / roadblock integration once you have a contact
    return jsonify({'status': 'success'})

# ---------------- family circles (phones + trackers) ----------------
CODE_CHARS = 'ABCDEFGHJKLMNPQRSTUVWXYZ23456789'

def _fam_member(fid, u):
    r = get_db().table("family_members").select("*").eq("family_id", fid).eq("username", u).execute().data
    return r[0] if r else None

def _fam_fix(fid):
    ms = get_db().table("family_members").select("username, role").eq("family_id", fid).order("joined_at").execute().data or []
    if not ms:
        get_db().table("families").delete().eq("id", fid).execute(); return
    if not any(m['role'] == 'admin' for m in ms):
        get_db().table("family_members").update({"role": "admin"}).eq("family_id", fid).eq("username", ms[0]['username']).execute()

def _kmh(v, factor):
    try: return round(float(v) * factor, 1) if v is not None else None
    except Exception: return None

def _stay(prev, lat, lng, now):
    """Where the person has been staying, and the place they last LEFT (after 5+ minutes there)."""
    keep = {"left_lat": (prev or {}).get('left_lat'), "left_lng": (prev or {}).get('left_lng'), "left_at": (prev or {}).get('left_at')}
    if prev and prev.get('stay_lat') is not None and _haversine(lat, lng, prev['stay_lat'], prev['stay_lng']) < 100:
        return {"stay_lat": prev['stay_lat'], "stay_lng": prev['stay_lng'], "stay_since": prev['stay_since'], **keep}
    out = {"stay_lat": lat, "stay_lng": lng, "stay_since": now, **keep}
    if prev and prev.get('stay_lat') is not None and prev.get('stay_since'):
        s0 = _dt(prev['stay_since'])
        if s0 and (_now() - s0).total_seconds() >= 300:
            out.update({"left_lat": prev['stay_lat'], "left_lng": prev['stay_lng'], "left_at": now})
    return out

def _trail_add(key, lat, lng, speed):
    """Keeps the route walked/driven. Points closer than 30 m are skipped; points older than 24 hours are deleted."""
    try:
        last = get_db().table("location_trail").select("lat, lng").eq("key", key).order("ts", desc=True).limit(1).execute().data
        if last and _haversine(lat, lng, last[0]['lat'], last[0]['lng']) < 30: return
        get_db().table("location_trail").insert({"key": key, "lat": lat, "lng": lng, "speed": speed}).execute()
        if secrets.randbelow(40) == 0:
            get_db().table("location_trail").delete().lt("ts", (_now() - timedelta(hours=24)).isoformat()).execute()
    except Exception as e: print("trail:", e)

def _save_location(key, kind, lat, lng, speed=None, bat=None, acc=None):
    now = current_sa_time()
    prev = get_db().table("family_locations").select("stay_lat, stay_lng, stay_since, left_lat, left_lng, left_at").eq("key", key).execute().data
    get_db().table("family_locations").upsert({"key": key, "kind": kind, "latitude": lat, "longitude": lng, "accuracy": acc, "speed": speed,
        "battery": bat, "updated_at": now, **_stay(prev[0] if prev else None, lat, lng, now)}).execute()
    _trail_add(key, lat, lng, speed)

def _extend_tracker(tid, days=PLAN_DAYS):
    t = get_db().table("family_trackers").select("plan, paid_until").eq("id", tid).execute().data
    if not t: return
    base = _dt(t[0]['paid_until']) if _active(t[0]) else _now()
    get_db().table("family_trackers").update({"plan": "tracker", "paid_until": (base + timedelta(days=days)).isoformat()}).eq("id", tid).execute()

def _family_tracker_ingest(lid, lat, lng, d):
    t = get_db().table("family_trackers").select("*").eq("tracker_device_id", lid).execute().data
    if not t: return jsonify({'status': 'ignored'}), 200
    if not _active(t[0]): return jsonify({'status': 'ignored', 'message': 'Tracker plan not active'}), 200
    bat = (d.get('attributes') or {}).get('batteryLevel', d.get('batteryLevel'))
    _save_location('t:' + str(t[0]['id']), 'tracker', lat, lng, _kmh(d.get('speed'), 1.852), int(float(bat)) if bat is not None else None)
    return jsonify({'status': 'success'})

@app.route('/api/family/create', methods=['POST', 'OPTIONS'])
@require_auth
def family_create():
    name = re.sub(r'\s+', ' ', (request.json or {}).get('name', '').strip())[:60]
    if len(name) < 2: return jsonify({'status': 'error', 'message': 'Give your family a name.'}), 400
    r = None
    for _ in range(6):
        code = ''.join(secrets.choice(CODE_CHARS) for _ in range(6))
        try:
            r = get_db().table("families").insert({"name": name, "invite_code": code, "created_by": g.current_user}).execute()
            break
        except Exception: r = None
    if not r: return jsonify({'status': 'error', 'message': 'Try again.'}), 500
    get_db().table("family_members").insert({"family_id": r.data[0]['id'], "username": g.current_user, "role": "admin", "share_location": True}).execute()
    return jsonify({'status': 'success'})

@app.route('/api/family/join', methods=['POST', 'OPTIONS'])
@require_auth
def family_join():
    d = request.json or {}
    if not d.get('agreed'): return jsonify({'status': 'error', 'message': 'Tick the box to agree to share your location.'}), 400
    f = get_db().table("families").select("id").eq("invite_code", str(d.get('code', '')).strip().upper()).execute().data
    if not f: return jsonify({'status': 'error', 'message': 'Code not found.'}), 404
    if not _fam_member(f[0]['id'], g.current_user):
        get_db().table("family_members").insert({"family_id": f[0]['id'], "username": g.current_user, "share_location": True}).execute()
    return jsonify({'status': 'success'})

@app.route('/api/family/mine', methods=['POST', 'OPTIONS'])
@require_auth
def family_mine():
    mine = get_db().table("family_members").select("family_id, role, share_location").eq("username", g.current_user).execute().data or []
    if not mine: return jsonify({'status': 'success', 'families': [], 'tracker_price': FAMILY_TRACKER_PRICE})
    fids = [m['family_id'] for m in mine]; my = {m['family_id']: m for m in mine}
    fams = get_db().table("families").select("*").in_("id", fids).execute().data or []
    mem = get_db().table("family_members").select("family_id, username, role, share_location").in_("family_id", fids).order("joined_at").execute().data or []
    us = {u['username']: u for u in (get_db().table("users").select("username, name, photo").in_("username", list({m['username'] for m in mem})).execute().data or [])}
    trs = get_db().table("family_trackers").select("*").in_("family_id", fids).execute().data or []
    for f in fams:
        f['my_role'] = my[f['id']]['role']; f['my_share'] = my[f['id']]['share_location']
        f['members'] = [{"username": m['username'], "role": m['role'], "share_location": m['share_location'],
                         "name": us.get(m['username'], {}).get('name') or m['username'], "photo": us.get(m['username'], {}).get('photo')} for m in mem if m['family_id'] == f['id']]
        f['trackers'] = [{"id": t['id'], "name": t['name'], "tracker_device_id": t['tracker_device_id'], "paid_until": t.get('paid_until'), "active": _active(t)} for t in trs if t['family_id'] == f['id']]
    return jsonify({'status': 'success', 'families': fams, 'tracker_price': FAMILY_TRACKER_PRICE})

@app.route('/api/family/share', methods=['POST', 'OPTIONS'])
@require_auth
def family_share():
    d = request.json or {}
    get_db().table("family_members").update({"share_location": bool(d.get('share'))}).eq("family_id", d.get('family_id')).eq("username", g.current_user).execute()
    return jsonify({'status': 'success'})

@app.route('/api/family/leave', methods=['POST', 'OPTIONS'])
@require_auth
def family_leave():
    fid = (request.json or {}).get('family_id')
    get_db().table("family_members").delete().eq("family_id", fid).eq("username", g.current_user).execute()
    _fam_fix(fid)
    return jsonify({'status': 'success'})

@app.route('/api/family/remove_member', methods=['POST', 'OPTIONS'])
@require_auth
def family_remove_member():
    d = request.json or {}; me = _fam_member(d.get('family_id'), g.current_user)
    if not me or me['role'] != 'admin' or d.get('username') == g.current_user: return jsonify({'status': 'error', 'message': 'Admins only.'}), 403
    get_db().table("family_members").delete().eq("family_id", d['family_id']).eq("username", d.get('username')).execute()
    return jsonify({'status': 'success'})

@app.route('/api/family/tracker/add', methods=['POST', 'OPTIONS'])
@require_auth
def family_tracker_add():
    d = request.json or {}; fid = d.get('family_id')
    name = d.get('name', '').strip()[:40]; tid = d.get('tracker_device_id', '').strip()[:60]
    if not _fam_member(fid, g.current_user) or not name or not tid: return jsonify({'status': 'error', 'message': 'Add a name and the tracker ID.'}), 400
    if get_db().table("children").select("id").eq("tracker_device_id", tid).execute().data or \
       get_db().table("family_trackers").select("id").eq("tracker_device_id", tid).execute().data:
        return jsonify({'status': 'error', 'message': 'That tracker ID is already in use.'}), 400
    get_db().table("family_trackers").insert({"family_id": fid, "name": name, "tracker_device_id": tid, "added_by": g.current_user}).execute()
    return jsonify({'status': 'success'})

@app.route('/api/family/tracker/delete', methods=['POST', 'OPTIONS'])
@require_auth
def family_tracker_delete():
    t = get_db().table("family_trackers").select("id, family_id").eq("id", (request.json or {}).get('id')).execute().data
    if not t or not _fam_member(t[0]['family_id'], g.current_user): return jsonify({'status': 'error'}), 403
    get_db().table("family_trackers").delete().eq("id", t[0]['id']).execute()
    get_db().table("family_locations").delete().eq("key", 't:' + str(t[0]['id'])).execute()
    return jsonify({'status': 'success'})

@app.route('/api/family/ping', methods=['POST', 'OPTIONS'])
@require_auth
def family_ping():
    d = request.json or {}
    try:
        lat, lng = float(d['lat']), float(d['lng'])
        if not (-90 <= lat <= 90 and -180 <= lng <= 180): raise ValueError
    except Exception:
        return jsonify({'status': 'error', 'message': 'Bad position'}), 400
    if not any(m['share_location'] for m in (get_db().table("family_members").select("share_location").eq("username", g.current_user).execute().data or [])):
        return jsonify({'status': 'ignored'}), 200      # not sharing with anyone: store nothing
    bat = d.get('battery')
    _save_location('u:' + g.current_user, 'phone', lat, lng, _kmh(d.get('speed'), 3.6), int(bat) if isinstance(bat, (int, float)) else None, d.get('accuracy'))
    return jsonify({'status': 'success'})

@app.route('/api/family/map', methods=['POST', 'OPTIONS'])
@require_auth
def family_map():
    mine = get_db().table("family_members").select("family_id").eq("username", g.current_user).execute().data or []
    if not mine: return jsonify({'status': 'success', 'people': []})
    fids = [m['family_id'] for m in mine]
    fams = {f['id']: f['name'] for f in (get_db().table("families").select("id, name").in_("id", fids).execute().data or [])}
    mem = get_db().table("family_members").select("family_id, username, share_location").in_("family_id", fids).execute().data or []
    us = {u['username']: u for u in (get_db().table("users").select("username, name, photo").in_("username", list({m['username'] for m in mem})).execute().data or [])}
    trs = get_db().table("family_trackers").select("*").in_("family_id", fids).execute().data or []
    keys = ['u:' + m['username'] for m in mem if m['share_location']] + ['t:' + str(t['id']) for t in trs if _active(t)]
    locs = {l['key']: l for l in (get_db().table("family_locations").select("*").in_("key", keys).execute().data or [])} if keys else {}
    out, seen = [], set()
    for m in mem:
        k = 'u:' + m['username']
        if m['username'] == g.current_user or k in seen: continue
        seen.add(k); u = us.get(m['username'], {})
        out.append({"key": k, "kind": "phone", "name": u.get('name') or m['username'], "photo": u.get('photo'), "family": fams.get(m['family_id']),
                    "sharing": m['share_location'], "location": locs.get(k) if m['share_location'] else None,
                    "note": None if m['share_location'] else 'Not sharing their location'})
    for t in trs:
        act = _active(t)
        out.append({"key": 't:' + str(t['id']), "kind": "tracker", "name": t['name'], "photo": t.get('photo'), "family": fams.get(t['family_id']),
                    "sharing": True, "location": locs.get('t:' + str(t['id'])) if act else None, "note": None if act else 'Tracker not active'})
    return jsonify({'status': 'success', 'people': out})

# ---------------- route trail + no-go zones ----------------
def _can_see(key):
    if key.startswith('c:'):
        return bool(get_db().table("children").select("id").eq("id", key[2:]).eq("parent_username", g.current_user).execute().data)
    mine = [m['family_id'] for m in (get_db().table("family_members").select("family_id").eq("username", g.current_user).execute().data or [])]
    if not mine: return False
    if key.startswith('u:'):
        if key[2:] == g.current_user: return True
        return bool(get_db().table("family_members").select("username").eq("username", key[2:]).eq("share_location", True).in_("family_id", mine).execute().data)
    if key.startswith('t:'):
        t = get_db().table("family_trackers").select("family_id, plan, paid_until").eq("id", key[2:]).execute().data
        return bool(t and t[0]['family_id'] in mine and _active(t[0]))
    return False

@app.route('/api/trail', methods=['POST', 'OPTIONS'])
@require_auth
def route_trail():
    d = request.json or {}; key = str(d.get('key', ''))
    if not _can_see(key): return jsonify({'status': 'error', 'points': []}), 403
    hrs = max(1, min(int(d.get('hours') or 3), 12))
    r = get_db().table("location_trail").select("lat, lng, speed, ts").eq("key", key).gte("ts", (_now() - timedelta(hours=hrs)).isoformat()).order("ts").limit(600).execute().data or []
    return jsonify({'status': 'success', 'points': r})

@app.route('/api/zones/list', methods=['POST', 'OPTIONS'])
@require_auth
@require_role('general')
def zones_list():
    r = get_db().table("child_zones").select("*").eq("parent_username", g.current_user).execute().data or []
    return jsonify({'status': 'success', 'zones': r})

@app.route('/api/zones/add', methods=['POST', 'OPTIONS'])
@require_auth
@require_role('general')
def zones_add():
    d = request.json or {}
    try: lat, lng, rad = float(d['lat']), float(d['lng']), max(50, min(int(d.get('radius') or 200), 3000))
    except Exception: return jsonify({'status': 'error', 'message': 'Bad position.'}), 400
    ids = [i for i in (d.get('child_ids') or [])][:20]
    mine = {c['id'] for c in (get_db().table("children").select("id").eq("parent_username", g.current_user).execute().data or [])}
    rows = [{"child_id": i, "parent_username": g.current_user, "name": str(d.get('name') or 'No-go zone')[:50], "lat": lat, "lng": lng, "radius": rad} for i in ids if i in mine]
    if not rows: return jsonify({'status': 'error', 'message': 'Choose a child.'}), 400
    get_db().table("child_zones").insert(rows).execute()
    return jsonify({'status': 'success'})

@app.route('/api/zones/delete', methods=['POST', 'OPTIONS'])
@require_auth
@require_role('general')
def zones_delete():
    get_db().table("child_zones").delete().eq("id", (request.json or {}).get('id')).eq("parent_username", g.current_user).execute()
    return jsonify({'status': 'success'})

# ---------------- billing, student cards, printing ----------------

def _now(): return datetime.now(SA_TIMEZONE)

def _dt(s):
    try: return datetime.fromisoformat(str(s).replace('Z', '+00:00'))
    except Exception: return None

def _active(ch, tracker=False):
    pu = _dt(ch.get('paid_until')) if ch.get('paid_until') else None
    if not pu or not ch.get('plan') or pu <= _now(): return False
    return ch['plan'] == 'card_tracker' if tracker else True

def _print_state(child_ids):
    if not child_ids: return {}
    rows = get_db().table("card_print_requests").select("child_id, status, printed_at, requested_at").in_("child_id", child_ids).order("requested_at", desc=True).execute().data or []
    out = {}
    for r in rows: out.setdefault(r['child_id'], r)      # newest row per child
    return out

def _ensure_print_request(child_id, parent_u, payment_id=None):
    if not get_db().table("card_print_requests").select("id").eq("child_id", child_id).limit(1).execute().data:
        get_db().table("card_print_requests").insert({"child_id": child_id, "parent_username": parent_u, "status": "requested", "payment_id": payment_id}).execute()

def _extend(child_id, plan, days=PLAN_DAYS, payment_id=None):
    c = get_db().table("children").select("parent_username, plan, paid_until").eq("id", child_id).execute().data
    if not c: return
    c = c[0]; base = _now()
    if _active(c):
        base = _dt(c['paid_until'])
    get_db().table("children").update({"plan": plan, "paid_until": (base + timedelta(days=days)).isoformat()}).eq("id", child_id).execute()
    _ensure_print_request(child_id, c['parent_username'], payment_id)

def _activate_payment(p, method):
    if p.get('status') == 'paid': return
    for it in (p.get('items') or []):
        if it.get('tracker_id'): _extend_tracker(it['tracker_id'], PLAN_DAYS)
        else: _extend(it['child_id'], it['plan'], PLAN_DAYS, p['id'])
    get_db().table("payments").update({"status": "paid", "paid_at": current_sa_time(), "method": method}).eq("id", p['id']).execute()
    notify_parent(p['parent_username'], "Payment received", f"We received <b>R{p['amount']}</b> (ref {_h(p['reference'])}). Your student card is active. Print it at a Safe Drive printing station.")

def _pf_sig(pairs):
    s = '&'.join(f"{k}={urllib.parse.quote_plus(str(v).strip())}" for k, v in pairs if str(v).strip() != '')
    pp = os.getenv('PAYFAST_PASSPHRASE')
    if pp: s += '&passphrase=' + urllib.parse.quote_plus(pp.strip())
    return hashlib.md5(s.encode()).hexdigest()

@app.route('/api/billing/checkout', methods=['POST', 'OPTIONS'])
@require_auth
@require_role('general')
def billing_checkout():
    items = (request.json or {}).get('items') or []
    clean, total = [], 0
    for it in items:
        if it.get('tracker_id'):
            t = get_db().table("family_trackers").select("id, name, family_id").eq("id", it['tracker_id']).execute().data
            if not t or not _fam_member(t[0]['family_id'], g.current_user): return jsonify({'status': 'error', 'message': 'Invalid tracker.'}), 400
            clean.append({"tracker_id": t[0]['id'], "name": t[0]['name'], "plan": "tracker", "amount": FAMILY_TRACKER_PRICE}); total += FAMILY_TRACKER_PRICE
            continue
        plan = it.get('plan')
        c = get_db().table("children").select("id, name, verify_status").eq("id", it.get('child_id')).eq("parent_username", g.current_user).execute().data
        if plan not in PLANS or not c: return jsonify({'status': 'error', 'message': 'Invalid selection.'}), 400
        if c[0].get('verify_status') != 'verified': return jsonify({'status': 'error', 'message': f"Wait until the school confirms {c[0]['name']} before paying."}), 400
        clean.append({"child_id": c[0]['id'], "name": c[0]['name'], "plan": plan, "amount": PLANS[plan]}); total += PLANS[plan]
    if not clean: return jsonify({'status': 'error', 'message': 'Choose at least one child.'}), 400
    ref = 'SD-' + secrets.token_hex(4).upper()
    get_db().table("payments").insert({"reference": ref, "parent_username": g.current_user, "items": clean, "amount": total, "status": "pending"}).execute()
    mid, mkey = os.getenv('PAYFAST_MERCHANT_ID'), os.getenv('PAYFAST_MERCHANT_KEY')
    if mid and mkey:
        base = os.getenv('APP_BASE_URL', request.host_url.rstrip('/'))
        u = get_db().table("users").select("name, email").eq("username", g.current_user).execute().data[0]
        pairs = [("merchant_id", mid), ("merchant_key", mkey), ("return_url", base + "/parent_dashboard.html"), ("cancel_url", base + "/parent_dashboard.html"),
                 ("notify_url", base + "/api/billing/itn"), ("name_first", (u.get('name') or 'Parent').split(' ')[0]), ("email_address", u.get('email') or ''),
                 ("m_payment_id", ref), ("amount", f"{total:.2f}"), ("item_name", "Safe Drive student card")]
        pairs.append(("signature", _pf_sig(pairs)))
        url = "https://sandbox.payfast.co.za/eng/process" if os.getenv('PAYFAST_SANDBOX') == '1' else "https://www.payfast.co.za/eng/process"
        return jsonify({'status': 'success', 'mode': 'payfast', 'url': url, 'fields': pairs, 'reference': ref})
    return jsonify({'status': 'success', 'mode': 'manual', 'reference': ref, 'amount': total, 'bank_details': os.getenv('BANK_DETAILS', 'Ask Safe Drive for the bank details.')})

@app.route('/api/billing/itn', methods=['POST'])
def billing_itn():
    pairs = list(request.form.items(multi=True))
    data = dict(pairs); sig = data.get('signature')
    body = [(k, v) for k, v in pairs if k != 'signature']
    if not sig or sig != _pf_sig(body): return '', 400
    p = get_db().table("payments").select("*").eq("reference", data.get('m_payment_id', '')).execute().data
    if not p: return '', 404
    p = p[0]
    try:
        if abs(float(data.get('amount_gross', 0)) - float(p['amount'])) > 0.01: return '', 400
    except ValueError: return '', 400
    if data.get('payment_status') == 'COMPLETE': _activate_payment(p, 'payfast')
    return '', 200

@app.route('/api/cards/list', methods=['POST', 'OPTIONS'])
@require_auth
@require_role('general')
def cards_list():
    kids = get_db().table("children").select("id, name, surname, grade, school_name, plan, paid_until").eq("parent_username", g.current_user).order("created_at").execute().data or []
    ps = _print_state([k['id'] for k in kids])
    for k in kids:
        k['active'] = _active(k); k['print_status'] = ps.get(k['id'], {}).get('status', 'none'); k['printed_at'] = ps.get(k['id'], {}).get('printed_at')
    return jsonify({'status': 'success', 'children': kids})

@app.route('/api/cards/live', methods=['POST', 'OPTIONS'])
@require_auth
@require_role('general')
def cards_live():
    c = get_db().table("children").select("*").eq("id", (request.json or {}).get('child_id')).eq("parent_username", g.current_user).execute().data
    if not c: return jsonify({'status': 'error', 'message': 'Not found.'}), 404
    c = c[0]
    if c.get('verify_status') != 'verified': return jsonify({'status': 'error', 'message': 'The school has not confirmed your child yet.'}), 403
    if not _active(c): return jsonify({'status': 'error', 'message': 'The card is not active. Please pay first.'}), 402
    ts = int(time.time())
    return jsonify({'status': 'success', 'code': f"SDC.{c['id']}.{ts}.{_card_sig(c['id'], ts)}", 'expires_in': 30})

@app.route('/api/station/pending', methods=['POST', 'OPTIONS'])
@require_auth
@require_role('principal')
def station_pending():
    codes = _my_codes()
    if not codes: return jsonify({'status': 'success', 'children': []})
    kids = get_db().table("children").select("id, name, surname, grade, id_last4, photo, parent_username, school_code, created_at").in_("school_code", codes).eq("verify_status", "pending").order("created_at").execute().data or []
    ps = {u['username']: u for u in (get_db().table("users").select("username, name, email").in_("username", list({k['parent_username'] for k in kids})).execute().data or [])} if kids else {}
    for k in kids: k['parent'] = ps.get(k['parent_username'], {})
    return jsonify({'status': 'success', 'children': kids})

@app.route('/api/station/verify', methods=['POST', 'OPTIONS'])
@require_auth
@require_role('principal')
def station_verify():
    d = request.json or {}
    c = get_db().table("children").select("*").eq("id", d.get('child_id')).execute().data
    if not c or c[0]['school_code'] not in _my_codes(): return jsonify({'status': 'error', 'message': 'Not your school.'}), 403
    c = c[0]
    if d.get('approve'):
        if not d.get('photo'): return jsonify({'status': 'error', 'message': 'Take a photo of the learner to verify them.'}), 400
        url = _upload_data_url(d['photo'], "verified")
        get_db().table("children").update({"verify_status": "verified", "verified_by": g.current_user, "verified_at": current_sa_time(), "verified_photo": url}).eq("id", c['id']).execute()
        notify_parent(c['parent_username'], f"{c['name']} is confirmed", f"Safe Drive staff confirmed <b>{_h(c['name'])}</b> at {_h(c.get('school_name'))}. You can now activate the student card.")
    else:
        get_db().table("children").update({"verify_status": "declined", "verified_by": g.current_user, "verified_at": current_sa_time()}).eq("id", c['id']).execute()
        notify_parent(c['parent_username'], f"{c['name']} was not confirmed", f"Safe Drive staff could not confirm <b>{_h(c['name'])}</b> at {_h(c.get('school_name'))}.")
    return jsonify({'status': 'success'})

@app.route('/api/cards/print', methods=['POST', 'OPTIONS'])
@require_auth
@require_role('general')
def cards_print():
    cid = (request.json or {}).get('child_id')
    c = get_db().table("children").select("*").eq("id", cid).eq("parent_username", g.current_user).execute().data
    if not c: return jsonify({'status': 'error', 'message': 'Not found.'}), 404
    c = c[0]
    if not _active(c): return jsonify({'status': 'error', 'message': 'The card is not paid or has expired.'}), 402
    req = get_db().table("card_print_requests").select("id, status").eq("child_id", cid).order("requested_at", desc=True).limit(1).execute().data
    if not req or req[0]['status'] != 'requested':
        return jsonify({'status': 'error', 'message': 'This card was already printed. Ask for a reprint from your dashboard.'}), 409
    done = get_db().table("card_print_requests").update({"status": "printed", "printed_at": current_sa_time()}).eq("id", req[0]['id']).eq("status", "requested").execute()
    if not done.data: return jsonify({'status': 'error', 'message': 'Already printed.'}), 409     # guards double-click / two machines
    return jsonify({'status': 'success', 'card': {"name": c['name'], "surname": c['surname'], "grade": c.get('grade'), "school": c.get('school_name'),
        "photo": c.get('photo'), "qr": c['qr_token'], "valid_until": c['paid_until']}})

@app.route('/api/cards/request_reprint', methods=['POST', 'OPTIONS'])
@require_auth
@require_role('general')
def cards_request_reprint():
    d = request.json or {}; cid = d.get('child_id')
    if not get_db().table("children").select("id").eq("id", cid).eq("parent_username", g.current_user).execute().data:
        return jsonify({'status': 'error', 'message': 'Not found.'}), 404
    req = get_db().table("card_print_requests").select("status").eq("child_id", cid).order("requested_at", desc=True).limit(1).execute().data
    if not req or req[0]['status'] not in ('printed', 'rejected'):
        return jsonify({'status': 'error', 'message': 'A reprint is not needed right now.'}), 400
    get_db().table("card_print_requests").insert({"child_id": cid, "parent_username": g.current_user, "status": "reprint_pending",
                                                  "reason": str(d.get('reason', ''))[:300]}).execute()
    return jsonify({'status': 'success', 'message': 'Request sent. An admin will review it.'})

# ---------------- admin ----------------
@app.route('/api/admin/stations/create', methods=['POST', 'OPTIONS'])
@require_auth
@require_role('admin')
def admin_create_station():
    d = request.json or {}
    u = d.get('username', '').strip().lower(); pw = d.get('password', '')
    sc = re.sub(r'\s+', '', str(d.get('school_code', ''))).upper(); sn = d.get('school_name', '').strip()
    if not re.fullmatch(r'[a-z0-9_.\-]{3,30}', u) or len(pw) < 8 or not re.fullmatch(r'[A-Z0-9\-]{3,20}', sc) or not sn:
        return jsonify({'status': 'error', 'message': 'Check: username, password (8+), school name and code (3-20 letters/numbers).'}), 400
    if get_db().table("users").select("username").eq("username", u).execute().data or get_db().table("admins").select("username").eq("username", u).execute().data:
        return jsonify({'status': 'error', 'message': 'Username already exists.'}), 400
    get_db().table("users").insert({"username": u, "password": bcrypt.hashpw(pw.encode(), bcrypt.gensalt()).decode(), "name": d.get('name', '').strip() or u,
        "email": d.get('email', '').strip(), "role": "principal", "school_code": sc, "terms_accepted_at": current_sa_time(), "terms_version": "staff"}).execute()
    if not get_db().table("schools").select("school_code").eq("school_code", sc).execute().data:
        get_db().table("schools").insert({"school_code": sc, "school_name": sn, "principal_username": u}).execute()
    get_db().table("school_staff").upsert({"username": u, "school_code": sc}).execute()
    return jsonify({'status': 'success'})

@app.route('/api/admin/children/verify', methods=['POST', 'OPTIONS'])
@require_auth
@require_role('admin')
def admin_verify_child():
    d = request.json or {}
    get_db().table("children").update({"verify_status": "verified" if d.get('approve') else "declined", "verified_by": g.current_user, "verified_at": current_sa_time()}).eq("id", d.get('child_id')).execute()
    return jsonify({'status': 'success'})

@app.route('/api/admin/overview', methods=['POST', 'OPTIONS'])
@require_auth
@require_role('admin')
def admin_overview():
    users = get_db().table("users").select("role").execute().data or []
    kids = get_db().table("children").select("plan, paid_until").execute().data or []
    ms = _now().replace(day=1, hour=0, minute=0, second=0, microsecond=0).isoformat()
    paid = get_db().table("payments").select("amount").eq("status", "paid").gte("paid_at", ms).execute().data or []
    return jsonify({'status': 'success',
        'parents': sum(1 for u in users if u['role'] == 'general'), 'stations': sum(1 for u in users if u['role'] == 'principal'),
        'children': len(kids), 'active_cards': sum(1 for k in kids if _active(k)), 'active_trackers': sum(1 for k in kids if _active(k, True)),
        'revenue_month': sum(float(p['amount']) for p in paid),
        'pending_payments': len(get_db().table("payments").select("id").eq("status", "pending").execute().data or []),
        'reprints_waiting': len(get_db().table("card_print_requests").select("id").eq("status", "reprint_pending").execute().data or []),
        'groups': len(get_db().table("communities").select("id").execute().data or [])})

@app.route('/api/admin/payments', methods=['POST', 'OPTIONS'])
@require_auth
@require_role('admin')
def admin_payments():
    r = get_db().table("payments").select("*").order("created_at", desc=True).limit(200).execute().data or []
    return jsonify({'status': 'success', 'payments': r})

@app.route('/api/admin/payments/mark_paid', methods=['POST', 'OPTIONS'])
@require_auth
@require_role('admin')
def admin_mark_paid():
    p = get_db().table("payments").select("*").eq("id", (request.json or {}).get('id')).execute().data
    if not p: return jsonify({'status': 'error', 'message': 'Not found'}), 404
    _activate_payment(p[0], 'manual')
    return jsonify({'status': 'success'})

@app.route('/api/admin/print_requests', methods=['POST', 'OPTIONS'])
@require_auth
@require_role('admin')
def admin_print_requests():
    rows = get_db().table("card_print_requests").select("*").order("requested_at", desc=True).limit(300).execute().data or []
    ids = list({r['child_id'] for r in rows})
    ch = {c['id']: c for c in (get_db().table("children").select("id, name, surname, grade, school_name").in_("id", ids).execute().data or [])} if ids else {}
    for r in rows: r['child'] = ch.get(r['child_id'])
    return jsonify({'status': 'success', 'requests': rows})

@app.route('/api/admin/print/decide', methods=['POST', 'OPTIONS'])
@require_auth
@require_role('admin')
def admin_print_decide():
    d = request.json or {}
    new = 'requested' if d.get('approve') else 'rejected'      # approved = the parent can print once more
    r = get_db().table("card_print_requests").update({"status": new, "decided_by": g.current_user, "decided_at": current_sa_time()}).eq("id", d.get('id')).eq("status", "reprint_pending").execute()
    return jsonify({'status': 'success' if r.data else 'error'})

@app.route('/api/admin/children/set_plan', methods=['POST', 'OPTIONS'])
@require_auth
@require_role('admin')
def admin_set_plan():
    d = request.json or {}
    if d.get('plan') not in PLANS: return jsonify({'status': 'error', 'message': 'Bad plan'}), 400
    _extend(d.get('child_id'), d['plan'], max(1, min(int(d.get('days') or 30), 366)))
    return jsonify({'status': 'success'})


@app.route('/api/admin/users', methods=['GET', 'POST', 'OPTIONS'])
@require_auth
@require_role('admin')
def admin_get_users():
    try:
        users = get_db().table("users").select("username, name, email, role, school_code, photo, created_at").execute().data or []
        schools = get_db().table("schools").select("school_code, school_name, principal_username").execute().data or []
        by_p = {s['principal_username']: s for s in schools}
        stations = []
        by_c = {s['school_code']: s for s in schools}
        for p in [u for u in users if u['role'] == 'principal']:
            p = dict(p); p['school_name'] = by_c.get(p.get('school_code'), by_p.get(p['username'], {})).get('school_name', 'N/A'); stations.append(p)
        kids = get_db().table("children").select("id, name, surname, grade, school_name, parent_username, tracker_device_id, plan, paid_until, verify_status, created_at").execute().data or []
        return jsonify({'status': 'success', 'principals': stations,
                        'general_users': [u for u in users if u['role'] == 'general'], 'children': kids,
                        'communities': get_db().table("communities").select("id, name, town, province, created_by, created_at").execute().data or []})
    except Exception as e:
        return jsonify({'status': 'error', 'message': str(e)}), 500

@app.route('/api/admin/delete_user', methods=['POST', 'OPTIONS'])
@require_auth
@require_role('admin')
def admin_delete_user():
    u = (request.json or {}).get('username')
    if not u: return jsonify({'status': 'error', 'message': 'Missing username'}), 400
    r = get_db().table("users").select("role").eq("username", u).execute()
    if not r.data: return jsonify({'status': 'error', 'message': 'User not found'}), 404
    if r.data[0]['role'] == 'principal':
        get_db().table("schools").delete().eq("principal_username", u).execute()
    get_db().table("users").delete().eq("username", u).execute()
    return jsonify({'status': 'success'})

@app.route('/api/admin/delete_group', methods=['POST', 'OPTIONS'])
@require_auth
@require_role('admin')
def admin_delete_group():
    get_db().table("communities").delete().eq("id", (request.json or {}).get('id')).execute()
    return jsonify({'status': 'success'})

@app.route('/api/admin/cleanup_expired', methods=['POST', 'OPTIONS'])
@require_auth
@require_role('admin')
def cleanup_expired():
    now = datetime.now(SA_TIMEZONE).isoformat()
    for t in ("pending_signups", "password_reset_codes"):
        get_db().table(t).delete().lt("expires_at", now).execute()
    return jsonify({'status': 'success'})

from werkzeug.exceptions import HTTPException
@app.errorhandler(Exception)
def on_error(e):
    if isinstance(e, HTTPException): return e
    import traceback; traceback.print_exc()          # full error shows in the Render log
    if request.path.startswith('/api/'):
        return jsonify({'status': 'error', 'message': 'Server error: ' + str(e)[:200]}), 500
    return 'Server error', 500

if __name__ == '__main__':
    port = int(os.environ.get("PORT", 5000))
    print(f"Safe Drive backend on port {port}")
    serve(app, host='0.0.0.0', port=port, threads=8)
