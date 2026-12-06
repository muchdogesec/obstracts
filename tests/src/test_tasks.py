import io
from types import SimpleNamespace
from unittest.mock import ANY, MagicMock, patch, call
import pytest
import uuid
from celery.exceptions import SoftTimeLimitExceeded, TimeLimitExceeded
from django.utils import timezone
from kombu.exceptions import OperationalError
from obstracts.cjob.tasks import (
    add_pdf_to_post,
    build_topic_clusters,
    claim_post,
    create_pdf_reindex_job,
    create_reprocessing_job,
    download_pdf,
    extraction_chain,
    extraction_lock_owner,
    get_lock_id,
    job_completed_with_error,
    queue_lock,
    renew_extraction_lock,
    record_post_result,
    recover_stalled_extraction_jobs,
    ProcessPostRequest,
    process_post,
    process_post_batch,
    process_post_hard_timeout,
    run_topic_clusters_job,
    run_topic_embeddings_job,
    start_processing,
    reindex_pdf_for_post,
    wait_in_queue,
)
from obstracts.server import models
from obstracts.classifier.models import DocumentEmbedding
import obstracts.classifier.tasks as classifier_tasks
from history4feed.app import models as h4f_models

from obstracts.server.views import PostOnlyView
from txt2stix.txt2stix import Txt2StixData


@pytest.fixture(autouse=True, scope="module")
def celery_eager():
    from history4feed.h4fscripts.celery import app

    app.conf.task_always_eager = True
    app.conf.broker_url = None
    yield
    app.conf.task_always_eager = False


@pytest.mark.django_db
def test_wait_in_queue_already_cancelled(obstracts_job):
    obstracts_job.cancel()
    with (
        patch("obstracts.cjob.tasks.queue_lock", return_value=True) as mock_queue_lock,
    ):
        result = wait_in_queue.si(obstracts_job.id).delay()
        obstracts_job.refresh_from_db()
        assert result.get() is False, obstracts_job.errors
        assert obstracts_job.state == models.JobState.CANCELLED
        mock_queue_lock.assert_not_called()


@pytest.mark.django_db
def test_wait_in_queue_retries_until_queue_no_longer_locked(obstracts_job):
    with (
        patch(
            "obstracts.cjob.tasks.queue_lock",
            side_effect=[False, False, True],
        ) as mock_queue_lock,
    ):
        result = wait_in_queue.si(obstracts_job.id).delay()
        obstracts_job.refresh_from_db()
        assert result.get() == True
        assert obstracts_job.state == models.JobState.PROCESSING
        mock_queue_lock.assert_called()
        assert len(mock_queue_lock.call_args_list) == 3


@pytest.mark.django_db
def test_start_processing(obstracts_job):
    obstracts_job.update_state(models.JobState.PROCESSING)
    for post in obstracts_job.feed.feed.posts.all():
        h4f_models.FulltextJob.objects.create(
            post_id=post.id,
            job_id=obstracts_job.id,
            status=h4f_models.FullTextState.RETRIEVED,
        )
    post_ids = [
        str(post_id)
        for post_id in h4f_models.FulltextJob.objects.filter(
            job_id=obstracts_job.id
        ).order_by("pk").values_list("post_id", flat=True)
    ]

    with (
        patch("obstracts.cjob.tasks.wait_in_queue.run", return_value=True) as mock_wait_in_queue,
        patch("obstracts.cjob.tasks.process_post.run") as mock_process_post,
        patch(
            "obstracts.cjob.tasks.job_completed_with_error.run"
        ) as mock_job_completed_with_error,
        patch("celery.result.assert_will_not_block"),
    ):
        start_processing.si(obstracts_job.id).delay()
        mock_wait_in_queue.assert_called_once_with(job_id=obstracts_job.id)
        mock_process_post.assert_has_calls(
            [
                call(
                    job_id=obstracts_job.id,
                    post_id=post_id,
                    profile_id=None,
                    post_index=index,
                )
                for index, post_id in enumerate(post_ids)
            ],
        )
        mock_job_completed_with_error.assert_called_once_with(
            job_id=obstracts_job.id, require_complete=True
        )
    obstracts_job.refresh_from_db()
    assert obstracts_job.processing_plan == [[post_id, None] for post_id in post_ids]


@pytest.mark.django_db
def test_process_post_batch_only_schedules_current_batch(obstracts_job):
    obstracts_job.update_state(models.JobState.PROCESSING)
    obstracts_job.processing_plan = [[str(index), None] for index in range(5)]
    obstracts_job.save(update_fields=["processing_plan"])

    with (
        patch("obstracts.cjob.tasks.POST_BATCH_SIZE", 2),
        patch.object(process_post_batch, "replace") as replace,
    ):
        process_post_batch.run(True, obstracts_job.id, 2)
        first_chain = replace.call_args.args[0]
        assert [
            signature.kwargs["post_id"] for signature in first_chain.tasks[:-1]
        ] == ["2", "3"]
        assert all("post_ids" not in signature.kwargs for signature in first_chain.tasks)
        assert first_chain.tasks[-1].task == process_post_batch.name
        assert first_chain.tasks[-1].args == (True, obstracts_job.id, 4)

        process_post_batch.run(True, obstracts_job.id, 4)
        last_chain = replace.call_args.args[0]
        assert last_chain.tasks[0].kwargs["post_id"] == "4"
        assert last_chain.tasks[-1].task.endswith(".job_completed_with_error")


@pytest.mark.django_db
def test_reprocess_job_persists_plan_before_publishing(
    feed_with_posts, stixifier_profile, django_capture_on_commit_callbacks
):
    post = feed_with_posts.feed.posts.first()
    options = {"profile_id": stixifier_profile.id, "skip_extraction": False}

    with patch("obstracts.cjob.tasks.extraction_chain") as build_chain:
        with django_capture_on_commit_callbacks(execute=True):
            job = create_reprocessing_job(feed_with_posts, [post], options)
            job.refresh_from_db()
            assert job.processing_plan == [[str(post.id), None]]
            assert str(job.profile_id) == str(stixifier_profile.id)
            build_chain.assert_not_called()

        build_chain.assert_called_once_with(job.id, models.JobType.REPROCESS_POSTS)
        build_chain.return_value.apply_async.assert_called_once_with()


@pytest.mark.django_db
def test_reprocess_job_recovers_after_initial_broker_failure(
    feed_with_posts, stixifier_profile, django_capture_on_commit_callbacks
):
    post = feed_with_posts.feed.posts.first()
    options = {"profile_id": stixifier_profile.id, "skip_extraction": False}

    with patch("obstracts.cjob.tasks.extraction_chain") as build_chain:
        publish = build_chain.return_value.apply_async
        publish.side_effect = [OperationalError("broker unavailable"), None]

        with django_capture_on_commit_callbacks(execute=True):
            job = create_reprocessing_job(feed_with_posts, [post], options)

        job.refresh_from_db()
        assert job.state == models.JobState.QUEUED
        assert job.processing_plan == [[str(post.id), None]]
        models.Job.objects.filter(pk=job.pk).update(resume_after=timezone.now())

        with django_capture_on_commit_callbacks(execute=True):
            recover_stalled_extraction_jobs.run()

        assert publish.call_count == 2
        assert build_chain.call_args.args == (job.id, models.JobType.REPROCESS_POSTS)
        assert models.Job.objects.filter(feed_id=feed_with_posts.id).count() == 1


@pytest.mark.django_db
def test_extraction_refresh_and_completion_pass_the_owner(obstracts_job):
    with patch("obstracts.cjob.tasks.cache") as cache:
        assert queue_lock(obstracts_job)
        assert renew_extraction_lock(obstracts_job)
        job_completed_with_error.run(obstracts_job.id)
        cache.add.assert_called_once_with(
            get_lock_id(obstracts_job), extraction_lock_owner(obstracts_job), timeout=ANY
        )
        assert cache.change_lock.call_args_list == [
            call(get_lock_id(obstracts_job), extraction_lock_owner(obstracts_job), timeout=ANY),
            call(get_lock_id(obstracts_job), extraction_lock_owner(obstracts_job)),
        ]


@pytest.mark.django_db
def test_unadmitted_batch_does_not_schedule_posts(obstracts_job):
    obstracts_job.update_state(models.JobState.PROCESSING)
    with patch.object(process_post_batch, "replace") as replace:
        process_post_batch.run(False, obstracts_job.id)
    replace.assert_not_called()


@pytest.mark.django_db
def test_hard_timeout_resumes_persisted_plan(obstracts_job):
    obstracts_job.update_state(models.JobState.PROCESSING)
    obstracts_job.next_post_index = 3
    obstracts_job.save(update_fields=["next_post_index"])
    assert claim_post(obstracts_job.id, 3, "failed-task-id")

    with patch.object(process_post_batch, "apply_async") as resume:
        for _ in range(2):
            process_post_hard_timeout.run(
                obstracts_job.id, "failed-post-id", 120, "failed-task-id", post_index=3
            )
    resume.assert_called_once_with((True, str(obstracts_job.id), 4), queue=None)
    obstracts_job.refresh_from_db()
    assert obstracts_job.failed_processes == 1
    assert obstracts_job.next_post_index == 4


@pytest.mark.django_db
def test_process_post_job__already_cancelled(obstracts_job):
    obstracts_job.cancel()
    post_id = "72e1ad04-8ce9-413d-b620-fe7c75dc0a39"
    process_post.si(obstracts_job.id, post_id).delay()
    obstracts_job.refresh_from_db()
    assert (
        obstracts_job.errors[0]
        == "job cancelled by user for post 72e1ad04-8ce9-413d-b620-fe7c75dc0a39"
    )


@pytest.mark.django_db
def test_process_post_job__fails(obstracts_job):
    obstracts_job.failed_processes = 8
    obstracts_job.save()
    post_id = "72e1ad04-8ce9-413d-b620-fe7c75dc0a39"
    with (
        patch("obstracts.cjob.tasks.add_pdf_to_post.delay"),
        patch("obstracts.cjob.tasks.StixifyProcessor", side_effect=ValueError),
    ):
        process_post.si(obstracts_job.id, post_id).delay()
        obstracts_job.refresh_from_db()
        assert (
            obstracts_job.errors[0]
            == "processing failed for post 72e1ad04-8ce9-413d-b620-fe7c75dc0a39"
        )
        assert obstracts_job.failed_processes == 9


@pytest.mark.django_db
def test_process_post_job__soft_time_limit_exceeded(obstracts_job):
    """Test that SoftTimeLimitExceeded is handled correctly"""
    from django.conf import settings

    # Assert that soft_time_limit is set correctly
    assert process_post.soft_time_limit == settings.PROCESSING_TIMEOUT_SECONDS

    obstracts_job.failed_processes = 3
    obstracts_job.save()
    post_id = "72e1ad04-8ce9-413d-b620-fe7c75dc0a39"

    with (
        patch("obstracts.cjob.tasks.add_pdf_to_post.delay"),
        patch(
            "obstracts.cjob.tasks.StixifyProcessor", side_effect=SoftTimeLimitExceeded()
        ),
    ):
        process_post.si(obstracts_job.id, post_id).delay()
        obstracts_job.refresh_from_db()
        assert len(obstracts_job.errors) == 1
        assert "task timed out" in obstracts_job.errors[0]
        assert obstracts_job.failed_processes == 4
        assert post_id in obstracts_job.errors[0]


@pytest.mark.django_db
def test_process_post_job__time_limit_exceeded(obstracts_job):
    """Test that TimeLimitExceeded is handled correctly"""
    from django.conf import settings

    # Assert that soft_time_limit is set correctly
    assert process_post.time_limit == settings.PROCESSING_TIMEOUT_SECONDS + 20

    obstracts_job.failed_processes = 5
    obstracts_job.save()
    post_id = "72e1ad04-8ce9-413d-b620-fe7c75dc0a39"

    with (
        patch("obstracts.cjob.tasks.add_pdf_to_post.delay"),
        patch(
            "obstracts.cjob.tasks.StixifyProcessor", side_effect=TimeLimitExceeded()
        ),
    ):
        process_post.si(obstracts_job.id, post_id).delay()
        obstracts_job.refresh_from_db()
        assert len(obstracts_job.errors) == 1
        assert "task timed out" in obstracts_job.errors[0]
        assert post_id in obstracts_job.errors[0]
        assert obstracts_job.failed_processes == 6


@pytest.mark.django_db
def test_process_post_hard_timeout_finishes_job(obstracts_job):
    post_id = "72e1ad04-8ce9-413d-b620-fe7c75dc0a39"

    with patch(
        "obstracts.cjob.tasks.job_completed_with_error.delay"
    ) as mock_job_completed:
        process_post_hard_timeout.run(
            obstracts_job.id, post_id, 120, "failed-task-id"
        )

    obstracts_job.refresh_from_db()
    assert obstracts_job.failed_processes == 1
    assert obstracts_job.errors == [
        f"task hard timed out for post {post_id} after 120 seconds"
    ]
    mock_job_completed.assert_called_once_with(job_id=str(obstracts_job.id))


def test_process_post_request_schedules_hard_timeout_handler():
    request = object.__new__(ProcessPostRequest)
    request.id = "failed-task-id"
    request._delivery_info = {"routing_key": "obstracts-reprocess"}
    request._kwargs = {
        "job_id": "job-id",
        "post_id": "post-id",
        "profile_id": None,
        "post_ids": ["post-id", "next-post-id"],
        "post_index": 0,
        "profile_ids": [None, None],
    }

    with (
        patch("celery.worker.request.Request.on_timeout") as mock_on_timeout,
        patch(
            "obstracts.cjob.tasks.process_post_hard_timeout.apply_async"
        ) as mock_hard_timeout,
    ):
        request.on_timeout(soft=False, timeout=120)

    mock_on_timeout.assert_called_once_with(False, 120)
    mock_hard_timeout.assert_called_once_with(
        kwargs={
            "job_id": "job-id",
            "post_id": "post-id",
            "timeout": 120,
            "failed_task_id": "failed-task-id",
            "post_ids": ["post-id", "next-post-id"],
            "post_index": 0,
            "profile_ids": [None, None],
        },
        queue="obstracts-reprocess",
    )


@pytest.mark.django_db
def test_process_post_hard_timeout_continues_from_next_post(obstracts_job):
    post_ids = ["failed-post-id", "next-post-id", "last-post-id"]
    continuation = MagicMock()

    with patch(
        "obstracts.cjob.tasks.process_posts_from_index",
        return_value=continuation,
    ) as mock_process_posts:
        process_post_hard_timeout.run(
            obstracts_job.id,
            post_ids[0],
            120,
            "failed-task-id",
            post_ids,
            0,
        )

    mock_process_posts.assert_called_once_with(
        str(obstracts_job.id), post_ids, 1, profile_ids=None
    )
    continuation.apply_async.assert_called_once_with(task_id="failed-task-id")


@pytest.mark.django_db
def test_process_post_hard_timeout_stops_after_max_failures(
    obstracts_job, settings
):
    settings.MAX_FAILED_PROCESSES = 2
    obstracts_job.failed_processes = 2
    obstracts_job.save(update_fields=["failed_processes"])

    with (
        patch("obstracts.cjob.tasks.process_posts_from_index") as mock_process_posts,
        patch(
            "obstracts.cjob.tasks.job_completed_with_error.delay"
        ) as mock_job_completed,
    ):
        process_post_hard_timeout.run(
            obstracts_job.id,
            "failed-post-id",
            120,
            "failed-task-id",
            ["failed-post-id", "next-post-id"],
            0,
        )

    mock_process_posts.assert_not_called()
    mock_job_completed.assert_called_once_with(job_id=str(obstracts_job.id))


@pytest.fixture
def fake_stixifier_processor():
    mocked_processor = MagicMock()
    mocked_processor.summary = "some summary"
    mocked_processor.md_file.open.return_value = io.BytesIO(b"Generated MD File")
    mocked_processor.incident = None
    mocked_processor.txt2stix_data = Txt2StixData.model_validate(
        dict(
            content_check=dict(
                threat_score=8,
                describes_incident=True,
                explanation="some explanation",
                incident_classification=["class1", "class2"],
                summary="some summary",
            )
        )
    )
    return mocked_processor


@pytest.mark.django_db
@pytest.mark.parametrize("is_full_text", [False, True])
def test_process_post_job(obstracts_job, fake_stixifier_processor, is_full_text):
    post_id = "72e1ad04-8ce9-413d-b620-fe7c75dc0a39"
    obstracts_job.processed_items = 12
    obstracts_job.failed_processes = 5
    obstracts_job.save()
    post = h4f_models.Post.objects.get(pk=post_id)
    post.categories.set(
        h4f_models.Category.objects.get_or_create(name=x)[0]
        for x in ("cat1", "cat2", "dog1", "dog2")
    )
    post.is_full_text = is_full_text
    post.save()
    with (
        patch("obstracts.cjob.tasks.StixifyProcessor") as mock_stixify_processor_cls,
        patch(
            "obstracts.cjob.tasks.add_pdf_to_post.run", side_effect=add_pdf_to_post.run
        ) as mock_add_pdf_to_post,
        patch("obstracts.server.models.File.create_embedding") as mock_create_embedding,
        patch("obstracts.cjob.tasks.download_pdf") as mock_download_pdf,
        patch.object(
            PostOnlyView, "remove_graph_objects"
        ) as mock_remove_graph_objects,
    ):
        mock_download_pdf.return_value = b"this is a pdf"
        mock_stixify_processor_cls.return_value = fake_stixifier_processor
        process_post.si(obstracts_job.id, post_id).delay()
        obstracts_job.refresh_from_db()
        file = models.File.objects.get(pk=post_id)
        mock_add_pdf_to_post.assert_called_once_with(str(obstracts_job.id), post_id)
        callback = fake_stixifier_processor.upload_to_arango.call_args.kwargs["before_upload"]
        storage = MagicMock()
        callback(storage)
        mock_remove_graph_objects.assert_called_once_with(file, storage)
        assert file.profile == obstracts_job.profile
        assert file.feed == obstracts_job.feed
        mock_stixify_processor_cls.assert_called_once()
        mock_stixify_processor_cls.return_value.setup.assert_called_once()
        assert mock_stixify_processor_cls.return_value.setup.call_args[0][1] == dict(
            _obstracts_feed_id=str(obstracts_job.feed.id), _obstracts_post_id=post_id
        )
        assert [
            x.removeprefix("tag.")
            for x in mock_stixify_processor_cls.return_value.setup.call_args[0][
                0
            ].labels
        ] == ["cat1", "cat2", "dog1", "dog2"]
        assert file.processed == True
        assert file.summary == fake_stixifier_processor.summary
        assert file.txt2stix_data == {
            "content_check": {
                "summary": "some summary",
                "explanation": "some explanation",
                "threat_score": 8,
                "describes_incident": True,
                "incident_classification": ["class1", "class2"],
            }
        }
        assert file.markdown_file.read() == b"Generated MD File"
        mock_create_embedding.assert_called_once_with(include_non_incident=False)
        assert obstracts_job.failed_processes == 5
        assert obstracts_job.processed_items == 13
        process_stream: io.BytesIO = mock_stixify_processor_cls.call_args[0][0]
        process_stream.seek(0)
        assert process_stream.getvalue() == file.post.description.encode()
        assert file.pdf_file.read() == mock_download_pdf.return_value
        mock_stixify_processor_cls.assert_called_once_with(
            process_stream,
            obstracts_job.profile,
            job_id="72e1ad04-8ce9-413d-b620-fe7c75dc0a39+164716d9-85af-4a81-8f71-9168db3fadf0",
            file2txt_mode="html" if is_full_text else "html_article",
            report_id=post_id,
            base_url=file.post.link,
        )


@pytest.mark.django_db
@pytest.mark.parametrize("admiralty_source_reliability", ["A", "B", "C", "D", "E", "F", None])
def test_process_post_admiralty_source_reliability(
    obstracts_job, fake_stixifier_processor, admiralty_source_reliability, settings
):
    post_id = "72e1ad04-8ce9-413d-b620-fe7c75dc0a39"
    obstracts_job.feed.admiralty_source_reliability = admiralty_source_reliability
    obstracts_job.feed.save()
    settings.CREATE_EMBEDDING_INCLUDE_NON_INCIDENT = True  # ensure consistent test environment

    with (
        patch("obstracts.cjob.tasks.StixifyProcessor") as mock_stixify_processor_cls,
        patch("obstracts.server.models.File.create_embedding") as mock_create_embedding,
        patch("obstracts.cjob.tasks.add_pdf_to_post.run"),
    ):
        mock_stixify_processor_cls.return_value = fake_stixifier_processor
        process_post.si(obstracts_job.id, post_id).delay()
        assert mock_stixify_processor_cls.return_value.setup.call_args[0][0].kwargs['admiralty_source_reliability'] == obstracts_job.feed.admiralty_source_reliability
        file = models.File.objects.get(pk=post_id)
        assert file.processed == True
        mock_create_embedding.assert_called_once_with(include_non_incident=True)


@pytest.mark.django_db
@pytest.mark.parametrize("generate_pdf,skip_pdf", [(True, False), (False, False), (True, True)])
def test_process_post_generate_pdf(
    obstracts_job, fake_stixifier_processor, generate_pdf, skip_pdf, settings
):
    post_id = "72e1ad04-8ce9-413d-b620-fe7c75dc0a39"
    obstracts_job.profile.generate_pdf = generate_pdf
    obstracts_job.profile.save()
    if skip_pdf:
        obstracts_job.extra = {"skip_pdf": True}
        obstracts_job.save(update_fields=["extra"])
    settings.CREATE_EMBEDDING_INCLUDE_NON_INCIDENT = True  # ensure consistent test environment

    with (
        patch("obstracts.cjob.tasks.StixifyProcessor") as mock_stixify_processor_cls,
        patch("obstracts.server.models.File.create_embedding") as mock_create_embedding,
        patch(
            "obstracts.cjob.tasks.add_pdf_to_post.run", side_effect=add_pdf_to_post.run
        ) as mock_add_pdf_to_post,
    ):
        mock_stixify_processor_cls.return_value = fake_stixifier_processor
        process_post.si(obstracts_job.id, post_id).delay()
        assert mock_add_pdf_to_post.called == (generate_pdf and not skip_pdf)
        file = models.File.objects.get(pk=post_id)
        assert file.processed == True
        mock_create_embedding.assert_called_once_with(include_non_incident=True)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "has_pdf_file,generate_pdf,expected",
    [
        (True, True, False),
        (True, False, False),
        (False, True, True),
        (False, False, False),
    ],
)
def test_process_post_generate_pdf_on_reprocess(
    obstracts_job_reprocess,
    fake_stixifier_processor,
    has_pdf_file,
    generate_pdf,
    expected,
):
    obstracts_job_reprocess.type = models.JobType.REPROCESS_POSTS
    post_id = "72e1ad04-8ce9-413d-b620-fe7c75dc0a39"
    obstracts_job_reprocess.profile.generate_pdf = generate_pdf
    obstracts_job_reprocess.profile.save()
    file = models.File.objects.get(pk=post_id)
    file.markdown_file.save("test.md", io.BytesIO(b"test content"))
    if has_pdf_file:
        file.pdf_file.save("existing.pdf", io.BytesIO(b"existing pdf content"))
    file.save()
    obstracts_job_reprocess.save()

    with (
        patch("obstracts.cjob.tasks.StixifyProcessor") as mock_stixify_processor_cls,
        patch("obstracts.server.models.File.create_embedding") as mock_create_embedding,
        patch(
            "obstracts.cjob.tasks.add_pdf_to_post.run",
        ) as mock_add_pdf_to_post,
    ):
        mock_stixify_processor_cls.return_value = fake_stixifier_processor
        process_post.si(obstracts_job_reprocess.id, post_id).delay()
        assert (
            mock_add_pdf_to_post.called == expected
        )  # should NOT be called on reprocess if pdf already exists
        file.refresh_from_db()
        assert file.processed == True
        mock_create_embedding.assert_called_once_with(include_non_incident=False)
        obstracts_job_reprocess.refresh_from_db()
        assert obstracts_job_reprocess.failed_processes == 0


@pytest.mark.django_db
def test_process_post_generate_pdf_on_reprocess__skip_extraction_no_existing_data(
    obstracts_job_reprocess, fake_stixifier_processor
):
    post_id = "72e1ad04-8ce9-413d-b620-fe7c75dc0a39"
    obstracts_job_reprocess.extra["skip_extraction"] = True
    obstracts_job_reprocess.profile.generate_pdf = False
    obstracts_job_reprocess.profile.save()
    file = models.File.objects.get(pk=post_id)
    file.markdown_file.save("test.md", io.BytesIO(b"test content"))
    file.txt2stix_data = None  # no existing extraction data
    file.save()
    obstracts_job_reprocess.save()

    with (
        patch("obstracts.cjob.tasks.StixifyProcessor") as mock_stixify_processor_cls,
    ):
        mock_stixify_processor_cls.return_value = fake_stixifier_processor
        process_post.si(obstracts_job_reprocess.id, post_id).delay()
        obstracts_job_reprocess.refresh_from_db()
        assert obstracts_job_reprocess.failed_processes == 1


@pytest.mark.django_db
def test_reprocess_post__skip_extraction__generates_md(
    obstracts_job_reprocess, fake_stixifier_processor
):
    post_id = "72e1ad04-8ce9-413d-b620-fe7c75dc0a39"
    obstracts_job_reprocess.extra["skip_extraction"] = False
    obstracts_job_reprocess.profile.generate_pdf = False
    obstracts_job_reprocess.profile.save()
    obstracts_job_reprocess.save()

    with (
        patch("obstracts.cjob.tasks.StixifyProcessor") as mock_stixify_processor_cls,
        patch("obstracts.server.models.File.create_embedding") as mock_create_embedding,
    ):
        mock_stixify_processor_cls.return_value = fake_stixifier_processor
        process_post.si(obstracts_job_reprocess.id, post_id).delay()
        obstracts_job_reprocess.refresh_from_db()
        fake_stixifier_processor.file2txt.assert_called_once()
        fake_stixifier_processor.upload_to_arango.assert_called_once()
        mock_create_embedding.assert_called_once_with(include_non_incident=False)
        assert obstracts_job_reprocess.failed_processes == 0


@pytest.mark.django_db
def test_process_post_with_incident(obstracts_job, fake_stixifier_processor):
    post_id = "72e1ad04-8ce9-413d-b620-fe7c75dc0a39"
    obstracts_job.processed_items = 12
    obstracts_job.save()
    with (
        patch("obstracts.cjob.tasks.StixifyProcessor") as mock_stixify_processor_cls,
    ):
        mock_stixify_processor_cls.return_value = fake_stixifier_processor
        process_post.si(obstracts_job.id, post_id).delay()
        file = models.File.objects.get(pk=post_id)
        assert file.ai_describes_incident == True
        assert file.ai_incident_summary == "some explanation"
        assert file.ai_incident_classification == ["class1", "class2"]


@pytest.mark.parametrize(
    "consent_setting",
    [
        models.PDFCookieConsentMode.disable_all_js,
        models.PDFCookieConsentMode.remove_cookie_elements,
    ],
)
@pytest.mark.django_db
def test_add_pdf_to_post(obstracts_job, consent_setting):
    post_id = "72e1ad04-8ce9-413d-b620-fe7c75dc0a39"
    feedp = models.FeedProfile.objects.get(
        feed_id=models.File.objects.get(pk=post_id).feed_id
    )
    feedp.pdfshift_cookie_settings = consent_setting
    feedp.save()

    with (patch("obstracts.cjob.tasks.download_pdf") as mock_download_pdf,):
        mock_download_pdf.return_value = b"assume this is a pdf"
        add_pdf_to_post(obstracts_job.id, post_id)
        mock_download_pdf.assert_called_once_with(
            "https://example.blog/3", cookie_consent_mode=consent_setting
        )
        post_file = models.File.objects.get(pk=post_id)
        assert post_file.pdf_file.read() == mock_download_pdf.return_value


@pytest.mark.django_db
def test_add_pdf_to_post__failure(obstracts_job):
    post_id = "72e1ad04-8ce9-413d-b620-fe7c75dc0a39"
    with (patch("obstracts.cjob.tasks.download_pdf") as mock_download_pdf,):
        mock_download_pdf.side_effect = Exception
        add_pdf_to_post(obstracts_job.id, post_id)
        mock_download_pdf.assert_called_once_with(
            "https://example.blog/3",
            cookie_consent_mode=models.PDFCookieConsentMode.disable_all_js,
        )
        obstracts_job.refresh_from_db()
        assert len(obstracts_job.errors) == 1


def test_download_pdf_sets_http_timeouts():
    with patch("obstracts.cjob.tasks.requests.post") as request:
        request.return_value.content = b"%PDF"
        assert download_pdf("https://example.test/post", is_demo=True) == b"%PDF"
        assert request.call_args.kwargs["timeout"] == (5, 45)
        assert request.call_args.kwargs["json"]["timeout"] == 30
        assert request.call_args.kwargs["json"]["sandbox"] is True
        request.return_value.raise_for_status.assert_called_once_with()


@pytest.mark.django_db
def test_late_pdf_failure_preserves_extraction_progress(obstracts_job):
    def fail_after_extraction(*args, **kwargs):
        models.Job.objects.filter(pk=obstracts_job.pk).update(
            state=models.JobState.PROCESSED,
            processed_items=3,
            errors=["extraction warning"],
        )
        raise TimeoutError("PDF response timed out")

    with patch("obstracts.cjob.tasks.download_pdf", side_effect=fail_after_extraction):
        add_pdf_to_post(obstracts_job.id, "72e1ad04-8ce9-413d-b620-fe7c75dc0a39")

    obstracts_job.refresh_from_db()
    assert obstracts_job.state == models.JobState.PROCESSED
    assert obstracts_job.processed_items == 3
    assert obstracts_job.failed_processes == 0
    assert obstracts_job.errors[0] == "extraction warning"
    assert obstracts_job.errors[1].endswith("PDF response timed out")


@pytest.fixture
def pdf_job(feed_with_posts, stixifier_profile):
    job = models.Job.objects.create(
        feed=feed_with_posts,
        profile=stixifier_profile,
        type=models.JobType.PDF_INDEX,
        id=uuid.uuid4(),
    )
    return job


@pytest.mark.django_db
def test_reindex_pdf_for_post_success(pdf_job):
    post_file = models.File.objects.first()
    post_file.profile.generate_pdf = True
    post_file.profile.save()

    with patch("obstracts.cjob.tasks.download_pdf") as mock_download_pdf:
        mock_download_pdf.return_value = b"pdf content"
        reindex_pdf_for_post.s(pdf_job.id, post_file.pk).delay()

    pdf_job.refresh_from_db()
    post_file.refresh_from_db()

    mock_download_pdf.assert_called_once_with(
        post_file.post.link,
        cookie_consent_mode=models.PDFCookieConsentMode.disable_all_js,
    )
    assert post_file.pdf_file.read() == b"pdf content"
    assert pdf_job.processed_items == 1
    assert pdf_job.failed_processes == 0
    assert not pdf_job.errors
    assert pdf_job.state == models.JobState.PROCESSING


@pytest.mark.django_db
def test_reindex_pdf_for_post_no_generate_pdf(pdf_job, stixifier_profile_no_pdf):
    post_file = models.File.objects.first()
    post_file.profile = stixifier_profile_no_pdf
    post_file.save()

    with patch("obstracts.cjob.tasks.download_pdf") as mock_download_pdf:
        reindex_pdf_for_post.s(pdf_job.id, post_file.pk).delay()

    pdf_job.refresh_from_db()
    mock_download_pdf.assert_not_called()
    assert not post_file.pdf_file
    assert pdf_job.failed_processes == 1
    assert pdf_job.errors == [f"cannot generate pdf for file {post_file.pk}"]


@pytest.mark.django_db
def test_reindex_pdf_for_post_download_fails(pdf_job):
    post_file = models.File.objects.first()
    post_file.profile.generate_pdf = True
    post_file.profile.save()

    with patch(
        "obstracts.cjob.tasks.download_pdf", side_effect=Exception("Download failed")
    ):
        reindex_pdf_for_post.s(pdf_job.id, post_file.pk).delay()

    pdf_job.refresh_from_db()
    assert not post_file.pdf_file
    assert pdf_job.failed_processes == 1
    assert pdf_job.errors == [f"process file to pdf failed for {post_file.pk}"]


@pytest.mark.django_db
def test_reindex_pdf_for_post_job_cancelled(pdf_job):
    post_file = models.File.objects.first()
    pdf_job.cancel()

    with patch("obstracts.cjob.tasks.download_pdf") as mock_download_pdf:
        reindex_pdf_for_post.s(pdf_job.id, post_file.pk).delay()

    mock_download_pdf.assert_not_called()


@pytest.mark.django_db
def test_create_pdf_reindex_job(feed_with_posts):
    with patch("obstracts.cjob.tasks.reindex_pdf_for_post.run") as mock_reindex:
        job = create_pdf_reindex_job(feed_with_posts, models.File.objects.all())
    assert mock_reindex.call_count == 4


@pytest.mark.django_db
def test_create_pdf_reindex_job__skips_no_pdf(
    feed_with_posts, stixifier_profile_no_pdf
):
    post_file = models.File.objects.first()
    post_file.profile = stixifier_profile_no_pdf
    post_file.save()
    with patch("obstracts.cjob.tasks.download_pdf") as mock_download_pdf:
        mock_download_pdf.return_value = b""
        job = create_pdf_reindex_job(feed_with_posts, models.File.objects.all())
    assert mock_download_pdf.call_count == 3
    job.refresh_from_db()
    assert job.failed_processes == 1
    assert job.processed_items == 3


@pytest.mark.django_db
def test_update_knowledgebase_task_success():
    import uuid
    job = models.Job.objects.create(
        id=uuid.uuid4(),
        type=models.JobType.SYNC_KNOWLEDGEBASE,
        state=models.JobState.PROCESSING,
        extra=dict(knowledgebase='capec'),
    )
    with patch("obstracts.cjob.tasks.helpers.run_on_collections") as mock_run:
        # no exception -> should set state to PROCESSED
        mock_run.return_value = None
        from obstracts.cjob.tasks import update_knowledgebase
        update_knowledgebase(job.id)
    job.refresh_from_db()
    assert job.completion_time != None
    assert job.state == models.JobState.PROCESSED


@pytest.mark.django_db
def test_update_knowledgebase_task_failure():
    import uuid

    job = models.Job.objects.create(
        id=uuid.uuid4(),
        type=models.JobType.SYNC_KNOWLEDGEBASE,
        state=models.JobState.PROCESSING,
        extra=dict(knowledgebase='cve'),
    )
    with patch(
        "obstracts.cjob.tasks.helpers.run_on_collections", side_effect=Exception("boom")
    ):
        from obstracts.cjob.tasks import update_knowledgebase

        update_knowledgebase(job.id)
    job.refresh_from_db()
    assert job.state == models.JobState.PROCESS_FAILED
    assert job.completion_time != None
    assert "boom" in job.errors[0]


@pytest.mark.django_db
def test_run_topic_embeddings_job_success(feed_with_posts):
    job = models.Job.objects.create(
        id=uuid.uuid4(),
        type=models.JobType.BUILD_EMBEDDINGS,
        state=models.JobState.PROCESSING,
    )
    files = list(models.File.objects.filter(feed=feed_with_posts).order_by("post_id"))
    for f in files:
        f.ai_describes_incident = True
        f.embedding = None
        f.save(update_fields=["ai_describes_incident", "embedding"])

    emb = DocumentEmbedding.objects.create(
        id=files[0].post_id,
        text="existing embedding",
        embedding=[0.0] * 512,
    )
    files[0].embedding = emb
    files[0].save(update_fields=["embedding"])

    with patch("obstracts.cjob.tasks._build_topic_embedding_for_post", return_value=("processed", None)) as mock_build:
        run_topic_embeddings_job(job.id, force=False)

    job.refresh_from_db()
    assert mock_build.call_count == 3
    assert job.processed_items == 3
    assert job.failed_processes == 0
    assert job.state == models.JobState.PROCESSED


@pytest.mark.django_db
def test_run_topic_embeddings_job_force_includes_existing(feed_with_posts):
    job = models.Job.objects.create(
        id=uuid.uuid4(),
        type=models.JobType.BUILD_EMBEDDINGS,
        state=models.JobState.PROCESSING,
    )
    files = list(models.File.objects.filter(feed=feed_with_posts).order_by("post_id"))
    for f in files:
        f.ai_describes_incident = True
        f.embedding = None
        f.save(update_fields=["ai_describes_incident", "embedding"])

    emb = DocumentEmbedding.objects.create(
        id=files[0].post_id,
        text="existing embedding",
        embedding=[0.0] * 512,
    )
    files[0].embedding = emb
    files[0].save(update_fields=["embedding"])

    with patch("obstracts.cjob.tasks._build_topic_embedding_for_post", return_value=("processed", None)) as mock_build:
        run_topic_embeddings_job(job.id, force=True)

    job.refresh_from_db()
    assert mock_build.call_count == 4
    assert job.processed_items == 4
    assert job.state == models.JobState.PROCESSED


@pytest.mark.django_db
def test_run_topic_embeddings_job_cancelled(feed_with_posts):
    job = models.Job.objects.create(
        id=uuid.uuid4(),
        type=models.JobType.BUILD_EMBEDDINGS,
        state=models.JobState.PROCESSING,
    )
    job.cancel()
    files = models.File.objects.filter(feed=feed_with_posts)
    files.update(ai_describes_incident=True, embedding=None)

    with patch("obstracts.cjob.tasks._build_topic_embedding_for_post", return_value=("processed", None)):
        run_topic_embeddings_job(job.id, force=False)

    job.refresh_from_db()
    assert job.state == models.JobState.CANCELLED


@pytest.mark.django_db
def test_run_topic_embeddings_job_include_non_incident_flag(feed_with_posts):
    files = list(models.File.objects.filter(feed=feed_with_posts).order_by("post_id"))
    for i, f in enumerate(files):
        f.ai_describes_incident = i < 2
        f.embedding = None
        f.save(update_fields=["ai_describes_incident", "embedding"])

    job_without_flag = models.Job.objects.create(
        id=uuid.uuid4(),
        type=models.JobType.BUILD_EMBEDDINGS,
        state=models.JobState.PROCESSING,
    )
    with patch("obstracts.cjob.tasks._build_topic_embedding_for_post", return_value=("processed", None)) as mock_build:
        run_topic_embeddings_job(job_without_flag.id, force=False, include_non_incident=False)

    assert mock_build.call_count == 2 # should only process the 2 files that describe an incident
    mock_build.assert_has_calls(
        [call(ANY, False, False), call(ANY, False, False)], any_order=True
    )  # should pass False for include_non_incident
    mock_build.reset_mock()

    job_with_flag = models.Job.objects.create(
        id=uuid.uuid4(),
        type=models.JobType.BUILD_EMBEDDINGS,
        state=models.JobState.PROCESSING,
    )
    with patch("obstracts.server.models.File.create_embedding") as mock_create_embedding:
        run_topic_embeddings_job(job_with_flag.id, force=False, include_non_incident=True)

    assert mock_create_embedding.call_count == 4
    mock_create_embedding.assert_has_calls([call(force=False, include_non_incident=True)] * 4, any_order=True)  # should default to False if include_non_incident is not passed


@pytest.mark.django_db
def test_run_topic_embeddings_job_include_non_incident_defaults_false(feed_with_posts):
    files = list(models.File.objects.filter(feed=feed_with_posts).order_by("post_id"))
    for i, f in enumerate(files):
        f.ai_describes_incident = i == 0
        f.embedding = None
        f.save(update_fields=["ai_describes_incident", "embedding"])

    job = models.Job.objects.create(
        id=uuid.uuid4(),
        type=models.JobType.BUILD_EMBEDDINGS,
        state=models.JobState.PROCESSING,
    )
    with patch("obstracts.cjob.tasks._build_topic_embedding_for_post", return_value=("processed", None)) as mock_build:
        run_topic_embeddings_job(job.id, force=False)

    assert mock_build.call_count == 1
    mock_build.assert_called_with(ANY, ANY, False)  # should default to False if include_non_incident is not passed


@pytest.mark.django_db
def test_run_topic_clusters_job_success():
    job = models.Job.objects.create(
        id=uuid.uuid4(),
        type=models.JobType.BUILD_CLUSTERS,
        state=models.JobState.PROCESSING,
    )

    with patch("obstracts.cjob.tasks.classifier_tasks.run_clustering") as mock_clustering:
        run_topic_clusters_job(job.id, force=True)

    job.refresh_from_db()
    assert mock_clustering.call_count == 1
    kwargs = mock_clustering.call_args.kwargs
    assert kwargs["force"] is True
    assert kwargs["workers"] >= 1
    assert callable(kwargs["should_cancel"])
    assert job.processed_items == 0
    assert job.state == models.JobState.PROCESSED


@pytest.mark.django_db
def test_run_topic_clusters_job_clustering_cancelled():
    job = models.Job.objects.create(
        id=uuid.uuid4(),
        type=models.JobType.BUILD_CLUSTERS,
        state=models.JobState.PROCESSING,
    )

    with patch(
        "obstracts.cjob.tasks.classifier_tasks.run_clustering",
        side_effect=classifier_tasks.ClusteringCancelled,
    ):
        run_topic_clusters_job(job.id, force=False)

    job.refresh_from_db()
    assert job.state == models.JobState.CANCELLED


@pytest.mark.django_db
def test_build_topic_clusters_wrapper_passes_force():
    job = models.Job.objects.create(
        id=uuid.uuid4(),
        type=models.JobType.BUILD_CLUSTERS,
        state=models.JobState.PROCESSING,
    )
    with patch("obstracts.cjob.tasks.run_topic_clusters_job") as mock_runner:
        build_topic_clusters.run(job.id, force=True)
    mock_runner.assert_called_once_with(job.id, force=True)



@pytest.mark.parametrize("enabled, expected_queue", [(True, "obstracts-reprocess"), (False, None)])
def test_reprocess_admission_and_dispatch_use_the_same_queue(settings, enabled, expected_queue):
    settings.ISOLATE_JOB_QUEUES = enabled
    workflow = extraction_chain(uuid.uuid4(), models.JobType.REPROCESS_POSTS)
    assert [task.options["queue"] for task in workflow.tasks] == [expected_queue, expected_queue]
    live = extraction_chain(uuid.uuid4(), models.JobType.FEED_INDEX)
    assert all(task.options["queue"] is None for task in live.tasks)
    backfill = extraction_chain(
        uuid.uuid4(),
        models.JobType.FEED_INDEX,
        retrieval_metadata={"worker_queue": "obstracts-reprocess"},
    )
    assert [task.options["queue"] for task in backfill.tasks] == [expected_queue, expected_queue]



@pytest.mark.django_db
def test_retrieval_handoff_waits_for_commit_and_keeps_backfill_queue(
    obstracts_job, settings, django_capture_on_commit_callbacks
):
    settings.ISOLATE_JOB_QUEUES = True
    retrieval = obstracts_job.history4feed_job
    retrieval.extra_data = {"worker_queue": "obstracts-reprocess"}
    retrieval.save(update_fields=["extra_data"])

    with patch.object(start_processing, "apply_async") as publish:
        with django_capture_on_commit_callbacks(execute=True):
            retrieval.update_state(h4f_models.JobState.SUCCESS)
            publish.assert_not_called()
        publish.assert_called_once_with((retrieval.id,), queue="obstracts-reprocess")



@pytest.mark.django_db
def test_post_claim_advances_once_and_rejects_duplicate_deliveries(obstracts_job):
    job_id = obstracts_job.id
    obstracts_job.update_state(models.JobState.PROCESSING)
    assert claim_post(job_id, 0, "original")
    assert not claim_post(job_id, 0, "duplicate")
    assert not claim_post(job_id, 1, "early")
    assert record_post_result(job_id, processed=1, claim=(0, "original"))
    assert not record_post_result(job_id, processed=1, claim=(0, "original"))
    assert not claim_post(job_id, 0, "duplicate")
    assert claim_post(job_id, 1, "next")
    obstracts_job.refresh_from_db()
    assert obstracts_job.next_post_index == 1
    assert obstracts_job.processed_items == 1


@pytest.mark.django_db
def test_recovery_fences_expired_attempt_and_republishes_checkpoint(
    obstracts_job, django_capture_on_commit_callbacks
):
    from datetime import timedelta
    from django.utils import timezone

    job_id = obstracts_job.id
    obstracts_job.update_state(models.JobState.PROCESSING)
    obstracts_job.processing_plan = [["post-id", None]]
    obstracts_job.save(update_fields=["processing_plan"])
    assert claim_post(job_id, 0, "lost-worker")

    with patch.object(process_post_batch, "apply_async") as publish:
        recover_stalled_extraction_jobs.run()
        publish.assert_not_called()

        obstracts_job.resume_after = timezone.now() - timedelta(seconds=1)
        obstracts_job.save(update_fields=["resume_after"])
        with django_capture_on_commit_callbacks(execute=True):
            recover_stalled_extraction_jobs.run()
            publish.assert_not_called()
        publish.assert_called_once_with((True, str(job_id), 0), queue=None)

    assert claim_post(job_id, 0, "replacement-worker")
    assert not record_post_result(job_id, processed=1, claim=(0, "lost-worker"))
    assert record_post_result(job_id, processed=1, claim=(0, "replacement-worker"))


@pytest.mark.django_db
def test_recovery_republishes_admission_after_lost_dispatch(
    obstracts_job, django_capture_on_commit_callbacks
):
    from datetime import timedelta
    from django.utils import timezone

    obstracts_job.processing_plan = [["post-id", None]]
    obstracts_job.resume_after = timezone.now() - timedelta(seconds=1)
    obstracts_job.save(update_fields=["processing_plan", "resume_after"])

    with patch("obstracts.cjob.tasks.extraction_chain") as workflow:
        with django_capture_on_commit_callbacks(execute=True):
            recover_stalled_extraction_jobs.run()
            workflow.return_value.apply_async.assert_not_called()

    workflow.assert_called_once_with(
        uuid.UUID(str(obstracts_job.id)),
        models.JobType.FEED_INDEX,
        retrieval_metadata=obstracts_job.history4feed_job.extra_data,
    )
    workflow.return_value.apply_async.assert_called_once_with()


@pytest.mark.django_db
def test_recovery_skips_post_after_repeated_worker_loss(
    obstracts_job, django_capture_on_commit_callbacks
):
    from datetime import timedelta
    from django.utils import timezone

    job_id = obstracts_job.id
    obstracts_job.update_state(models.JobState.PROCESSING)
    obstracts_job.processing_plan = [["unstable-post", None], ["next-post", None]]
    obstracts_job.save(update_fields=["processing_plan"])

    with patch.object(process_post_batch, "apply_async") as publish:
        for attempt in range(3):
            assert claim_post(job_id, 0, f"worker-{attempt}")
            obstracts_job.resume_after = timezone.now() - timedelta(seconds=1)
            obstracts_job.save(update_fields=["resume_after"])
            with django_capture_on_commit_callbacks(execute=True):
                recover_stalled_extraction_jobs.run()

    assert publish.call_args_list == [
        call((True, str(job_id), 0), queue=None),
        call((True, str(job_id), 0), queue=None),
        call((True, str(job_id), 1), queue=None),
    ]
    obstracts_job.refresh_from_db()
    assert obstracts_job.next_post_index == 1
    assert obstracts_job.post_recovery_attempts == 0
    assert obstracts_job.failed_processes == 1
    assert obstracts_job.errors == ["post at index 0 repeatedly lost its worker"]



@pytest.mark.django_db
def test_recovery_republishes_lost_handoff_before_extraction_plan(
    obstracts_job, django_capture_on_commit_callbacks
):
    from datetime import timedelta
    from django.utils import timezone

    retrieval = obstracts_job.history4feed_job
    with patch.object(start_processing, "apply_async") as publish:
        with django_capture_on_commit_callbacks(execute=True):
            retrieval.update_state(h4f_models.JobState.SUCCESS)
        publish.assert_called_once_with((retrieval.id,), queue=None)
        obstracts_job.refresh_from_db()
        assert obstracts_job.resume_after > timezone.now()
        assert obstracts_job.processing_plan is None

        publish.reset_mock()
        models.Job.objects.filter(pk=obstracts_job.pk).update(
            resume_after=timezone.now() - timedelta(seconds=1)
        )
        with django_capture_on_commit_callbacks(execute=True):
            recover_stalled_extraction_jobs.run()
            publish.assert_not_called()
        publish.assert_called_once_with((str(obstracts_job.id),), queue=None)



@pytest.mark.django_db
@pytest.mark.parametrize("cancel_during_extraction", [False, True])
def test_interrupted_extraction_keeps_published_report(
    obstracts_job_reprocess, fake_stixifier_processor, cancel_during_extraction
):
    post_id = "72e1ad04-8ce9-413d-b620-fe7c75dc0a39"
    job = obstracts_job_reprocess
    job.extra["skip_extraction"] = False
    job.profile.generate_pdf = False
    job.profile.save()
    job.save()
    models.File.objects.filter(pk=post_id).update(processed=True)

    def interrupt_extraction(_data, *, strict):
        assert strict is True
        if cancel_during_extraction:
            job.cancel()
            return fake_stixifier_processor.bundler
        raise RuntimeError("provider unavailable")

    fake_stixifier_processor.txt2stix.side_effect = interrupt_extraction

    with (
        patch("obstracts.cjob.tasks.StixifyProcessor", return_value=fake_stixifier_processor),
        patch("obstracts.server.views.PostOnlyView.remove_graph_objects") as remove,
    ):
        process_post.si(job.id, post_id).delay()

    remove.assert_not_called()
    fake_stixifier_processor.upload_to_arango.assert_not_called()
    assert models.File.objects.get(pk=post_id).processed
    job.refresh_from_db()
    assert job.failed_processes == (0 if cancel_during_extraction else 1)
    if cancel_during_extraction:
        assert job.state == models.JobState.CANCELLING


@pytest.mark.django_db
@pytest.mark.parametrize("markdown_state", ["available", "missing", "no_stored_content", "html_only_skip_pdf"])
def test_retry_extractions_uses_stored_content_only(
    obstracts_job_reprocess, fake_stixifier_processor, markdown_state
):
    post_id = "72e1ad04-8ce9-413d-b620-fe7c75dc0a39"
    job = obstracts_job_reprocess
    if markdown_state == "html_only_skip_pdf":
        job.extra.update(skip_extraction=False, skip_pdf=True)
    else:
        job.extra.update(skip_extraction=False, reuse_markdown=True)
    job.profile.generate_pdf = True
    job.profile.save()
    job.save()

    file = models.File.objects.get(pk=post_id)
    file.pdf_file = ""
    file.save(update_fields=["pdf_file"])
    if markdown_state == "available":
        file.markdown_file.save("original.md", io.BytesIO(b"Original Markdown"))
    else:
        file.markdown_file = "missing-markdown-for-retry.md"
        file.save(update_fields=["markdown_file"])
    original_markdown_name = file.markdown_file.name
    file.post.is_full_text = markdown_state != "no_stored_content"
    file.post.save(update_fields=["is_full_text"])

    with (
        patch("obstracts.cjob.tasks.StixifyProcessor", return_value=fake_stixifier_processor),
        patch("obstracts.server.models.File.create_embedding"),
        patch("obstracts.cjob.tasks.add_pdf_to_post.delay") as generate_pdf,
    ):
        process_post.si(job.id, post_id).delay()

    generate_pdf.assert_not_called()
    job.refresh_from_db()
    file.refresh_from_db()
    if markdown_state == "no_stored_content":
        assert job.failed_processes == 1
        fake_stixifier_processor.file2txt.assert_not_called()
        fake_stixifier_processor.txt2stix.assert_not_called()
    else:
        assert job.failed_processes == 0
        fake_stixifier_processor.txt2stix.assert_called_once_with(None, strict=True)
        if markdown_state == "available":
            fake_stixifier_processor.file2txt.assert_not_called()
            assert fake_stixifier_processor.output_md == "Original Markdown"
            assert file.markdown_file.name == original_markdown_name
        else:
            fake_stixifier_processor.file2txt.assert_called_once()


@pytest.mark.django_db
@pytest.mark.parametrize("source_changed", [False, True])
def test_resume_missing_stages_reuses_compatible_extraction_after_graph_failure(
    obstracts_job_reprocess, fake_stixifier_processor, source_changed
):
    post_id = "72e1ad04-8ce9-413d-b620-fe7c75dc0a39"
    job = obstracts_job_reprocess
    job.extra.update(
        skip_extraction=False, reuse_markdown=True, resume_missing_stages=True
    )
    job.save(update_fields=["extra"])

    file = models.File.objects.get(pk=post_id)
    file.markdown_file.save("repair-source.md", io.BytesIO(b"Saved article text"))
    saved_extraction = fake_stixifier_processor.txt2stix_data
    fake_stixifier_processor.upload_to_arango.side_effect = [
        RuntimeError("graph temporarily unavailable"),
        None,
    ]

    with (
        patch(
            "obstracts.cjob.tasks.StixifyProcessor",
            return_value=fake_stixifier_processor,
        ),
        patch("obstracts.server.models.File.create_embedding"),
        patch("obstracts.cjob.tasks.add_pdf_to_post.delay") as generate_pdf,
    ):
        process_post.si(job.id, post_id).delay()
        job.refresh_from_db()
        assert job.failed_processes == 1
        file.refresh_from_db()
        assert file.repair_checkpoint["extraction"]
        if source_changed:
            file.markdown_file.save("changed.md", io.BytesIO(b"Edited article text"))

        process_post.si(job.id, post_id).delay()

    generate_pdf.assert_not_called()
    fake_stixifier_processor.file2txt.assert_not_called()
    assert fake_stixifier_processor.txt2stix.call_args_list == [
        call(None, strict=True),
        call(None if source_changed else saved_extraction, strict=True),
    ]
    job.refresh_from_db()
    file.refresh_from_db()
    assert job.processed_items == 1
    assert file.processed
    assert file.repair_checkpoint["graph_published"] is True



@pytest.mark.django_db
def test_resume_missing_stages_skips_extraction_and_graph_after_embedding_failure(
    obstracts_job_reprocess, fake_stixifier_processor
):
    post_id = "72e1ad04-8ce9-413d-b620-fe7c75dc0a39"
    job = obstracts_job_reprocess
    job.extra.update(
        skip_extraction=False, reuse_markdown=True, resume_missing_stages=True
    )
    job.save(update_fields=["extra"])
    file = models.File.objects.get(pk=post_id)
    file.markdown_file.save("resume-embedding.md", io.BytesIO(b"Saved article text"))

    with (
        patch("obstracts.cjob.tasks.StixifyProcessor", return_value=fake_stixifier_processor),
        patch("obstracts.cjob.helpers.graph_matches_saved_report", return_value=True),
        patch(
            "obstracts.server.models.File.create_embedding",
            side_effect=[RuntimeError("embedding temporarily unavailable"), None],
        ) as embed,
        patch("obstracts.cjob.tasks.add_pdf_to_post.delay") as generate_pdf,
    ):
        process_post.si(job.id, post_id).delay()
        file.refresh_from_db()
        assert file.repair_checkpoint["graph_published"]
        assert file.txt2stix_data
        process_post.si(job.id, post_id).delay()

    assert embed.call_count == 2
    generate_pdf.assert_not_called()
    fake_stixifier_processor.file2txt.assert_not_called()
    fake_stixifier_processor.txt2stix.assert_called_once()
    fake_stixifier_processor.upload_to_arango.assert_called_once()
    job.refresh_from_db()
    assert (job.failed_processes, job.processed_items) == (1, 1)


@pytest.mark.django_db
def test_resume_missing_stages_complete_post_is_a_noop(
    obstracts_job_reprocess, fake_stixifier_processor, settings
):
    post_id = "72e1ad04-8ce9-413d-b620-fe7c75dc0a39"
    job = obstracts_job_reprocess
    job.extra.update(
        skip_extraction=False, reuse_markdown=True, resume_missing_stages=True
    )
    job.save(update_fields=["extra"])
    settings.CREATE_EMBEDDING_INCLUDE_NON_INCIDENT = False
    fake_stixifier_processor.txt2stix_data.content_check.describes_incident = False
    file = models.File.objects.get(pk=post_id)
    file.markdown_file.save("resume-complete.md", io.BytesIO(b"Saved article text"))

    with (
        patch(
            "obstracts.cjob.tasks.StixifyProcessor",
            return_value=fake_stixifier_processor,
        ) as processor,
        patch("obstracts.cjob.helpers.graph_matches_saved_report", return_value=True),
    ):
        process_post.si(job.id, post_id).delay()
        process_post.si(job.id, post_id).delay()

    processor.assert_called_once()
    fake_stixifier_processor.upload_to_arango.assert_called_once()
    job.refresh_from_db()
    assert (job.failed_processes, job.processed_items) == (0, 2)


@pytest.mark.django_db
def test_resume_missing_stages_checkpoints_html_conversion_before_extraction(
    obstracts_job_reprocess, fake_stixifier_processor
):
    post_id = "72e1ad04-8ce9-413d-b620-fe7c75dc0a39"
    job = obstracts_job_reprocess
    job.extra.update(
        skip_extraction=False, reuse_markdown=True, resume_missing_stages=True
    )
    job.save(update_fields=["extra"])
    file = models.File.objects.get(pk=post_id)
    file.markdown_file = ""
    file.save(update_fields=["markdown_file"])
    file.post.is_full_text = True
    file.post.save(update_fields=["is_full_text"])
    fake_stixifier_processor.output_md = "Generated MD File"
    fake_stixifier_processor.txt2stix.side_effect = [
        RuntimeError("model temporarily unavailable"),
        fake_stixifier_processor.bundler,
    ]

    with (
        patch("obstracts.cjob.tasks.StixifyProcessor", return_value=fake_stixifier_processor),
        patch("obstracts.server.models.File.create_embedding"),
        patch("obstracts.cjob.tasks.add_pdf_to_post.delay") as generate_pdf,
    ):
        process_post.si(job.id, post_id).delay()
        file.refresh_from_db()
        assert file.markdown_file
        process_post.si(job.id, post_id).delay()

    generate_pdf.assert_not_called()
    fake_stixifier_processor.file2txt.assert_called_once()
    fake_stixifier_processor.upload_to_arango.assert_called_once()
    job.refresh_from_db()
    assert (job.failed_processes, job.processed_items) == (1, 1)


@pytest.mark.django_db
@pytest.mark.parametrize("versioned_checkpoint", [False, True])
def test_resume_missing_stages_uses_verified_historical_graph(
    obstracts_job_reprocess, fake_stixifier_processor, versioned_checkpoint
):
    post_id = "72e1ad04-8ce9-413d-b620-fe7c75dc0a39"
    job = obstracts_job_reprocess
    job.extra.update(
        skip_extraction=False, reuse_markdown=True, resume_missing_stages=True
    )
    job.save(update_fields=["extra"])
    file = models.File.objects.get(pk=post_id)
    file.markdown_file.save("legacy.md", io.BytesIO(b"Saved article text"))
    file.profile = job.profile
    file.save(update_fields=["profile"])
    file.set_txt2stix_data(fake_stixifier_processor.txt2stix_data)
    if versioned_checkpoint:
        file.repair_checkpoint = {"key": {"txt2stix_version": "old"}, "graph_published": True}
        file.save(update_fields=["repair_checkpoint"])

    with (
        patch("obstracts.cjob.tasks.StixifyProcessor", return_value=fake_stixifier_processor),
        patch("obstracts.cjob.helpers.graph_matches_saved_report", return_value=True) as verify,
        patch("obstracts.server.models.File.create_embedding") as embed,
    ):
        process_post.si(job.id, post_id).delay()

    embed.assert_called_once()
    if versioned_checkpoint:
        verify.assert_not_called()
        fake_stixifier_processor.txt2stix.assert_called_once()
        fake_stixifier_processor.upload_to_arango.assert_called_once()
    else:
        verify.assert_called_once_with(file, job.profile, "Saved article text")
        fake_stixifier_processor.txt2stix.assert_not_called()
        fake_stixifier_processor.upload_to_arango.assert_not_called()
    job.refresh_from_db()
    assert (job.failed_processes, job.processed_items) == (0, 1)


@pytest.mark.django_db
def test_repair_refreshes_stale_embedding_and_reuses_current_vector(feed_with_posts):
    file = models.File.objects.get(pk="72e1ad04-8ce9-413d-b620-fe7c75dc0a39")
    file.embedding = models.DocumentEmbedding.objects.create(
        id=file.pk, text="previous extraction summary", embedding=[0.1] * 512
    )
    file.save(update_fields=["embedding"])

    with patch("obstracts.classifier.tasks._openai_client") as openai:
        create = openai.return_value.embeddings.create
        create.return_value.data = [SimpleNamespace(embedding=[0.2] * 512)]
        create.side_effect = RuntimeError("embedding unavailable")
        with pytest.raises(RuntimeError, match="embedding unavailable"):
            file.create_embedding(include_non_incident=True, refresh_if_stale=True)
        file.refresh_from_db()
        assert file.embedding.text == "previous extraction summary"

        create.side_effect = None
        file.create_embedding(include_non_incident=True, refresh_if_stale=True)
        file.refresh_from_db()
        assert file.embedding_matches_current_text()
        assert file.embedding.embedding[0] == pytest.approx(0.2)

        file.create_embedding(include_non_incident=True, refresh_if_stale=True)
        assert create.call_count == 2


@pytest.mark.django_db
def test_repair_resumes_failed_object_value_projection_without_republishing(
    obstracts_job_reprocess, fake_stixifier_processor
):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext
    from obstracts.server.values import values

    post_id = "72e1ad04-8ce9-413d-b620-fe7c75dc0a39"
    job = obstracts_job_reprocess
    job.extra.update(skip_extraction=False, reuse_markdown=True, resume_missing_stages=True)
    job.save(update_fields=["extra"])
    file = models.File.objects.get(pk=post_id)
    file.markdown_file.save("repair-values.md", io.BytesIO(b"Saved article text"))
    stale_id = "ipv4-addr--5927bde4-5119-52ec-a9ea-179f1b3ca763"
    new_id = "ipv4-addr--8bec92f5-a1aa-533e-b9a3-9cbdd4393d91"
    stale = models.ObjectValue.objects.create(
        file=file, stix_id=stale_id, type="ipv4-addr", values={"value": ["192.0.2.1"]}
    )
    surviving_duplicate = models.ObjectValue.objects.create(
        file_id="42a5d042-26fa-41f3-8850-307be3f330cf",
        stix_id=stale_id, type="ipv4-addr", values=stale.values, is_dupe=True,
    )

    def upload(*args, **kwargs):
        with CaptureQueriesContext(connection) as captured:
            for _ in range(2):
                values.process_uploaded_objects_hook(None, file.feed.vertex_collection, [{
                    "id": new_id, "type": "ipv4-addr", "value": "192.0.2.2",
                    "_stixify_report_id": f"report--{post_id}",
                }])
        assert not captured.captured_queries

    fake_stixifier_processor.upload_to_arango.side_effect = upload
    write_projection = values.persist_object_values
    with (
        patch("obstracts.cjob.tasks.StixifyProcessor", return_value=fake_stixifier_processor),
        patch("obstracts.cjob.helpers.graph_matches_saved_report", return_value=True),
        patch("obstracts.server.models.File.create_embedding"),
        patch.object(values, "persist_object_values", side_effect=RuntimeError("postgres unavailable")),
    ):
        process_post.si(job.id, post_id).delay()

    job.refresh_from_db()
    file.refresh_from_db()
    assert (job.failed_processes, job.processed_items) == (1, 0)
    assert file.repair_checkpoint["graph_published"]
    assert set(file.repair_checkpoint["pending_object_values"]) == {new_id}
    assert list(file.object_values.values_list("stix_id", flat=True)) == [stale_id]

    with (
        patch("obstracts.cjob.tasks.StixifyProcessor", return_value=fake_stixifier_processor),
        patch("obstracts.cjob.helpers.graph_matches_saved_report", return_value=True),
        patch("obstracts.server.models.File.create_embedding"),
        patch.object(values, "persist_object_values", wraps=write_projection) as persist,
    ):
        process_post.si(job.id, post_id).delay()

    persist.assert_called_once()
    fake_stixifier_processor.txt2stix.assert_called_once()
    fake_stixifier_processor.upload_to_arango.assert_called_once()
    file.refresh_from_db()
    job.refresh_from_db()
    surviving_duplicate.refresh_from_db()
    assert "pending_object_values" not in file.repair_checkpoint
    assert list(file.object_values.values_list("stix_id", flat=True)) == [new_id]
    assert not surviving_duplicate.is_dupe
    assert (job.failed_processes, job.processed_items) == (1, 1)
