"""Atomic, bounded Redis storage for eligible public resolve activity."""

from __future__ import annotations

import json
from dataclasses import dataclass
from uuid import uuid4

from redis import Redis
from redis.backoff import NoBackoff
from redis.retry import Retry

DAY = 86_400
GRACE = 300
RETENTION = 32 * DAY
MAX_WORKERS = 128
LEGACY_CAP = 10_000
PREFIX = "orrery:public-resolves:v1:"


@dataclass(frozen=True, slots=True)
class PublicationActivity:
    name: str
    generation: str
    since: float

    @property
    def field(self) -> str:
        return f"{self.generation}:{self.name}"


# All evidence and counters for a day share a key. A worker pins the nonce
# of the day's first hash it saw. It cannot certify work against a replacement.
_BEGIN = """
local nonce = redis.call('HGET', KEYS[1], 'nonce')
if not nonce and ARGV[1] == '1' then
    redis.call('HSET', KEYS[1], 'nonce', ARGV[2], 'workers', 0)
    redis.call('EXPIREAT', KEYS[1], ARGV[3])
    return ARGV[2]
end
return nonce
"""

_CHECKPOINT = """
if redis.call('HGET', KEYS[1], 'nonce') ~= ARGV[1]
    or redis.call('HEXISTS', KEYS[1], 'certificate') == 1 then
    return 0
end
if ARGV[2] == 'bad' then
    redis.call('HSET', KEYS[1], 'uncertain', 1)
    return 1
end
local worker = 'w:' .. ARGV[2]
local previous = redis.call('HGET', KEYS[1], worker)
if previous then
    local interval = cjson.decode(previous)
    if tonumber(interval[1]) ~= tonumber(ARGV[3]) or tonumber(interval[2]) > tonumber(ARGV[4]) then
        redis.call('HSET', KEYS[1], 'uncertain', 1)
        return 0
    end
else
    if tonumber(redis.call('HGET', KEYS[1], 'workers')) >= tonumber(ARGV[5]) then
        redis.call('HSET', KEYS[1], 'uncertain', 1)
        return 0
    end
    redis.call('HINCRBY', KEYS[1], 'workers', 1)
end
redis.call('HSET', KEYS[1], worker, cjson.encode({ARGV[3], ARGV[4]}))
return 1
"""

_RECORD = """
if redis.call('HGET', KEYS[1], 'nonce') ~= ARGV[1]
    or redis.call('HEXISTS', KEYS[1], 'certificate') == 1 then
    return 0
end
if redis.call('EXISTS', KEYS[6]) == 1 then
    return 1
end
local field = 'c:' .. ARGV[2]
local count = tonumber(redis.call('HGET', KEYS[1], field) or '0')
if count >= 2147483647 then
    redis.call('HSET', KEYS[1], 'uncertain', 1, 'q:' .. ARGV[2], 1)
    return 1
end
redis.call('HINCRBY', KEYS[1], field, 1)
redis.call('ZADD', KEYS[5], ARGV[4], ARGV[2])
redis.call('ZREMRANGEBYSCORE', KEYS[2], '-inf', '(' .. ARGV[5])
redis.call('ZREMRANGEBYSCORE', KEYS[5], '-inf', '(' .. ARGV[7])
local id = redis.call('INCR', KEYS[4])
redis.call('ZADD', KEYS[2], ARGV[4], id .. ':' .. ARGV[3])
local size = redis.call('ZCARD', KEYS[2])
if size > tonumber(ARGV[6]) then
    local lost = redis.call('ZRANGE', KEYS[2], 0, size - tonumber(ARGV[6]) - 1, 'WITHSCORES')
    local until_at = tonumber(lost[#lost]) + 86400 * 7
    local previous = tonumber(redis.call('GET', KEYS[3]) or '0')
    if until_at > previous then
        redis.call('SET', KEYS[3], until_at, 'EXAT', math.floor(until_at) + 1)
    end
    redis.call('ZREMRANGEBYRANK', KEYS[2], 0, size - tonumber(ARGV[6]) - 1)
end
redis.call('EXPIREAT', KEYS[2], math.floor(tonumber(ARGV[4])) + 86400 * 7 + 1)
redis.call('EXPIREAT', KEYS[4], math.floor(tonumber(ARGV[4])) + 86400 * 7 + 1)
redis.call('EXPIREAT', KEYS[5], math.floor(tonumber(ARGV[4])) + 86400 * 33 + 1)
return 1
"""

_CERTIFY = """
if redis.call('HGET', KEYS[1], 'nonce') ~= ARGV[1]
    or redis.call('HEXISTS', KEYS[1], 'certificate') == 1
    or redis.call('HEXISTS', KEYS[1], 'uncertain') == 1 then
    return 0
end
local workers = cjson.decode(ARGV[2])
if tonumber(redis.call('HGET', KEYS[1], 'workers')) ~= #workers then
    return 0
end
for _, expected in ipairs(workers) do
    local raw = redis.call('HGET', KEYS[1], 'w:' .. expected[1])
    if not raw then
        return 0
    end
    local recorded = cjson.decode(raw)
    if tonumber(recorded[1]) > expected[2] or tonumber(recorded[2]) < expected[3] then
        return 0
    end
end
redis.call('HSET', KEYS[1], 'certificate', 'complete')
return 1
"""

_LEGACY_READ = """
local until_at = tonumber(redis.call('GET', KEYS[2]) or '0')
if until_at >= tonumber(ARGV[1]) then
    return false
end
return redis.call('ZRANGEBYSCORE', KEYS[1], ARGV[2], ARGV[1], 'WITHSCORES')
"""

_REVOKE = """
redis.call('SET', KEYS[2], '1', 'EX', ARGV[4])
redis.call('ZREM', KEYS[3], ARGV[1])
for index = 4, #KEYS do
    redis.call('HDEL', KEYS[index], 'c:' .. ARGV[1], 'q:' .. ARGV[1])
end
local members = redis.call('ZRANGE', KEYS[1], 0, -1)
for _, item in ipairs(members) do
    local _, stop = string.find(item, ':', 1, true)
    local event = cjson.decode(string.sub(item, stop + 1))
    if event[1] == ARGV[2] and event[2] == ARGV[3] then
        redis.call('ZREM', KEYS[1], item)
    end
end
"""


class ActivityStorage:
    def __init__(self, redis: Redis) -> None:
        self.redis = redis

    @classmethod
    def connect(cls, url: str) -> ActivityStorage:
        return cls(
            Redis.from_url(
                url,
                decode_responses=True,
                socket_timeout=0.12,
                socket_connect_timeout=0.12,
                retry=Retry(NoBackoff(), 0),
            )
        )

    def begin(self, day: int, *, create: bool) -> str | None:
        return self.redis.eval(
            _BEGIN, 1, self._day(day), int(create), uuid4().hex, day + DAY + RETENTION
        )

    def checkpoint(self, day: int, nonce: str, worker: str, since: float, through: float) -> bool:
        return bool(
            self.redis.eval(
                _CHECKPOINT, 1, self._day(day), nonce, worker, since, through, MAX_WORKERS
            )
        )

    def invalidate(self, day: int, nonce: str) -> None:
        self.redis.eval(_CHECKPOINT, 1, self._day(day), nonce, "bad")

    def record(
        self, day: int, nonce: str, publication: PublicationActivity, completed_at: float
    ) -> bool:
        return bool(
            self.redis.eval(
                _RECORD,
                6,
                self._day(day),
                PREFIX + "rolling",
                PREFIX + "overflow",
                PREFIX + "sequence",
                PREFIX + "tracked",
                self._revoked(publication.generation),
                nonce,
                publication.field,
                json.dumps((publication.name, publication.generation), separators=(",", ":")),
                completed_at,
                completed_at - 7 * DAY,
                LEGACY_CAP,
                completed_at - RETENTION - DAY,
            )
        )

    def certify(
        self, day: int, nonce: str, intervals: tuple[tuple[str, float, float], ...]
    ) -> bool:
        return bool(
            self.redis.eval(
                _CERTIFY, 1, self._day(day), nonce, json.dumps(intervals, separators=(",", ":"))
            )
        )

    def read_days(
        self, days: list[int], publications: tuple[PublicationActivity, ...]
    ) -> list[list[str | None]]:
        fields = ["certificate", "uncertain"]
        for publication in publications:
            fields.extend(("c:" + publication.field, "q:" + publication.field))
        fields.append("nonce")
        with self.redis.pipeline(transaction=False) as pipe:
            for day in days:
                pipe.hmget(self._day(day), fields)
            return pipe.execute()

    def quarantine(self, day: int, publication: PublicationActivity) -> bool:
        script = """
        if redis.call('EXISTS', KEYS[1]) == 0 then
            return 0
        end
        redis.call('HSET', KEYS[1], ARGV[1], 1)
        return 1
        """
        return bool(self.redis.eval(script, 1, self._day(day), "q:" + publication.field))

    def legacy(self, now: float, *, since: float = 0) -> list[tuple[str, str, int]] | None:
        raw = self.redis.eval(
            _LEGACY_READ, 2, PREFIX + "rolling", PREFIX + "overflow", now, max(since, now - 7 * DAY)
        )
        if raw is None:
            return None
        return [
            (*json.loads(raw[index].partition(":")[2]), int(float(raw[index + 1]) // DAY) * DAY)
            for index in range(0, len(raw), 2)
        ]

    def tracked(self, now: float) -> list[str]:
        return self.redis.zrangebyscore(PREFIX + "tracked", now - RETENTION - DAY, "+inf")

    def revoke(self, now: float, publication: PublicationActivity) -> None:
        day = int(now // DAY) * DAY
        days = tuple(self._day(day - index * DAY) for index in range(33))
        self.redis.eval(
            _REVOKE,
            3 + len(days),
            PREFIX + "rolling",
            self._revoked(publication.generation),
            PREFIX + "tracked",
            *days,
            publication.field,
            publication.name,
            publication.generation,
            RETENTION + DAY,
        )

    @staticmethod
    def _day(day: int) -> str:
        return f"{PREFIX}day:{day}"

    @staticmethod
    def _revoked(generation: str) -> str:
        return PREFIX + "revoked:" + generation
