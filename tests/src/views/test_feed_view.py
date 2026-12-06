from unittest.mock import patch
import uuid

import pytest
from obstracts.cjob import tasks
from obstracts.server import models
from obstracts.server.views import FeedView, FeedView, FeedView
from dogesec_commons.utils import Pagination
from obstracts.server.serializers import (
    FeedCreateSerializer,
    FetchFeedSerializer,
)
from history4feed.app import views as history4feed_views

from tests.src.views.utils import make_h4f_job

from dogesec_commons.objects.helpers import ArangoDBHelper
from django.conf import settings

from tests.utils import Transport
from rest_framework.test import APIClient


def test_class_variables():
    assert FeedView.serializer_class == FeedCreateSerializer

    assert isinstance(FeedView.pagination_class, Pagination)
    assert FeedView.pagination_class.results_key == "feeds"

    assert history4feed_views.FeedView in FeedView.mro()

@pytest.mark.parametrize(
    "admiralty_source_reliability",
    [
        "A",
        "B",
        "C",
        "D",
        "E",
        "F",
        None,
    ],
)
@pytest.mark.parametrize(
    "pdfshift_cookie_settings",
    [
        models.PDFCookieConsentMode.disable_all_js,
        models.PDFCookieConsentMode.remove_cookie_elements,
    ],
)
@pytest.mark.django_db
def test_create(
    client, feed_with_posts, stixifier_profile, pdfshift_cookie_settings, api_schema, admiralty_source_reliability
):
    job = make_h4f_job(feed_with_posts)

    payload = {
        "profile_id": stixifier_profile.id,
        "title": "",
        "url": "https://example.net/blog",
    }
    if pdfshift_cookie_settings:
        payload["pdfshift_cookie_settings"] = pdfshift_cookie_settings
    if admiralty_source_reliability:
        payload["admiralty_source_reliability"] = admiralty_source_reliability
    mocked_job = make_h4f_job(feed_with_posts)
    with (
        patch.object(
            FeedView, "new_create_job", return_value=mocked_job
        ) as mock_start_h4f_task,
        patch(
            "obstracts.cjob.tasks.create_job_entry", side_effect=tasks.create_job_entry
        ) as mock_create_job_entry,
        patch.object(
            FeedCreateSerializer,
            "is_valid",
            side_effect=FeedCreateSerializer.is_valid,
            autospec=True,
        ) as mock_request_s_class_is_valid,
    ):
        resp = client.post(
            f"/api/v1/feeds/", data=payload, content_type="application/json"
        )
        assert resp.status_code == 201, resp.content
        request = mock_start_h4f_task.call_args[0][0]
        mock_start_h4f_task.assert_called_once_with(request)
        mock_request_s_class_is_valid.assert_called_once()
        mock_create_job_entry.assert_called_once_with(
            mocked_job,
            uuid.UUID(str(stixifier_profile.id)),
            pdfshift_cookie_settings=pdfshift_cookie_settings,
            admiralty_source_reliability=admiralty_source_reliability,
        )
        assert resp.data["id"] == str(mocked_job.id)
        api_schema["/api/v1/feeds/"]["POST"].validate_response(
            Transport.get_st_response(resp)
        )
        feed_obj = models.FeedProfile.objects.get(pk=resp.data["feed_id"])
        if pdfshift_cookie_settings:
            assert feed_obj.pdfshift_cookie_settings == pdfshift_cookie_settings

        if admiralty_source_reliability:
            assert feed_obj.admiralty_source_reliability == admiralty_source_reliability


@pytest.mark.parametrize(
    "admiralty_source_reliability",
    [
        "A",
        "B",
        "C",
        "D",
        "E",
        "F",
        None,
    ],
)
@pytest.mark.parametrize(
    "pdfshift_cookie_settings",
    [
        models.PDFCookieConsentMode.disable_all_js,
        models.PDFCookieConsentMode.remove_cookie_elements,
    ],
)
@pytest.mark.django_db
def test_update_feed_metadata_view(
    client, feed_with_posts, pdfshift_cookie_settings, api_schema, admiralty_source_reliability
):
    payload = dict(
        title="very new title", pdfshift_cookie_settings=pdfshift_cookie_settings
    )
    if admiralty_source_reliability:
        payload["admiralty_source_reliability"] = admiralty_source_reliability
    resp = client.patch(
        f"/api/v1/feeds/{feed_with_posts.id}/",
        data=payload,
        content_type="application/json",
    )
    assert resp.status_code == 201, resp.content
    assert resp.json()["title"] == "very new title"
    assert resp.json()["pdfshift_cookie_settings"] == pdfshift_cookie_settings
    assert resp.json()["admiralty_source_reliability"] == admiralty_source_reliability


@pytest.mark.django_db
def test_fetch(client, feed_with_posts, stixifier_profile, api_schema):
    payload = {
        "profile_id": stixifier_profile.id,
    }
    mocked_job = make_h4f_job(feed_with_posts)
    with (
        patch.object(
            FeedView, "new_fetch_job", return_value=mocked_job
        ) as mock_start_h4f_task,
        patch(
            "obstracts.cjob.tasks.create_job_entry", side_effect=tasks.create_job_entry
        ) as mock_create_job_entry,
        patch.object(
            FetchFeedSerializer,
            "is_valid",
            side_effect=FetchFeedSerializer.is_valid,
            autospec=True,
        ) as mock_request_s_class_is_valid,
    ):
        resp = client.patch(
            f"/api/v1/feeds/{feed_with_posts.id}/fetch/",
            data=payload,
            content_type="application/json",
        )
        assert resp.status_code == 201, resp.content
        request = mock_start_h4f_task.call_args[0][0]
        mock_start_h4f_task.assert_called_once_with(request)
        mock_request_s_class_is_valid.assert_called_once()
        mock_create_job_entry.assert_called_once_with(
            mocked_job, uuid.UUID(str(stixifier_profile.id))
        )
        assert resp.data["id"] == str(mocked_job.id)
        api_schema["/api/v1/feeds/{feed_id}/fetch/"]["PATCH"].validate_response(
            Transport.get_st_response(resp)
        )


@pytest.mark.django_db
def test_fetch_dispatch_sees_both_job_rows(
    client, feed_with_posts, stixifier_profile, django_capture_on_commit_callbacks
):
    def publish(workflow, **options):
        job_id = workflow.tasks[0].args[0]
        job = models.Job.objects.get(pk=job_id)
        assert job.history4feed_job_id == job_id
        assert "countdown" not in options

    with (
        patch("celery.canvas._chain.apply_async", autospec=True, side_effect=publish) as dispatch,
        django_capture_on_commit_callbacks(execute=True),
    ):
        response = client.patch(
            f"/api/v1/feeds/{feed_with_posts.id}/fetch/",
            data={"profile_id": stixifier_profile.id},
            content_type="application/json",
        )
        assert response.status_code == 201, response.content
        dispatch.assert_not_called()

    dispatch.assert_called_once()


@pytest.mark.django_db
def test_feed_destroy(client, feed_with_posts, api_schema):
    resp = client.delete(f"/api/v1/feeds/{feed_with_posts.id}/")
    assert resp.status_code == 204, resp.content
    helper = ArangoDBHelper(settings.VIEW_NAME, None)
    assert not helper.db.has_collection(
        feed_with_posts.vertex_collection
    ), "vertex collection should already be deleted"
    assert not helper.db.has_collection(
        feed_with_posts.edge_collection
    ), "eddge collection should already be deleted"
    api_schema["/api/v1/feeds/{feed_id}/"]["DELETE"].validate_response(
        Transport.get_st_response(resp)
    )


@pytest.mark.django_db
@pytest.mark.parametrize(
    ["text", "expected_ids"],
    [
        ["MISP -APT29 -IOC", ["0dfccb58-158c-4436-b338-163e3662943c"]],
        ["phishing or ransomware", ["dd3ea54c-3a9d-4f9f-a690-983e2fd8f235"]],
        [
            "TTP or MISP or IOC",
            [
                "0dfccb58-158c-4436-b338-163e3662943c",
                "dd3ea54c-3a9d-4f9f-a690-983e2fd8f235",
            ],
        ],
        [
            "ompromi",
            ["dd3ea54c-3a9d-4f9f-a690-983e2fd8f235"],
        ],  # partial (icontains) word match
    ],
)
def test_search_text(client, feeds, api_schema, text, expected_ids):
    resp = client.get("/api/v1/feeds/", query_params=dict(text=text))
    assert resp.status_code == 200
    assert {r["id"] for r in resp.data["feeds"]} == set(expected_ids)


@pytest.mark.django_db
def test_count_of_post_considers_processed(client, feed_with_posts, rf):
    resp = client.get(f"/api/v1/feeds/{feed_with_posts.pk}/")
    assert resp.status_code == 200
    assert resp.data["count_of_posts"] == 4

    p = models.File.objects.get(pk="42a5d042-26fa-41f3-8850-307be3f330cf")
    p.processed = False
    p.save()
    resp = client.get(f"/api/v1/feeds/{feed_with_posts.pk}/")
    assert resp.status_code == 200
    assert resp.data["count_of_posts"] == 3


@pytest.mark.django_db
def test_reindex_pdfs_for_feed__empty_payload(
    client: APIClient, feed_with_posts, stixifier_profile_no_pdf
):
    # Setup: one post with generate_pdf=True, one with False, one not processed
    all_files = models.File.objects.filter(feed_id=feed_with_posts.id).order_by("pk")

    post_file_2 = all_files[1]
    post_file_2.profile = stixifier_profile_no_pdf
    post_file_2.save()

    post_file_3 = all_files[2]
    post_file_3.processed = False
    post_file_3.save()

    # We expect only 2 files to be reindexed (processed=True, generate_pdf=True)
    path = "/api/v1/feeds/{feed_id}/reindex-pdfs/"
    url = path.format(feed_id=feed_with_posts.id)

    response = client.patch(url)

    with patch(
        "obstracts.cjob.tasks.create_pdf_reindex_job"
    ) as mock_create_reindex_task:
        mock_create_reindex_task.return_value = models.Job.objects.create(
            id=uuid.uuid4(), type=models.JobType.PDF_INDEX, feed=feed_with_posts
        )
        response = client.patch(url)

    mock_create_reindex_task.assert_called_once()

    assert response.status_code == 201
    assert (
        len(mock_create_reindex_task.call_args[0][1]) == 2
    )  # 4 items originally, two removed by the processed==True and generate_pdf==True filters


@pytest.mark.django_db
def test_reindex_pdfs_for_feed_with_specific_posts(
    client: APIClient, feed_with_posts, stixifier_profile_no_pdf
):
    """Test reindexing PDFs for specific posts only"""
    all_files = models.File.objects.filter(feed_id=feed_with_posts.id).order_by("pk")

    # Get post IDs
    post_id_1 = str(all_files[0].post_id)
    post_id_2 = str(all_files[1].post_id)

    # Setup: second post has no PDF generation
    post_file_2 = all_files[1]
    post_file_2.profile = stixifier_profile_no_pdf
    post_file_2.save()

    path = "/api/v1/feeds/{feed_id}/reindex-pdfs/"
    url = path.format(feed_id=feed_with_posts.id)

    with patch(
        "obstracts.cjob.tasks.create_pdf_reindex_job"
    ) as mock_create_reindex_task:
        mock_create_reindex_task.return_value = models.Job.objects.create(
            id=uuid.uuid4(), type=models.JobType.PDF_INDEX, feed=feed_with_posts
        )
        response = client.patch(
            url,
            data={"posts": [post_id_1, post_id_2]},
            content_type="application/json",
        )

    assert response.status_code == 201
    mock_create_reindex_task.assert_called_once()

    # Only post_id_1 should be reindexed (post_id_2 has no PDF generation)
    files_to_reindex = mock_create_reindex_task.call_args[0][1]
    assert len(files_to_reindex) == 1
    assert str(files_to_reindex[0].post_id) == post_id_1


@pytest.mark.django_db
def test_reindex_pdfs_for_feed_missing_pdfs_only(
    client: APIClient, feed_with_posts, stixifier_profile_no_pdf
):
    """Test reindexing only posts with missing PDFs"""
    all_files = models.File.objects.filter(feed_id=feed_with_posts.id).order_by("pk")

    # Setup: first post has PDF, second doesn't, third not processed
    post_file_1 = all_files[0]
    post_file_1.pdf_file = "some/path/to.pdf"
    post_file_1.save()

    post_file_3 = all_files[2]
    post_file_3.processed = False
    post_file_3.save()

    post2 = all_files[1]  # this post has no PDF and should be reindexed

    post4 = all_files[3]
    post4.processed = True
    post4.profile = stixifier_profile_no_pdf
    post4.save()

    path = "/api/v1/feeds/{feed_id}/reindex-pdfs/"
    url = path.format(feed_id=feed_with_posts.id)

    with patch(
        "obstracts.cjob.tasks.create_pdf_reindex_job"
    ) as mock_create_reindex_task:
        mock_create_reindex_task.return_value = models.Job.objects.create(
            id=uuid.uuid4(), type=models.JobType.PDF_INDEX, feed=feed_with_posts
        )
        response = client.patch(
            url,
            data={"missing_pdfs_only": True},
            content_type="application/json",
        )

    assert response.status_code == 201
    mock_create_reindex_task.assert_called_once()

    # Only post_file_2 should be reindexed (has no PDF, is processed, and has PDF generation enabled)
    files_to_reindex = mock_create_reindex_task.call_args[0][1]
    assert len(files_to_reindex) == 1
    assert files_to_reindex[0].post_id == post2.post_id


@pytest.mark.django_db
def test_reindex_pdfs_for_feed_combined_filters(
    client: APIClient, feed_with_posts, stixifier_profile_no_pdf
):
    """Test combining posts filter with missing_pdfs_only"""
    all_files = models.File.objects.filter(feed_id=feed_with_posts.id).order_by("pk")

    post_id_1 = str(all_files[0].post_id)
    post_id_2 = str(all_files[1].post_id)

    # Setup: first post has PDF, second doesn't
    post_file_1 = all_files[0]
    post_file_1.pdf_file = "some/path/to.pdf"
    post_file_1.save()

    post_file_2 = all_files[1]
    post_file_2.pdf_file = None  # Missing PDF
    post_file_2.save()

    path = "/api/v1/feeds/{feed_id}/reindex-pdfs/"
    url = path.format(feed_id=feed_with_posts.id)

    with patch(
        "obstracts.cjob.tasks.create_pdf_reindex_job"
    ) as mock_create_reindex_task:
        mock_create_reindex_task.return_value = models.Job.objects.create(
            id=uuid.uuid4(), type=models.JobType.PDF_INDEX, feed=feed_with_posts
        )
        response = client.patch(
            url,
            data={"posts": [post_id_1, post_id_2], "missing_pdfs_only": True},
            content_type="application/json",
        )

    assert response.status_code == 201
    mock_create_reindex_task.assert_called_once()

    # Only post_file_2 should be reindexed (in posts list AND has no PDF)
    files_to_reindex = mock_create_reindex_task.call_args[0][1]
    assert len(files_to_reindex) == 1
    assert files_to_reindex[0].post_id == post_file_2.post_id


@pytest.mark.django_db
def test_reindex_pdfs_for_feed_invalid_post_id(client: APIClient, feed_with_posts):
    """Test validation fails with non-UUID post ID"""
    path = "/api/v1/feeds/{feed_id}/reindex-pdfs/"
    url = path.format(feed_id=feed_with_posts.id)

    response = client.patch(
        url,
        data={"posts": ["not-a-uuid"]},
        content_type="application/json",
    )

    assert response.status_code == 400
    response_data = response.json()
    # Check that the error is about the posts field
    assert "posts" in response_data or "details" in response_data


@pytest.mark.django_db
def test_reindex_pdfs_for_feed_nonexistent_post_id(client: APIClient, feed_with_posts):
    """Test validation fails with non-existent post ID"""
    path = "/api/v1/feeds/{feed_id}/reindex-pdfs/"
    url = path.format(feed_id=feed_with_posts.id)

    response = client.patch(
        url,
        data={
            "posts": [
                "00000000-0000-0000-0000-000000000000", # non-existent post ID
                "345c8d0b-c6ca-4419-b1f7-0daeb4e9278b",
                "ee9eea3b-ba79-45b1-8534-04a0e3604486", # another non-existent post ID
            ]
        },
        content_type="application/json",
    )

    assert response.status_code == 400
    response_data = response.json()
    assert response_data == {
        "code": 400,
        "details": {
            "posts": {
                "0": [
                    'Invalid post with id "00000000-0000-0000-0000-000000000000" - object does not exist.'
                ],
                "2": [
                    'Invalid post with id "ee9eea3b-ba79-45b1-8534-04a0e3604486" - object does not exist.'
                ],
            }
        },
        "message": "Bad Request",
    }


@pytest.mark.django_db
def test_reprocess_posts(client, feed_with_posts, stixifier_profile):
    resp = client.patch(
        f"/api/v1/feeds/{feed_with_posts.feed_id}/reprocess-posts/",
        data={"profile_id": stixifier_profile.id, "skip_extraction": False},
        content_type="application/json",
    )
    assert resp.status_code == 201, resp.content
    data = resp.json()
    assert data["type"] == models.JobType.REPROCESS_POSTS
    assert data["extra"] == {
        "skip_extraction": False,
        "only_hidden_posts": True,
        "posts": [],
    }
    assert data["profile_id"] == str(stixifier_profile.id)


@pytest.mark.django_db
def test_reprocess_posts__with_hidden_posts(client, feed_with_posts, stixifier_profile):
    resp = client.patch(
        f"/api/v1/feeds/{feed_with_posts.feed_id}/reprocess-posts/",
        data={
            "profile_id": stixifier_profile.id,
            "skip_extraction": False,
            "only_hidden_posts": False,
        },
        content_type="application/json",
    )
    assert resp.status_code == 201, resp.content
    data = resp.json()
    assert data["type"] == models.JobType.REPROCESS_POSTS
    data["extra"]["posts"].sort()
    assert data["extra"] == {
        "skip_extraction": False,
        "only_hidden_posts": False,
        "posts": [
            "42a5d042-26fa-41f3-8850-307be3f330cf",
            "561ed102-7584-4b7d-a302-43d4bca5605b",
        ],
    }
    assert data["profile_id"] == str(stixifier_profile.id)


@pytest.mark.django_db
def test_reprocess_posts__uses_pubdate_after(client, feed_with_posts, stixifier_profile):
    resp = client.patch(
        f"/api/v1/feeds/{feed_with_posts.feed_id}/reprocess-posts/",
        data={
            "profile_id": stixifier_profile.id,
            "skip_extraction": False,
            "only_hidden_posts": False,
            "pubdate_after": "2020-01-02"
        },
        content_type="application/json",
    )
    assert resp.status_code == 201, resp.content
    data = resp.json()
    assert data["type"] == models.JobType.REPROCESS_POSTS
    data["extra"]["posts"].sort()
    assert data["extra"] == {
        "skip_extraction": False,
        "only_hidden_posts": False,
        "posts": [
            "42a5d042-26fa-41f3-8850-307be3f330cf",
        ],
        "pubdate_after": "2020-01-02T00:00:00+00:00"
    }
    assert data["profile_id"] == str(stixifier_profile.id)

@pytest.mark.django_db
@pytest.mark.parametrize("repair_options", [
    {"reuse_markdown": True},
    {"resume_missing_stages": True},
    {"reuse_markdown": True, "skip_pdf": True},
])
def test_retry_extractions_limits_feed_job_to_oldest_matching_posts(
    client, feed_with_posts, stixifier_profile, repair_options
):
    eligible = feed_with_posts.feed.posts.filter(is_full_text=True, deleted_manually=False)
    eligible.update(description="<p>Stored article</p>")
    expected = eligible.order_by("pubdate", "pk").first()
    response = client.patch(
        f"/api/v1/feeds/{feed_with_posts.feed_id}/reprocess-posts/",
        data={
            "profile_id": stixifier_profile.id,
            "skip_extraction": False,
            **repair_options,
            "only_hidden_posts": False,
            "max_posts": 1,
        },
        content_type="application/json",
    )
    assert response.status_code == 201, response.content
    job = models.Job.objects.get(pk=response.json()["id"])
    assert job.extra["reuse_markdown"] is True
    if repair_options.get("skip_pdf"):
        assert job.extra["skip_pdf"] is True
    assert job.processing_plan == [[str(expected.pk), None]]
