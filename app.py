import os
from flask import Flask, jsonify, render_template, request, url_for
from dotenv import load_dotenv
from flask_wtf.csrf import CSRFError
from werkzeug.middleware.proxy_fix import ProxyFix

load_dotenv()

from config import Config
from extensions import db, login_manager, csrf, limiter, LIMITER_AVAILABLE
from models import (
    AdminUser, AssociatedWith, BaceProperty, Campaign, Course, Festival,
    LiveToGivePurpose, PreachingCenter, PreachingCenterPurpose, SevaType,
)
import public_cache
from utils import HIGH_VALUE_PAN_THRESHOLD, format_inr, normalize_phone, to_ist, receipt_access_token, mask_pan


def create_app(test_config=None, serving=None):
    """test_config lets the test suite (see tests/conftest.py) point the app
    at an in-memory database and disable CSRF before db.init_app() /
    db.create_all() run, instead of only being able to override config
    after the real database file has already been created.

    serving=False is for processes that build an app only to get an
    application context -- db_deploy.py running migrations as Render's
    pre-deploy command, chiefly. Those never answer an HTTP request, so the
    live-traffic guards below (Razorpay configured, rate limiting
    installed) must not apply to them: enforcing those during pre-deploy
    meant a database that was otherwise perfectly fine could not be
    migrated at all until payment credentials happened to be set, which
    breaks the exact bootstrap path render.yaml documents (create the
    service, deploy, then add secrets).

    Left as None, it reads the MIGRATIONS_ONLY environment variable
    instead. That indirection is needed because this module creates an app
    at import time (`app = create_app()` at the bottom -- gunicorn's
    `app:app` entry point needs a real WSGI object there). So merely doing
    `from app import create_app`, as db_deploy.py does, already runs one
    default-argument create_app() before the caller gets a chance to pass
    anything: setting MIGRATIONS_ONLY=1 before that import is the only way
    to opt that first call out of the guards."""
    if serving is None:
        serving = os.environ.get("MIGRATIONS_ONLY", "").strip().lower() not in ("1", "true", "yes")

    app = Flask(__name__)
    app.config.from_object(Config)
    if test_config:
        app.config.update(test_config)
    app.config["RAZORPAY_ENABLED"] = bool(
        app.config.get("RAZORPAY_KEY_ID") and app.config.get("RAZORPAY_KEY_SECRET")
    )

    if app.config.get("IS_PRODUCTION") and not app.config.get("TESTING"):
        # SECRET_KEY falls back to a placeholder that is committed to this
        # repo in plain sight (config.py). In production that placeholder
        # would mean anyone reading the source could forge session cookies
        # and CSRF tokens -- and, since receipt download tokens are derived
        # from the same key (utils.receipt_access_token), compute a valid
        # receipt link for every donation and read every donor's name,
        # address and PAN.
        #
        # render.yaml already sets this with generateValue: true, so this
        # should never fire on the intended deployment path -- it's here
        # for the misconfigured one. Refusing to boot is deliberate: it
        # fails the *deploy* while the previous version keeps serving,
        # which is far better than silently coming up insecure.
        if app.config.get("SECRET_KEY") in (None, "", "dev-secret-change-me"):
            raise RuntimeError(
                "SECRET_KEY is unset or still the development placeholder, and "
                "FLASK_ENV/ENV says production. Set SECRET_KEY to a long random "
                "value (e.g. `python -c \"import secrets; print(secrets.token_hex(32))\"`) "
                "before deploying -- sessions, CSRF tokens and receipt download "
                "links are all signed with it."
            )
        # Only for a process that will actually serve donors -- see the
        # `serving` argument in this function's docstring. A failed
        # *deploy* is the right outcome for a web dyno that would come up
        # offering demo payments or no rate limiting; it is the wrong
        # outcome for a migration run, which touches neither.
        if serving:
            if not app.config["RAZORPAY_ENABLED"]:
                raise RuntimeError(
                    "Razorpay credentials are required in production; refusing to enable demo payments."
                )
            if not LIMITER_AVAILABLE:
                raise RuntimeError("Flask-Limiter is required in production.")

    if app.config.get("IS_PRODUCTION"):
        # Render (and most PaaS hosts) puts a reverse proxy in front of the
        # app -- without this, request.remote_addr is the proxy's own IP
        # for every single visitor, which would make IP-based rate limiting
        # below apply to everyone as one shared bucket instead of per
        # visitor, and could also confuse the Secure-cookie/HTTPS detection
        # used by SESSION_COOKIE_SECURE. x_for=1/x_proto=1 trusts exactly
        # one hop, matching a typical single-reverse-proxy deployment.
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)

    if not LIMITER_AVAILABLE:
        app.logger.warning(
            "Flask-Limiter isn't installed -- the public donation API has no "
            "rate limiting. Run `pip install -r requirements.txt` to enable it."
        )

    # Security headers (HSTS, clickjacking/X-Frame-Options, MIME-sniffing/
    # X-Content-Type-Options, Referrer-Policy, Content-Security-Policy) --
    # only in production, since force_https would redirect-loop local
    # http://localhost dev. The CSP allow-list below is deliberately an
    # exact match for every external resource this app's templates actually
    # load (checked via grep, not guessed) -- Bootstrap/Chart.js from
    # jsdelivr, Google Fonts, and Razorpay's checkout script/iframe/API.
    # Guarded the same way as Sentry/Flask-Migrate above.
    if app.config.get("IS_PRODUCTION"):
        try:
            from flask_talisman import Talisman

            csp = {
                "default-src": "'self'",
                # 'unsafe-inline' is needed for the inline <script> blocks
                # (donate.html's fetch()-based checkout flow) and the many
                # inline style="..." attributes across the admin templates --
                # a full nonce-based rewrite is a bigger job than this pass.
                "script-src": [
                    "'self'", "'unsafe-inline'",
                    "https://cdn.jsdelivr.net", "https://checkout.razorpay.com",
                ],
                "style-src": [
                    "'self'", "'unsafe-inline'",
                    "https://cdn.jsdelivr.net", "https://fonts.googleapis.com",
                ],
                "font-src": ["'self'", "https://fonts.gstatic.com", "https://cdn.jsdelivr.net", "data:"],
                # Razorpay's checkout widget draws payment-method/bank/UPI-app
                # icons from its own CDN subdomains directly onto the page
                # (not just inside the checkout.razorpay.com iframe, which
                # would be governed by Razorpay's own CSP, not ours) --
                # missing here means those icons/logos silently fail to load
                # rather than breaking anything outright, but it's exactly
                # the kind of gap worth closing given how much of Razorpay's
                # widget behavior isn't independently visible to us.
                "img-src": ["'self'", "data:", "https://*.razorpay.com"],
                # Razorpay's checkout.js -- loaded from checkout.razorpay.com
                # itself, per script-src above -- makes its own XHR/fetch
                # calls back to Razorpay's API for order validation, method
                # detection, telemetry, etc. api.razorpay.com and
                # lumberjack.razorpay.com were already allowed, but
                # checkout.razorpay.com itself was not -- a real gap where a
                # call to its own origin would be silently blocked by CSP,
                # surfacing as a thrown/rejected fetch with no useful message
                # (different browsers enforce and report CSP violations with
                # different strictness/timing, which is a plausible explanation
                # for a failure that reproduces in one browser and not another
                # given otherwise-identical code). Widened to *.razorpay.com
                # here and in img-src above rather than enumerating each
                # subdomain individually -- we already fully trust this
                # domain for script execution and iframe embedding below, so
                # extending that trust to its own subdomains for read-only
                # resource/XHR access is proportionate, not a meaningfully
                # larger attack surface.
                "connect-src": ["'self'", "https://*.razorpay.com"],
                # The actual payment popup/iframe.
                "frame-src": ["https://api.razorpay.com", "https://checkout.razorpay.com"],
            }
            Talisman(
                app,
                force_https=True,
                strict_transport_security=True,
                frame_options="SAMEORIGIN",
                referrer_policy="strict-origin-when-cross-origin",
                content_security_policy=csp if app.config.get("CONTENT_SECURITY_POLICY_ENABLED") else None,
                # CSP report-only would be safer to roll out blind, but
                # Talisman applies it directly -- test the actual donation
                # form + Razorpay checkout after your first deploy with this
                # enabled (see README "Security headers"), and flip
                # CONTENT_SECURITY_POLICY_ENABLED=false if anything's blocked.
            )
        except ImportError:
            app.logger.warning(
                "Flask-Talisman isn't installed -- security headers "
                "(CSP/HSTS/etc.) are off. Run `pip install -r requirements.txt` "
                "to enable them."
            )

    # Error monitoring -- no-op unless SENTRY_DSN is set (see README "Error
    # monitoring"). Guarded so a missing sentry-sdk package degrades to
    # "monitoring off" with a log line instead of crashing the app.
    if app.config.get("SENTRY_DSN"):
        try:
            import sentry_sdk
            from sentry_sdk.integrations.flask import FlaskIntegration

            sentry_sdk.init(
                dsn=app.config["SENTRY_DSN"],
                integrations=[FlaskIntegration()],
                traces_sample_rate=0.1,
                environment="production" if app.config.get("IS_PRODUCTION") else "development",
            )
        except ImportError:
            app.logger.warning(
                "SENTRY_DSN is set but sentry-sdk isn't installed -- "
                "run `pip install -r requirements.txt` to enable error monitoring."
            )

    os.makedirs(os.path.join(app.root_path, "instance"), exist_ok=True)

    db.init_app(app)
    public_cache.invalidate_all()
    public_cache.register_invalidation_listeners((
        Campaign, LiveToGivePurpose, AssociatedWith, PreachingCenter,
        PreachingCenterPurpose, Festival, SevaType, BaceProperty, Course,
    ))
    login_manager.init_app(app)
    csrf.init_app(app)
    limiter.init_app(app)

    # Schema migrations (Alembic via Flask-Migrate) -- see README "Database
    # migrations" for the flask db init/migrate/upgrade workflow. Guarded
    # the same way as Sentry above so this dev environment (which doesn't
    # have Flask-Migrate installed) still runs; a real deployment that's
    # run `pip install -r requirements.txt` will always have it.
    try:
        from flask_migrate import Migrate

        Migrate(app, db)
    except ImportError:
        pass

    # Indian-style digit grouping (12,34,567 instead of 1,234,567) for
    # rupee amounts everywhere in the templates. Usage: {{ amount | inr }}
    app.jinja_env.filters["inr"] = format_inr

    # Every stored timestamp is naive UTC (datetime.datetime.utcnow()) --
    # this converts to naive IST for display, so donation/activity/audit
    # times shown to a Delhi-based temple office actually match the clock
    # on their wall. Usage: {{ (d.donation_date | to_ist).strftime(...) }}
    # -- chainable on an optional column since to_ist(None) is None.
    app.jinja_env.filters["to_ist"] = to_ist

    # QA report REG-029: mask a PAN down to its last 4 characters for
    # list-style views where every donor's PAN would otherwise be visible
    # at once. Usage: {{ d.pan | mask_pan }}
    app.jinja_env.filters["mask_pan"] = mask_pan

    # Receipt download links need a signed token (see
    # utils.receipt_access_token) -- exposed to templates so every link is
    # built the same way:
    #   url_for('public.download_receipt', donation_id=d.id, t=receipt_token(d.id))
    # Admin templates could omit it (an authenticated admin is allowed
    # through regardless) but include it anyway, so there's exactly one
    # correct pattern to copy rather than two that differ by context.
    app.jinja_env.globals["receipt_token"] = lambda donation_id: receipt_access_token(
        donation_id, app.config["SECRET_KEY"]
    )

    # Lets admin templates gate PAN/Address display on the same rule
    # receipts already use (Donation.effective_is_80g or amount above this
    # threshold) without a second hardcoded copy of the number -- see
    # templates/admin/donations.html's "Full details" modal.
    app.jinja_env.globals["HIGH_VALUE_PAN_THRESHOLD"] = HIGH_VALUE_PAN_THRESHOLD

    # Automatic mtime-based cache-busting for static files (style.css, JS, etc.)
    # so Cloudflare / browser 7-day caches update immediately after a deploy
    # without needing manual ?v= bumps. Cached in memory per filename so we
    # never stat the disk on every request.
    _static_mtime_cache = {}

    def static_url(filename, **values):
        mtime = _static_mtime_cache.get(filename)
        if mtime is None:
            full_path = os.path.join(app.static_folder, filename)
            try:
                mtime = int(os.path.getmtime(full_path))
            except OSError:
                mtime = 0
            _static_mtime_cache[filename] = mtime
        if mtime:
            values.setdefault("v", mtime)
        return url_for("static", filename=filename, **values)

    app.jinja_env.globals["static_url"] = static_url

    @login_manager.user_loader
    def load_user(user_id):
        return AdminUser.query.get(int(user_id))

    @app.context_processor
    def inject_org():
        # Makes org_name and the public-facing About Us/contact footer
        # details available in every template (e.g. the shared header/
        # footer in base.html) without each view needing to pass them.
        contact_phone = app.config["ORG_CONTACT_PHONE"]
        # wa.me needs a plain digits-only number with country code and no
        # "+"/spaces -- normalize_phone() strips it down to 10 digits, so
        # we just prefix "91" back on for the click-to-WhatsApp link.
        contact_phone_digits = normalize_phone(contact_phone)
        contact_whatsapp_number = (
            f"91{contact_phone_digits}" if len(contact_phone_digits) == 10 else contact_phone_digits
        )
        return {
            "org_name": app.config["ORG_NAME"],
            "org_about_text": app.config["ORG_ABOUT_TEXT"],
            "org_contact_address": app.config["ORG_CONTACT_ADDRESS"],
            "org_contact_email": app.config["ORG_CONTACT_EMAIL"],
            "org_contact_phone": contact_phone,
            "org_contact_whatsapp_number": contact_whatsapp_number,
            # The public header lists only live collection links.  Because
            # this comes from the database, a newly-created center appears
            # automatically without another template or deployment change.
            "public_preaching_centers": _public_preaching_centers(),
        }

    def _load_public_preaching_centers():
        rows = PreachingCenter.query.filter_by(is_active=True).order_by(PreachingCenter.name).all()
        return tuple(
            public_cache.PreachingCenterSnap(
                id=c.id, name=c.name, slug=c.slug, is_active=bool(c.is_active)
            )
            for c in rows
        )

    def _public_preaching_centers():
        """Active centers for the public header dropdown.

        Skipped on admin pages (they never show it) and fail-safe: this runs
        on every template render, including the error pages, so a database
        hiccup here must not turn a 500 page into a second 500.
        """
        if request.blueprint == "admin":
            return []
        try:
            return public_cache.get_or_load("public_preaching_centers", _load_public_preaching_centers)
        except Exception:
            db.session.rollback()
            app.logger.exception("Could not load preaching centers for the site header")
            return []

    @app.errorhandler(CSRFError)
    def handle_csrf_error(e):
        # The donation form and admin forms both submit here. JSON API
        # callers (the fetch() calls on the donation page) need a JSON
        # error back, not Flask-WTF's default HTML error page.
        if request.path.startswith("/api/"):
            return jsonify({"error": "Security check failed. Please refresh the page and try again."}), 400
        return render_template("csrf_error.html", reason=e.description), 400

    @app.get("/healthz")
    def healthz():
        """A deliberately cheap liveness probe for Render.

        Do not query Postgres or call another service here: Render probes this
        endpoint every few seconds and restarts the instance after sustained
        probe failures.  A database outage should be visible to monitoring,
        but must not turn every health probe into a restart loop.
        """
        return "", 204

    @app.errorhandler(404)
    def handle_404(e):
        if request.path.startswith("/api/"):
            return jsonify({"error": "Not found."}), 404
        return render_template("404.html"), 404

    @app.errorhandler(500)
    def handle_500(e):
        # Roll back the DB session first -- if the error came from a failed
        # query/commit, the session is left in an unusable state and
        # rendering 500.html (which itself touches the DB indirectly via
        # url_for/context processors, though not the DB directly) or any
        # request after this one would otherwise keep failing too.
        db.session.rollback()
        if request.path.startswith("/api/"):
            return jsonify({"error": "Something went wrong on our end. Please try again shortly."}), 500
        return render_template("500.html"), 500

    from public import bp as public_bp
    from admin import bp as admin_bp, _bace_student_search_label
    from donor_portal import bp as donor_bp

    app.register_blueprint(public_bp)
    app.register_blueprint(admin_bp)
    app.register_blueprint(donor_bp)

    # Lets templates/admin/bace_payments.html build its student search
    # datalist options (name -- phone -- email (property)) with the exact
    # same string admin.py's "Record as rent payment" quick-link uses to
    # pre-fill that same field -- one function, not two copies that could
    # drift apart. Usage: {{ student_search_label(student) }}
    app.jinja_env.globals["student_search_label"] = _bace_student_search_label

    # Create any missing tables straight from the models -- convenient for
    # local development and the test suite, where there's no reason to run
    # migrations to get a working database.
    #
    # Deliberately NOT in production, where Alembic owns the schema.
    # Running both means create_all() silently creates tables Alembic
    # doesn't know it created, and the next new-table migration then fails
    # with DuplicateTable -- which is precisely what happened deploying the
    # camps table. Worse, because Alembic loads this very app to run
    # `flask db upgrade`, create_all() would fire *during* the upgrade and
    # create the table the migration was about to create, so the migration
    # could never succeed. It never bit before only because every earlier
    # migration added columns, and create_all() never alters an existing
    # table.
    #
    # Production schema changes go through `flask db upgrade` (wired up as
    # Render's pre-deploy command -- see README "Database migrations").
    if not app.config.get("IS_PRODUCTION") or app.config.get("TESTING"):
        with app.app_context():
            db.create_all()

    if serving and not app.config.get("TESTING") and app.config.get("ENABLE_IN_APP_SCHEDULER"):
        import scheduler
        scheduler.start_scheduler(app)

    return app


app = create_app()

if __name__ == "__main__":
    # macOS often has "AirPlay Receiver" listening on port 5000 by default,
    # which causes "Address already in use". Override with: PORT=5001 python app.py
    port = int(os.environ.get("PORT", 5000))
    app.run(debug=True, host="0.0.0.0", port=port)
