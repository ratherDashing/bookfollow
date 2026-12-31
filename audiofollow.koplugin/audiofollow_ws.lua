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

-- Start connecting without waiting: returns at once with a client whose `ready` is false.
-- Call :step() from a timer until it returns true (connected) or nil, err (failed).
-- Nothing here blocks, so a server that is down or slow cannot stall the reader's screen.
function WS.connect(host, port, path, timeout)
    local s = socket.tcp()
    s:settimeout(0)
    local ok, err = s:connect(host, port)
    if not ok and err ~= "timeout" and err ~= "Operation already in progress" then
        s:close()
        return nil, err
    end
    local self = setmetatable({ s = s, buf = "", frag = nil, closed = false, ready = false,
                                stage = "connect", host = host, port = port, path = path or "/",
                                deadline = socket.gettime() + (timeout or 6), head = "" }, WS)
    return self
end

function WS:_fail(err)
    self.closed = true
    pcall(function() self.s:close() end)
    return nil, err
end

function WS:step()
    if self.ready then return true end
    if self.closed then return nil, "closed" end
    if socket.gettime() > self.deadline then return self:_fail("timeout") end
    if self.stage == "connect" then
        local __, writable = socket.select(nil, { self.s }, 0)
        if not (writable and writable[1]) then return false end
        local ok, err = self.s:connect(self.host, self.port)      -- reports how the attempt ended
        if not ok and err ~= "already connected" then return self:_fail(err) end
        local key = mime.b64(randomBytes(16))
        local sent, serr = self.s:send(table.concat({
            "GET " .. self.path .. " HTTP/1.1",
            "Host: " .. self.host .. ":" .. self.port,
            "Upgrade: websocket",
            "Connection: Upgrade",
            "Sec-WebSocket-Key: " .. key,
            "Sec-WebSocket-Version: 13",
            "", "",
        }, "\r\n"))
        if not sent then return self:_fail(serr) end
        self.stage = "handshake"
        return false
    end
    -- handshake: collect the reply headers as they arrive
    local data, err, partial = self.s:receive(4096)
    local chunk = data or partial
    if chunk and #chunk > 0 then self.head = self.head .. chunk end
    if err == "closed" then return self:_fail("closed during handshake") end
    local stop = self.head:find("\r\n\r\n", 1, true)
    if not stop then return false end
    local status = self.head:match("^[^\r\n]*") or ""
    if not status:find(" 101", 1, true) then return self:_fail("handshake refused: " .. status) end
    self.buf = self.head:sub(stop + 4)        -- anything after the headers is already frames
    self.head = nil
    self.s:setoption("tcp-nodelay", true)
    self.ready = true
    self.last_rx = socket.gettime()
    return true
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
    -- our frames are small and fit the socket buffer; if one ever does not, drop the link
    -- and reconnect instead of making the reader wait
    local data = head .. mask .. table.concat(out)
    local ok, err, sent = self.s:send(data)
    if not ok and not (err == "timeout" and sent == #data) then self.closed = true end
    return ok, err
end

function WS:send(text)
    if self.closed or not self.ready then return nil, "closed" end
    return self:_frame(0x1, text)
end

-- Returns a list of complete text messages received since the last call.
function WS:poll()
    local msgs = {}
    if self.closed or not self.ready then return msgs end
    while true do
        local data, err, partial = self.s:receive(65536)
        local chunk = data or partial
        if chunk and #chunk > 0 then
            self.buf = self.buf .. chunk
            self.last_rx = socket.gettime()      -- the server pings every 20 s, so silence means a dead link
        end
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
    if not self.closed and self.ready then
        pcall(function() self:_frame(0x8, "") end)
        self.closed = true
    end
    pcall(function() self.s:close() end)
end

return WS
