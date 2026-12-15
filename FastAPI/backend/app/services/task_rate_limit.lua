-- Both windows use the same Redis clock. Zero limit disables a scope.
local function integer(raw, minimum, maximum)
    if not raw or #raw > 10 or not string.match(raw, "^%d+$") then
        error("invalid rate limit argument")
    end
    local number = tonumber(raw)
    if number < minimum or number > maximum then
        error("rate limit argument out of bounds")
    end
    return number
end

if #KEYS ~= 2 or KEYS[1] == KEYS[2] or #ARGV ~= 5
    or #ARGV[5] ~= 32 or not string.match(ARGV[5], "^%x+$") then
    return redis.error_reply("ERR invalid rate limit input")
end

local windows = {
    {key = KEYS[1], limit = integer(ARGV[1], 0, 10000), width = integer(ARGV[2], 1, 3600000), wait = 0},
    {key = KEYS[2], limit = integer(ARGV[3], 0, 10000), width = integer(ARGV[4], 1, 3600000), wait = 0},
}
if windows[1].limit == 0 and windows[2].limit == 0 then
    return redis.error_reply("ERR no rate limit window is enabled")
end

local clock = redis.call("TIME")
local now = tonumber(clock[1]) * 1000 + math.floor(tonumber(clock[2]) / 1000)
local member = ARGV[5]

-- Complete validation and read both windows before making any changes.
for _, window in ipairs(windows) do
    if window.limit > 0 then
        local kind = redis.call("TYPE", window.key).ok
        if kind ~= "none" and kind ~= "zset" then
            return redis.error_reply("ERR invalid rate limit key type")
        end
        if redis.call("ZSCORE", window.key, member) then
            return redis.error_reply("ERR duplicate rate limit member")
        end

        window.cutoff = now - window.width
        local minimum = "(" .. window.cutoff
        local active = redis.call("ZCOUNT", window.key, minimum, "+inf")
        if active >= window.limit then
            -- A changed threshold may require waiting for several entries to expire.
            local entry = redis.call("ZRANGE", window.key, minimum, "+inf",
                "BYSCORE", "LIMIT", active - window.limit, 1, "WITHSCORES")
            local score = tonumber(entry[2])
            if not score or score < 0 or score >= 2 ^ 53 or score ~= math.floor(score) then
                return redis.error_reply("ERR invalid rate limit score")
            end
            window.wait = score + window.width - now
        end
    end
end

local allowed = windows[1].wait == 0 and windows[2].wait == 0

-- Redis does not roll back a script that fails after its first write.
for _, window in ipairs(windows) do
    if window.limit > 0 then
        if not redis.acl_check_cmd("ZREMRANGEBYSCORE", window.key, "-inf", window.cutoff)
            or (allowed and (
                not redis.acl_check_cmd("ZADD", window.key, now, member)
                or not redis.acl_check_cmd("PEXPIRE", window.key, window.width)
            )) then
            return redis.error_reply("ERR rate limit write permission denied")
        end
    end
end

for _, window in ipairs(windows) do
    if window.limit > 0 then
        redis.call("ZREMRANGEBYSCORE", window.key, "-inf", window.cutoff)
        if allowed then
            redis.call("ZADD", window.key, now, member)
            redis.call("PEXPIRE", window.key, window.width)
        end
    end
end

return {windows[1].wait, windows[2].wait}
