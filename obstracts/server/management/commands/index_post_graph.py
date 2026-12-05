from uuid import UUID

from django.core.management.base import BaseCommand, CommandError
from dogesec_commons.objects.helpers import ArangoDBHelper

from obstracts.server.models import FeedProfile


class Command(BaseCommand):
    help = "Ensure the post-ID indexes for graph replacement on one existing feed."

    def add_arguments(self, parser):
        parser.add_argument("feed_id", type=UUID)

    def handle(self, *args, **options):
        feed_id = options["feed_id"]
        try:
            feed = FeedProfile.objects.get(pk=feed_id)
        except FeedProfile.DoesNotExist:
            raise CommandError(f"Feed {feed_id} does not exist.") from None

        database = ArangoDBHelper(None, None).db
        feed.ensure_post_graph_indexes(database)
        self.stdout.write(f"Post-ID graph indexes are ready for feed {feed_id}.")
