-- Single instance: the stream and quota index are in the same namespace and logical DB.
local stream, index = KEYS[1], KEYS[2]
local proposed, generation, seq, mark, payload = ARGV[1], tonumber(ARGV[2]), tonumber(ARGV[3]), tonumber(ARGV[4]), ARGV[5]
local maxlen, capacity, ttl = tonumber(ARGV[6]), tonumber(ARGV[7]), tonumber(ARGV[8])
local expected = ARGV[9]
local function integer(n, low, high)
    return n and n == math.floor(n) and n >= low and n <= high
end
if #proposed ~= 32 or not string.match(proposed, "^[a-f0-9]+$")
    or not integer(generation, 1, 1000000) or not integer(seq, 0, 1000000)
    or not integer(mark, 0, 128) or (seq > 0) == (mark > 0)
    or #payload > 1024 or not integer(maxlen, 1, 96) or not integer(capacity, 1, 128)
    or not integer(ttl, 1, 1800000) then
    return redis.error_reply("invalid progress parameters")
end
local stream_type, index_type = redis.call("TYPE", stream).ok, redis.call("TYPE", index).ok
if (stream_type ~= "none" and stream_type ~= "stream")
    or (index_type ~= "none" and index_type ~= "zset") then
    return redis.error_reply("invalid progress key type")
end
local flow, high, mask, ordinal = proposed, 0, 0, 0
local last = redis.call("XREVRANGE", stream, "+", "-", "COUNT", 1)
if expected ~= "" and #last == 0 then return "reset" end
if #last > 0 then
    local fields = last[1][2]
    local row = {}
    for i = 1, #fields, 2 do row[fields[i]] = fields[i+1] end
    local old_generation = tonumber(row.g)
    flow, ordinal = row.f, tonumber(row.n)
    if not old_generation or not ordinal or not flow then
        return redis.error_reply("invalid progress state")
    end
    if expected ~= "" and expected ~= flow then return "reset" end
    if old_generation > generation then return "stale" end
    if old_generation == generation then
        high, mask = tonumber(row.h), tonumber(row.b)
        if not high or not mask then return redis.error_reply("invalid progress state") end
        if (seq > 0 and seq <= high) or (mark > 0 and bit.band(mark, mask) ~= 0) then
            return "duplicate"
        end
        if bit.band(mask, 176) ~= 0 then return "stale" end
    end
end
local t = redis.call("TIME")
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
local expiry = now + ttl
high = math.max(high, seq)
mask = bit.bor(mask, mark)
if not redis.acl_check_cmd("ZREMRANGEBYSCORE", index, "-inf", now)
    or not redis.acl_check_cmd("ZADD", index, expiry, stream)
    or not redis.acl_check_cmd("XADD", stream, "*", "f", flow)
    or not redis.acl_check_cmd("PEXPIREAT", stream, expiry) then
    return redis.error_reply("progress keys cannot be written")
end
redis.call("ZREMRANGEBYSCORE", index, "-inf", now)
if not redis.call("ZSCORE", index, stream) and redis.call("ZCARD", index) >= capacity then
    return "full"
end
redis.call("ZADD", index, expiry, stream)
redis.call("XADD", stream, "MAXLEN", "=", maxlen, "*",
    "f", flow, "g", generation, "h", high, "b", mask, "n", ordinal + 1, "p", payload)
redis.call("PEXPIREAT", stream, expiry)
return "written"
