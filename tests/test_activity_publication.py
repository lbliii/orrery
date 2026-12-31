"""Activity generation continuity through reviewed PostgreSQL publications."""

from datetime import timedelta

import pytest

from catalog.store import CATALOG
from tests.test_project_publication import ALPHA_NAME, BETA_NAME
from tests.test_project_publication import database_url as database_url
from tests.test_project_publication import project as project
from tests.test_project_source import ALPHA, BETA, listing


@pytest.mark.issue(562)
def test_digest_update_and_consent_gap_preserve_only_continuous_generations(project):
    project.provider.manifest = (ALPHA, BETA)
    project.approve(project.submit().generation)
    alpha = CATALOG.resolve(ALPHA_NAME)
    beta = CATALOG.resolve(BETA_NAME)
    assert alpha.publication_activity and beta.publication_activity
    assert alpha.publication_activity[0] != beta.publication_activity[0]
    assert "publication_activity" not in alpha.as_dict()

    project.now += timedelta(hours=5)
    project.provider.alpha = listing("alpha", summary="Read a newer description")
    project.approve(project.submit().generation)
    updated = CATALOG.resolve(ALPHA_NAME)
    assert alpha.content_digest != updated.content_digest
    assert updated.publication_activity == alpha.publication_activity

    project.now += timedelta(days=1)
    project.provider.consent_status = {"alpha": 404}
    assert project.worker().revalidate_due() == 1
    assert CATALOG.resolve(ALPHA_NAME) is None
    assert CATALOG.resolve(BETA_NAME).publication_activity == beta.publication_activity

    project.provider.consent_status.clear()
    project.approve(project.submit().generation)
    restored = CATALOG.resolve(ALPHA_NAME)
    assert restored.publication_activity[0] != alpha.publication_activity[0]
    assert restored.publication_activity[1] == project.now
    assert CATALOG.resolve(BETA_NAME).publication_activity == beta.publication_activity
