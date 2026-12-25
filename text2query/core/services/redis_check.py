import redis
import os

_redis = None

def get_redis():
    global _redis

    REDIS_URL = os.getenv("REDIS_URL")
    if not REDIS_URL:
        return None  # caching is optional

    if _redis == None:
        try:
            options = {"decode_responses": True, "socket_connect_timeout": 2, "socket_timeout": 2}
            if REDIS_URL.startswith("rediss://"):
                options["ssl_cert_reqs"] = None  # only TLS connections accept this
            _redis = redis.from_url(REDIS_URL, **options)
            _redis.ping()
        except Exception as e:
            print(f"Redis connection error: {e}")
            _redis = None

    return _redis


def get_cache(key):

    r = get_redis()
    if r is None:
        return None

    try:
        return r.get(key)
    except redis.RedisError:
        return None


def set_cache(key, value, ttl=3600):
    r = get_redis()
    if r is None:
        print("Redis not available")
        return
    try:
        if ttl:
            result = r.set(key, value, ex=ttl)
            print(f"set_cache result: {result}, key: {key}")
        else:
            result = r.set(key, value)
            print(f"set_cache result: {result}, key: {key}")
    except Exception as e:  
        print(f"set_cache error: {e}")