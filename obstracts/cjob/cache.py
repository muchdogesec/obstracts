from django.core.cache.backends.redis import RedisCache
from redis.exceptions import WatchError


class FeedLockCache(RedisCache):
    """Conditionally renew or remove a lock using the normal Django cache key."""

    def change_lock(self, key, expected_owner, *, timeout=None):
        key = self.make_and_validate_key(key)
        client = self._cache.get_client(key, write=True)
        with client.pipeline() as pipe:
            try:
                pipe.watch(key)
                raw = pipe.get(key)
                if raw is None or self._cache._serializer.loads(raw) != expected_owner:
                    return False
                pipe.multi()
                if timeout is None:
                    pipe.delete(key)
                else:
                    pipe.expire(key, timeout)
                return bool(pipe.execute()[0])
            except WatchError:
                return False
