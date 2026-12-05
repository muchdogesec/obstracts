import json
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.core.management import call_command, CommandError

from obstracts.server.management.commands.repair_post_batches import Command
from obstracts.server.models import File, Job, JobState


@pytest.mark.django_db
def test_plan_selects_only_hidden_posts_with_saved_content(
    tmp_path, feed_with_posts, stixifier_profile
):
    hidden, visible, deleted, markdown_only = feed_with_posts.feed.posts.order_by("pubdate", "pk")
    for post in (hidden, visible, deleted):
        post.is_full_text = True
        post.description = "<p>Saved article</p>"
        post.save(update_fields=["is_full_text", "description"])
    File.objects.filter(post__in=[hidden, deleted]).update(processed=False)
    markdown_only.is_full_text = False
    markdown_only.save(update_fields=["is_full_text"])
    File.objects.filter(post=markdown_only).update(processed=False, markdown_file="saved.md")
    File.objects.update_or_create(
        post=visible, defaults={"feed": feed_with_posts, "profile": stixifier_profile, "processed": True}
    )
    deleted.deleted_manually = True
    deleted.save(update_fields=["deleted_manually"])
    path = tmp_path / "repair.jsonl"

    call_command(
        "repair_post_batches", "plan", str(path), "--profile-id", str(stixifier_profile.pk),
        "--feed-id", str(feed_with_posts.pk), "--batch-size", "1",
    )

    metadata, *batches = [json.loads(line) for line in path.read_text().splitlines()]
    assert metadata["profile"] == str(stixifier_profile.pk)
    assert all(len(batch["posts"]) == 1 for batch in batches)
    assert {batch["posts"][0] for batch in batches} == {str(hidden.pk), str(markdown_only.pk)}
    assert not Job.objects.exists()


@pytest.mark.django_db
def test_run_reuses_one_saved_job_and_blocks_other_campaigns(
    tmp_path, feed_with_posts, stixifier_profile, django_capture_on_commit_callbacks
):
    post, next_post = feed_with_posts.feed.posts.order_by("pubdate", "pk")[:2]
    for candidate in (post, next_post):
        candidate.is_full_text = True
        candidate.description = "<p>Saved article</p>"
        candidate.save(update_fields=["is_full_text", "description"])
    File.objects.filter(post__in=[post, next_post]).update(processed=False)
    campaign = uuid4()
    manifest = tmp_path / "campaign.jsonl"
    manifest.write_text("\n".join([
        json.dumps({"version": 1, "campaign": str(campaign), "profile": str(stixifier_profile.pk),
                    "include_visible": False}),
        json.dumps({"feed": str(feed_with_posts.pk), "posts": [str(post.pk)]}),
        json.dumps({"feed": str(feed_with_posts.pk), "posts": [str(next_post.pk)]}),
    ]))

    with (
        patch.object(Command, "wait") as wait,
        patch("obstracts.cjob.tasks.extraction_chain") as publish,
        django_capture_on_commit_callbacks(execute=True),
    ):
        call_command("repair_post_batches", "run", str(manifest), "--through-batch", "1")
        call_command("repair_post_batches", "run", str(manifest), "--through-batch", "1")
        existing = Job.objects.get()
        assert [args[0].pk for args, _ in wait.call_args_list] == [existing.pk, existing.pk]
        with pytest.raises(CommandError, match="still active"):
            Command().admit(
                uuid4(), 1, stixifier_profile.pk, feed_with_posts.pk, [str(post.pk)], False
            )
        Job.objects.filter(pk=existing.pk).update(state=JobState.PROCESSED)
        call_command("repair_post_batches", "run", str(manifest), "--through-batch", "2")

    assert publish.return_value.apply_async.call_count == 2
    assert Job.objects.exclude(pk=existing.pk).get().processing_plan == [[str(next_post.pk), None]]
    assert existing.processing_plan == [[str(post.pk), None]]
    assert existing.extra["resume_missing_stages"] is True
    assert existing.extra["reuse_markdown"] is True
    assert existing.extra["skip_extraction"] is False
