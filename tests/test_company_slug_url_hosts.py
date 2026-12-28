from __future__ import annotations

from app.providers.company_slug import linkedin_company_slug


def test_rejects_foreign_hosts_embedding_linkedin_company_path():
    assert linkedin_company_slug("https://example.org/linkedin.com/company/acme") is None
    assert linkedin_company_slug("https://evil-linkedin.com/company/acme") is None


def test_extracts_slug_from_supported_linkedin_urls_and_plain_token():
    assert (
        linkedin_company_slug("https://www.linkedin.com/company/acme/?trk=example")
        == "acme"
    )
    assert linkedin_company_slug("linkedin.com/company/acme") == "acme"
    assert linkedin_company_slug("Acme") == "acme"
