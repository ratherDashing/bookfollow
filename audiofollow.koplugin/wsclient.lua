-- Minimal non-blocking WebSocket client (RFC 6455, text frames) on luasocket.
-- Plain ws:// only: it is meant for a server on the home LAN.
local bit = require("bit")
local mime = require("mime")
local socket = require("socket")

local WS = {}
WS.__index = WS

local function randomBytes(n)
    local t = {}
    for i = 1, n do t[i] = string.char(math.random(0, 255)) end
    return table.concat(t)
end

function WS.connect(host, port, path, timeout)
    local s = socket.tcp()
    s:settimeout(timeout or 4)
    local ok, err = s:connect(host, port)
    if not ok then s:close() return nil, err end
    local key = mime.b64(randomBytes(16))
    s:send(table.concat({
        "GET " .. (path or "/") .. " HTTP/1.1",
        "Host: " .. host .. ":" .. port,
        "Upgrade: websocket",
        "Connection: Upgrade",
        "Sec-WebSocket-Key: " .. key,
        "Sec-WebSocket-Version: 13",
        "", "",
    }, "\r\n"))
    local status = s:receive("*l")
    if not status or not status:find(" 101", 1, true) then
        s:close()
        return nil, "handshake refused: " .. tostring(status)
    end
    while true do
        local line, lerr = s:receive("*l")
        if not line then s:close() return nil, lerr end
        if line == "" then break end
    end
    s:settimeout(0)
    s:setoption("tcp-nodelay", true)
    return setmetatable({ s = s, buf = "", frag = nil, closed = false }, WS)
end

function WS:_frame(opcode, payload)
    payload = payload or ""
    local len = #payload
    local head
    if len < 126 then
        head = string.char(0x80 + opcode, 0x80 + len)
    elseif len < 65536 then
        head = string.char(0x80 + opcode, 0x80 + 126, bit.rshift(len, 8), bit.band(len, 0xFF))
    else
        head = string.char(0x80 + opcode, 0x80 + 127, 0, 0, 0, 0,
            bit.band(bit.rshift(len, 24), 0xFF), bit.band(bit.rshift(len, 16), 0xFF),
            bit.band(bit.rshift(len, 8), 0xFF), bit.band(len, 0xFF))
    end
    local mask = randomBytes(4)
    local m = { mask:byte(1, 4) }
    local out = {}
    for i = 1, len do
        out[i] = string.char(bit.bxor(payload:byte(i), m[(i - 1) % 4 + 1]))
    end
    -- our frames are small; a short blocking send keeps them whole
    self.s:settimeout(2)
    local ok, err = self.s:send(head .. mask .. table.concat(out))
    self.s:settimeout(0)
    if not ok then self.closed = true end
    return ok, err
end

function WS:send(text)
    if self.closed then return nil, "closed" end
    return self:_frame(0x1, text)
end

-- Returns a list of complete text messages received since the last call.
function WS:poll()
    local msgs = {}
    if self.closed then return msgs end
    while true do
        local data, err, partial = self.s:receive(65536)
        local chunk = data or partial
        if chunk and #chunk > 0 then self.buf = self.buf .. chunk end
        if err == "closed" then self.closed = true break end
        if not data then break end
    end
    while true do
        local buf = self.buf
        if #buf < 2 then break end
        local b1, b2 = buf:byte(1, 2)
        local fin = bit.band(b1, 0x80) ~= 0
        local opcode = bit.band(b1, 0x0F)
        local len = bit.band(b2, 0x7F)
        local pos = 3
        if len == 126 then
            if #buf < 4 then break end
            local a, b = buf:byte(3, 4)
            len = a * 256 + b
            pos = 5
        elseif len == 127 then
            if #buf < 10 then break end
            local b5, b6, b7, b8 = buf:byte(7, 10)
            len = ((b5 * 256 + b6) * 256 + b7) * 256 + b8
            pos = 11
        end
        if #buf < pos + len - 1 then break end   -- server frames are never masked
        local payload = buf:sub(pos, pos + len - 1)
        self.buf = buf:sub(pos + len)
        if opcode == 0x9 then
            self:_frame(0xA, payload)            -- ping -> pong
        elseif opcode == 0x8 then
            self.closed = true
            break
        elseif opcode == 0x1 or opcode == 0x0 then
            self.frag = (self.frag or "") .. payload
            if fin then
                msgs[#msgs + 1] = self.frag
                self.frag = nil
            end
        end
    end
    return msgs
end

function WS:close()
    if not self.closed then
        pcall(function() self:_frame(0x8, "") end)
        self.closed = true
    end
    pcall(function() self.s:close() end)
end

return WS
