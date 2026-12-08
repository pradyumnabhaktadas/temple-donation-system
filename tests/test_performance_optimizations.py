"""Tests for frontend asset optimizations, lazy Razorpay loading, and public lookup caching."""
import os
import re

from sqlalchemy import event

from extensions import db
from models import Campaign, Festival, LiveToGivePurpose, PreachingCenter
import public_cache


def _seed_public_campaigns():
    for name, is_80g, suppress in (
        ("Live To Give", True, False),
        ("Festivals", True, False),
        ("Dhoti Kurta Contribution", False, True),
    ):
        if Campaign.query.filter_by(name=name).first() is None:
            db.session.add(Campaign(name=name, is_80g=is_80g, suppress_receipt=suppress, is_active=True))
    db.session.commit()


def test_homepage_uses_optimized_webp_and_lazy_razorpay(client):
    resp = client.get("/")
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)

    # Hero preloads (desktop + mobile WebP)
    assert 'rel="preload" as="image" href="/static/images/deities/krishna-flute-closeup.webp"' in html
    assert 'rel="preload" as="image" href="/static/images/deities/krishna-flute-closeup-mobile.webp"' in html

    # Header logo uses compact WebP + explicit dimensions
    assert "branding/iyf_logo_web.webp?v=" in html
    assert 'class="brand-logo-iyf" width="34" height="34"' in html

    # Cache-busted CSS and JS
    assert re.search(r'/static/style\.css\?v=\d+', html)
    assert re.search(r'/static/js/donation-payment\.js\?v=\d+', html)

    # Deferred Bootstrap JS and non-blocking Google Fonts
    assert 'bootstrap.bundle.min.js" defer></script>' in html
    assert 'rel="preload" as="style" href="https://fonts.googleapis.com/' in html

    # No synchronous Razorpay checkout.js script tag on initial HTML
    assert '<script src="https://checkout.razorpay.com/v1/checkout.js">' not in html

    # Lightbox image does not emit empty src=""
    assert 'id="lightbox-image" src=""' not in html
    assert 'id="lightbox-image" alt=""' in html

    # Gallery images use WebP thumbnails + full-size lightbox data-full-src + dimensions
    assert "images/temple/aerial-day-thumb.webp?v=" in html
    assert 'data-full-src="/static/images/temple/aerial-day.webp?v=' in html
    assert "images/deities/jagannath-baldeva-subhadra-thumb.webp?v=" in html
    assert 'width="480" height="320" loading="lazy" decoding="async"' in html


def test_all_donation_forms_defer_razorpay_sdk(app, client):
    _seed_public_campaigns()
    for path in ("/", "/festival-seva", "/bace-rent", "/courses", "/dhoti-kurta-contribution"):
        resp = client.get(path)
        assert resp.status_code == 200, f"{path} returned {resp.status_code}"
        html = resp.get_data(as_text=True)
        assert '<script src="https://checkout.razorpay.com/v1/checkout.js">' not in html, path
        assert re.search(r'/static/js/donation-payment\.js\?v=\d+', html), path
        assert 'rel="dns-prefetch" href="https://checkout.razorpay.com"' in html, path


def test_optimized_webp_files_exist_and_shrink_payload(app):
    static_dir = app.static_folder
    pairs = [
        ("branding/iyf_logo.png", "branding/iyf_logo_web.webp"),
        ("images/deities/krishna-flute-closeup.jpg", "images/deities/krishna-flute-closeup.webp"),
        ("images/deities/krishna-flute-closeup.jpg", "images/deities/krishna-flute-closeup-mobile.webp"),
        ("images/deities/jagannath-baldeva-subhadra.jpg", "images/deities/jagannath-baldeva-subhadra-thumb.webp"),
        ("images/temple/aerial-day.jpg", "images/temple/aerial-day-thumb.webp"),
    ]
    for orig, opt in pairs:
        orig_path = os.path.join(static_dir, orig)
        opt_path = os.path.join(static_dir, opt)
        assert os.path.isfile(opt_path), f"Missing optimized asset: {opt}"
        assert os.path.getsize(opt_path) < os.path.getsize(orig_path), f"{opt} not smaller than {orig}"


def test_about_page_is_publicly_cacheable_without_session_cookie(client):
    resp = client.get("/about")
    assert resp.status_code == 200
    assert "public" in resp.headers.get("Cache-Control", "")
    assert "Set-Cookie" not in resp.headers
    html = resp.get_data(as_text=True)
    assert "images/deities/rukmini-dwarkadish-thumb.webp?v=" in html


def test_public_lookup_cache_avoids_repeated_db_queries_and_auto_invalidates(app, client):
    _seed_public_campaigns()
    # Warm the cache with first GET /
    assert client.get("/").status_code == 200

    # Count SQL statements executed on second GET /
    statements = []

    def _count_sql(_conn, _cursor, statement, _parameters, _context, _executemany):
        statements.append(statement)

    event.listen(db.engine, "before_cursor_execute", _count_sql)
    try:
        resp = client.get("/")
        assert resp.status_code == 200
    finally:
        event.remove(db.engine, "before_cursor_execute", _count_sql)

    assert statements == [], f"Expected 0 DB queries on warm cache hit, got: {statements}"

    # Adding a new active purpose must auto-invalidate cache immediately
    new_purpose = LiveToGivePurpose(name="Temple Performance Seva", is_80g=True, is_active=True)
    db.session.add(new_purpose)
    db.session.commit()

    updated_html = client.get("/").get_data(as_text=True)
    assert "Temple Performance Seva" in updated_html

    # Deactivating that purpose (UPDATE) must also auto-invalidate immediately
    new_purpose.is_active = False
    db.session.commit()
    assert "Temple Performance Seva" not in client.get("/").get_data(as_text=True)

    # Adding and deleting a preaching center must reflect in header immediately
    new_center = PreachingCenter(name="Dwarka Fast Center", slug="dwarka-fast", is_active=True)
    db.session.add(new_center)
    db.session.commit()
    assert "Dwarka Fast Center" in client.get("/").get_data(as_text=True)

    db.session.delete(new_center)
    db.session.commit()
    assert "Dwarka Fast Center" not in client.get("/").get_data(as_text=True)

    # Adding a new festival must show up on /festival-seva immediately
    assert client.get("/festival-seva").status_code == 200
    new_fest = Festival(name="Ratha Yatra Fast Test", is_active=True)
    db.session.add(new_fest)
    db.session.commit()
    assert "Ratha Yatra Fast Test" in client.get("/festival-seva").get_data(as_text=True)


def test_unknown_preaching_center_404_is_not_cached(client):
    resp = client.get("/pc/nonexistent-bot-probe-slug")
    assert resp.status_code == 404
    assert ("pc_form", "nonexistent-bot-probe-slug") not in public_cache._cache
