from __future__ import annotations

from app.providers.company_slug import linkedin_company_slug


def test_ignores_linkedin_url_embedded_in_foreign_redirect_url():
    assert (
        linkedin_company_slug("https://example.org/?url=https://www.linkedin.com/company/acme")
        is None
    )


def test_rejects_lookalike_linkedin_host():
    assert linkedin_company_slug("https://linkedin.com.evil.example/company/acme") is None


def test_decodes_percent_encoded_slug_in_linkedin_company_url():
    assert (
        linkedin_company_slug("https://www.linkedin.com/company/acme%2Dgroup")
        == "acme-group"
    )
