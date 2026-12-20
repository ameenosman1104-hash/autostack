from flask import Flask, send_from_directory
from flask_login import LoginManager
import os, secrets

login_manager = LoginManager()
login_manager.login_view = "auth.login"
login_manager.login_message = "Please log in to access this page."
login_manager.login_message_category = "warning"


def _env_flag(name, default=False):
    """Read a true/false environment setting. Anything other than a known value stops startup."""
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    value = raw.strip().lower()
    if value in ("1", "true", "yes", "on"):
        return True
    if value in ("0", "false", "no", "off"):
        return False
    raise ValueError(f"{name} must be one of: 1, 0, true, false, yes, no, on, off (got {raw!r})")


def create_app():
    app = Flask(__name__)
    from .session_key import load_session_key
    app.secret_key = load_session_key()
    # Browsers will not send a secure cookie over plain HTTP, so local HTTP development leaves it off. Render
    # (which sets RENDER and serves only HTTPS) turns it on by default; SESSION_COOKIE_SECURE overrides either way.
    secure_cookies = _env_flag("SESSION_COOKIE_SECURE", default=bool(os.environ.get("RENDER", "").strip()))
    app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
                      SESSION_COOKIE_SECURE=secure_cookies, REMEMBER_COOKIE_SECURE=secure_cookies)

    from flask_wtf.csrf import CSRFProtect
    csrf = CSRFProtect(app)
    app.config["MAX_CONTENT_LENGTH"] = 10 * 1024 * 1024
    login_manager.init_app(app)

    from .main_db import init_main_db
    init_main_db()
    from .google_auth import init_google
    init_google(app)
    from .gmail_oauth import init_gmail_oauth
    init_gmail_oauth(app)
    from .excel_oauth import init_excel_oauth
    init_excel_oauth(app)

    # Start background auto-sync worker
    try:
        from .services.auto_sync import start_background_sync
        start_background_sync(app)
    except Exception as e:
        print(f"[WARNING] Auto-sync worker failed to start: {e}")

    from .auth    import auth_bp
    from .admin   import admin_bp
    from .routes.dashboard      import dashboard_bp
    from .routes.inventory      import inventory_bp
    from .routes.purchase_orders import po_bp
    from .routes.customers      import customers_bp
    from .routes.debtors        import debtors_bp
    from .routes.settings       import settings_bp
    from .routes.notifications  import notifications_bp
    from .routes.help           import help_bp
    from .routes.reports        import reports_bp
    from .routes.recycle_bin    import recycle_bp
    from .routes.pos            import pos_bp
    from .routes.local_file_sync_api import bp as local_file_sync_bp
    from .routes.data_sources_api import bp as data_sources_bp
    from .routes.ai_insights import ai_insights_bp
    from .routes.autostack_ai import autostack_ai_bp
    from .routes.supplier_invoices import supplier_invoices_bp
    from .routes.quotations import quotations_bp
    from .routes.job_cards import job_cards_bp
    from .routes.workshop_history import workshop_bp
    from .routes.service_catalogue import service_catalogue_bp
    from .routes.cashup import cashup_bp

    app.register_blueprint(auth_bp)
    from .account_security import bp as account_security_bp
    app.register_blueprint(account_security_bp)
    app.register_blueprint(admin_bp,       url_prefix="/admin")
    app.register_blueprint(dashboard_bp)
    app.register_blueprint(inventory_bp,   url_prefix="/inventory")
    app.register_blueprint(po_bp,          url_prefix="/purchase-orders")
    app.register_blueprint(customers_bp,   url_prefix="/customers")
    app.register_blueprint(debtors_bp,     url_prefix="/debtors")
    app.register_blueprint(settings_bp,    url_prefix="/settings")
    app.register_blueprint(notifications_bp, url_prefix="/notifications")
    app.register_blueprint(help_bp)
    app.register_blueprint(reports_bp,     url_prefix="/reports")
    app.register_blueprint(recycle_bp,     url_prefix="/recycle-bin")
    app.register_blueprint(pos_bp,         url_prefix="/pos")
    app.register_blueprint(supplier_invoices_bp)
    app.register_blueprint(quotations_bp, url_prefix="/quotations")
    app.register_blueprint(job_cards_bp, url_prefix="/jobs")
    app.register_blueprint(workshop_bp, url_prefix="/vehicles")
    app.register_blueprint(service_catalogue_bp)
    app.register_blueprint(cashup_bp)
    app.register_blueprint(local_file_sync_bp)
    app.register_blueprint(data_sources_bp)
    app.register_blueprint(ai_insights_bp)
    app.register_blueprint(autostack_ai_bp)

    # Device upload endpoints authenticate only with the X-Pairing-Token header and never read the
    # session cookie, so a cross-site request cannot act on a browser login through them. These two
    # views are the only exemptions. Browser endpoints (including pairing) stay protected by CSRF.
    csrf.exempt(app.view_functions["local_file_sync_api.upload_snapshot"])
    csrf.exempt(app.view_functions["data_sources_api.upload_snapshot"])

    # Expose enumerate to Jinja2 templates
    app.jinja_env.globals['enumerate'] = enumerate

    # Serve PWA files from root scope with proper headers
    @app.route('/sw.js')
    def sw():
        response = send_from_directory(app.static_folder, 'sw.js',
                                       mimetype='application/javascript')
        # Service worker should not be cached heavily (check for updates regularly)
        response.cache_control.max_age = 3600  # 1 hour
        response.cache_control.public = True
        response.headers['X-Content-Type-Options'] = 'nosniff'
        return response

    @app.route('/manifest.json')
    def manifest():
        response = send_from_directory(app.static_folder, 'manifest.json',
                                       mimetype='application/manifest+json')
        # Manifest should be revalidated frequently
        response.cache_control.max_age = 3600  # 1 hour
        response.cache_control.public = True
        response.headers['X-Content-Type-Options'] = 'nosniff'
        return response

    @app.after_request
    def protect_private_responses(response):
        from flask import request
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "SAMEORIGIN"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        if request.endpoint != "static":
            response.headers["Cache-Control"] = "no-store, private"
        return response

    return app
