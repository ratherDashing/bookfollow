--[[
Follow audiobook: keeps the page in step with the audiobook playing in Audiobookshelf.

The home server's "bookfollow" service knows where the narration is (from
Audiobookshelf) and which text that is (from BookBridge's alignment). It pushes,
over a websocket, the current audio time, speed and a list of
{audio time, text position} points for the next few minutes. Between pushes
this plugin runs its own clock and turns the page when the narration moves on.
]]
local Blitbuffer = require("ffi/blitbuffer")
local DataStorage = require("datastorage")
local Device = require("device")
local Event = require("ui/event")
local Geom = require("ui/geometry")
local InfoMessage = require("ui/widget/infomessage")
local InputDialog = require("ui/widget/inputdialog")
local NetworkMgr = require("ui/network/manager")
local Notification = require("ui/widget/notification")
local Size = require("ui/size")
local UIManager = require("ui/uimanager")
local WidgetContainer = require("ui/widget/container/widgetcontainer")
local lfs = require("libs/libkoreader-lfs")
local logger = require("logger")
local rapidjson = require("rapidjson")
local socket = require("socket")
local _ = require("gettext")

local WS = require("audiofollow_ws")

local DEFAULT_SERVER = ""       -- set under Follow audiobook > Server, e.g. 192.168.1.10:8092
local TICK = 1.0            -- longest sleep between checks while following
local IDLE_STOP = 15 * 60   -- stop following after this long with nothing playing
local LINK_SILENCE = 50     -- the server pings every 20 s; this long without a byte = dead link
local HAND_TURN_HOLD = 20   -- after the reader turns a page by hand, leave the page alone this long

local AudioFollow = WidgetContainer:extend{
    name = "audiofollow",
    is_doc_only = false,
}

local active   -- only one instance (file manager or reader) may hold the link

-- first entry of the Tools menu, not on its second page
for __, mod in ipairs({ "ui/elements/reader_menu_order", "ui/elements/filemanager_menu_order" }) do
    local ok, order = pcall(require, mod)
    if ok and type(order) == "table" and type(order.tools) == "table" then
        for i = #order.tools, 1, -1 do
            if order.tools[i] == "audiofollow" then table.remove(order.tools, i) end
        end
        table.insert(order.tools, 1, "audiofollow")
    end
end

function AudioFollow:init()
    if active and active ~= self then pcall(active.onCloseWidget, active) end
    active = self
    self.server = G_reader_settings:readSetting("audiofollow_server") or DEFAULT_SERVER
    self.lead = G_reader_settings:readSetting("audiofollow_lead") or 0.0
    -- maintenance link is switched by a marker file, so it can be set while KOReader runs
    local dev_file = DataStorage:getSettingsDir() .. "/audiofollow_dev"
    self.dev_link = lfs.attributes(dev_file, "mode") == "file"
    if self.dev_link and self.server == "" then
        -- the marker file may hold the server address (host:port) on its first line
        local f = io.open(dev_file)
        if f then
            self.server = (f:read("*l") or ""):match("^%s*(%S*)") or ""
            f:close()
        end
    end
    self.hl_style = G_reader_settings:readSetting("audiofollow_style") or "shade"
    self.following = false
    self.points = {}
    self.page_cache = {}
    self.split_cache = {}
    self.tick_fn = function() self:tick() end
    if self.ui and self.ui.menu then
        self.ui.menu:registerToMainMenu(self)
    end
    if self.dev_link then
        -- maintenance link: lets the server's admin line start following or restart KOReader
        UIManager:scheduleIn(5, function() self:ensureLink(true) end)
    end
end

-- ---------------------------------------------------------------- where is this sentence in the audio

function AudioFollow:onReaderReady()
    if not (self.ui and self.ui.rolling) then return end
    pcall(self.addJumpButtons, self)
    if not (Device:isTouchDevice() and self.ui.registerTouchZones) then return end
    self.ui:registerTouchZones({
        {
            id = "audiofollow_hold",
            ges = "hold",
            screen_zone = { ratio_x = 0, ratio_y = 0, ratio_w = 1, ratio_h = 1 },
            overrides = { "readerhighlight_hold" },
            handler = function(ges) return self:onHoldJump(ges) end,
        },
    })
end

-- a dozen words starting at a text position, as text the server can find in the book
function AudioFollow:textFrom(pos0, pos1, fallback)
    local doc = self.ui.document
    if type(pos0) ~= "string" then return nil end
    local last = type(pos1) == "string" and pos1 or pos0
    for __ = 1, 12 do
        local ok2, nxt = pcall(doc.getNextVisibleWordEnd, doc, last)
        if not ok2 or not nxt or nxt == last then break end
        last = nxt
    end
    local ok3, text = pcall(doc.getTextFromXPointers, doc, pos0, last)
    if not ok3 or type(text) ~= "string" or text == "" then text = fallback end
    if not text or text == "" then return nil end
    local frac = 0
    local okp, page = pcall(doc.getPageFromXPointer, doc, pos0)
    local pages = doc:getPageCount()
    if okp and page and pages and pages > 0 then frac = (page - 0.5) / pages end
    return text, frac
end

-- ask the server where the sentence at this position is in the audiobook; the answer is shown
-- when it comes (onMessage, "seek"). Nothing is changed anywhere.
function AudioFollow:askAudioTime(pos0, pos1, fallback)
    if not (self.following and self.ws and self.ws.ready and self.ui.rolling) then return false end
    local text, frac = self:textFrom(pos0, pos1, fallback)
    if not text then
        UIManager:show(InfoMessage:new{ text = _("Could not read the text at that spot."), timeout = 3 })
        return false
    end
    self:sendJson{ type = "seek", text = text, frac = frac }
    return true
end

function AudioFollow:onHoldJump(ges)
    if not (self.following and self.ws and self.ws.ready and self.ui.rolling
            and G_reader_settings:isTrue("audiofollow_hold_time")) then
        return false       -- not ours: the normal long-press (highlight, dictionary) goes ahead
    end
    local doc = self.ui.document
    local pos = self.ui.view:screenToPageTransform(ges.pos)
    local ok, w = pcall(doc.getWordFromPosition, doc, pos)
    if not ok or type(w) ~= "table" or type(w.pos0) ~= "string" then return false end
    return self:askAudioTime(w.pos0, w.pos1, w.word)
end

-- "Audiobook time here" in the dictionary popup and in the selection menu, while following
function AudioFollow:addJumpButtons()
    local label = _("Audiobook time here")
    local dict = self.ui.dictionary
    if dict and dict.addToDictButtons then
        dict:addToDictButtons({
            id = "audiofollow_time",
            text = label,
            show_func = function() return self.following and self.ui.rolling ~= nil end,
            callback = function(popup)
                local sel = self.ui.highlight and self.ui.highlight.selected_text
                local pos0, pos1 = sel and sel.pos0, sel and sel.pos1
                local word = popup and popup.word
                if popup and popup.onClose then popup:onClose() end
                self:askAudioTime(pos0, pos1, word)
            end,
        })
    end
    local hl = self.ui.highlight
    if hl and hl.addToHighlightDialog then
        hl:addToHighlightDialog("00_audiofollow_time", function(this)
            return {
                text = label,
                show_in_highlight_dialog_func = function() return self.following end,
                callback = function()
                    local sel = this.selected_text
                    local pos0, pos1, txt = sel and sel.pos0, sel and sel.pos1, sel and sel.text
                    this:onClose()
                    self:askAudioTime(pos0, pos1, txt)
                end,
            }
        end)
    end
end

-- ---------------------------------------------------------------- menu

function AudioFollow:addToMainMenu(menu_items)
    menu_items.audiofollow = {
        text = _("Follow audiobook"),
        sorting_hint = "tools",
        sub_item_table = {
            {
                text = _("Follow the audiobook on this book"),
                enabled_func = function() return self.ui.document ~= nil and self.ui.rolling ~= nil end,
                checked_func = function() return self.following end,
                callback = function()
                    if self.following then self:stop(_("Stopped following.")) else self:start() end
                end,
            },
            {
                text_func = function()
                    return string.format(_("Turn pages early by: %.1f s"), self.lead)
                end,
                keep_menu_open = true,
                callback = function(touchmenu)
                    self.lead = (self.lead >= 3) and 0 or (self.lead + 0.5)
                    G_reader_settings:saveSetting("audiofollow_lead", self.lead)
                    if touchmenu then touchmenu:updateItems() end
                end,
            },
            {
                text_func = function()
                    return _("Mark the sentence with: ") .. (self.hl_style == "underline" and _("underline") or _("shading"))
                end,
                keep_menu_open = true,
                callback = function(touchmenu)
                    self.hl_style = self.hl_style == "underline" and "shade" or "underline"
                    G_reader_settings:saveSetting("audiofollow_style", self.hl_style)
                    if touchmenu then touchmenu:updateItems() end
                end,
            },
            {
                text = _("While following, long-press a word to see its audiobook time"),
                checked_func = function() return G_reader_settings:isTrue("audiofollow_hold_time") end,
                callback = function() G_reader_settings:flipNilOrFalse("audiofollow_hold_time") end,
            },
            {
                text_func = function() return _("Server: ") .. self.server end,
                keep_menu_open = true,
                callback = function(touchmenu)
                    local dlg
                    dlg = InputDialog:new{
                        title = _("bookfollow server (host:port)"),
                        input = self.server,
                        buttons = {{
                            { text = _("Cancel"), id = "close", callback = function() UIManager:close(dlg) end },
                            { text = _("Save"), is_enter_default = true, callback = function()
                                self.server = dlg:getInputText()
                                G_reader_settings:saveSetting("audiofollow_server", self.server)
                                UIManager:close(dlg)
                                if touchmenu then touchmenu:updateItems() end
                            end },
                        }},
                    }
                    UIManager:show(dlg)
                    dlg:onShowKeyboard()
                end,
            },
        },
    }
end

-- ---------------------------------------------------------------- link

function AudioFollow:docDigest()
    if not (self.ui and self.ui.doc_settings) then return nil end
    local digest = self.ui.doc_settings:readSetting("partial_md5_checksum")
    if not digest and self.ui.document then
        digest = require("util").partialMD5(self.ui.document.file)
    end
    return digest
end

function AudioFollow:sendJson(tbl)
    if self.ws and not self.ws.closed then
        return self.ws:send(rapidjson.encode(tbl))
    end
end

function AudioFollow:ensureLink(quiet)
    if self.dead then return false end
    if self.ws and not self.ws.closed then return true end
    if self.server == "" then
        if not quiet then
            UIManager:show(InfoMessage:new{ text = _("Set the bookfollow server address first: Follow audiobook > Server.") })
        end
        return false
    end
    if not NetworkMgr:isConnected() then
        if not quiet then
            NetworkMgr:runWhenOnline(function() self:start() end)
        end
        return false
    end
    local host, port = self.server:match("^([^:]+):?(%d*)$")
    if not host or host:find("[/%s]") then
        if not quiet then
            UIManager:show(InfoMessage:new{ text = _("The server address should look like 192.168.1.10:8092."), timeout = 5 })
        end
        return false
    end
    local ws, err = WS.connect(host, tonumber(port) or 8092, "/", 6)   -- returns at once
    if not ws then
        logger.warn("AudioFollow: connect failed:", err)
        if not quiet then
            UIManager:show(InfoMessage:new{ text = _("Cannot reach the bookfollow server: ") .. tostring(err), timeout = 4 })
        end
        return false
    end
    self.ws = ws
    self.link_quiet = quiet
    UIManager:unschedule(self.tick_fn)
    UIManager:scheduleIn(0.1, self.tick_fn)       -- the tick finishes the connection
    return true
end

-- called from the tick once the connection is up
function AudioFollow:onLinked()
    self.last_status = 0
    self:sendJson{ type = "hello", device = Device.model or "koreader",
                   doc = self.following and self:docDigest() or nil }
end

function AudioFollow:dropLink()
    if self.ws then self.ws:close() end
    self.ws = nil
end

-- ---------------------------------------------------------------- follow

function AudioFollow:start()
    if not (self.ui.document and self.ui.rolling) then return end
    self.following = true
    self.points, self.page_cache, self.split_cache = {}, {}, {}
    self.state, self.hl, self.hl_boxes, self.last_xp = nil, nil, nil, nil
    self.hold_until, self.going_to, self.errors = nil, nil, 0
    if self.ui.view and not self.ui.view.view_modules.audiofollow then
        self.ui.view:registerViewModule("audiofollow", self)
    end
    self.idle_since = socket.gettime()
    self:dropLink()
    if not self:ensureLink(false) then
        self.following = false
        return
    end
    self.last_poke = 0
    Notification:notify(_("Following the audiobook…"))
end

function AudioFollow:stop(msg)
    local was = self.following
    self.following = false
    self.state = nil
    if self.hl then
        self.hl, self.hl_boxes = nil, nil
        if self.ui.view then UIManager:setDirty(self.ui.view.dialog, "ui") end
    end
    if self.dev_link then
        self:sendJson{ type = "hello", device = Device.model or "koreader" }
    else
        UIManager:unschedule(self.tick_fn)
        self:dropLink()
    end
    if was and msg then Notification:notify(msg) end
end

function AudioFollow:estimate(now)
    local st = self.state
    if not st then return nil end
    if st.playing then
        return st.t + (st.age + (now - st.recv)) * st.rate
    end
    return st.t
end

function AudioFollow:pageFor(xp)
    local page = self.page_cache[xp]
    if page == nil then
        local ok, res = pcall(self.ui.document.getPageFromXPointer, self.ui.document, xp)
        page = ok and res or false
        self.page_cache[xp] = page
    end
    return page or nil
end

function AudioFollow:goToPage(page)
    if page and page ~= self.ui.document:getCurrentPage() then
        self.going_to = page
        self.ui:handleEvent(Event:new("GotoPage", page))
        self.turns = (self.turns or 0) + 1
        return true
    end
end

-- How far through sentence i (0..1) the page break falls, when it runs onto the next page.
function AudioFollow:splitFraction(i, page)
    local key = i .. ":" .. page
    local frac = self.split_cache[key]
    if frac == nil then
        frac = 1
        local pts = self.points
        local ok, res = pcall(function()
            local doc = self.ui.document
            local brk = doc:getPageXPointer(page + 1)
            local head = doc:getTextFromXPointers(pts[i][2], brk) or ""
            local all = doc:getTextFromXPointers(pts[i][2], pts[i + 1][2]) or ""
            if #all == 0 then return 1 end
            return math.min(1, #head / #all)
        end)
        if ok and res then frac = res end
        self.split_cache[key] = frac
    end
    return frac
end

-- Show sentence i of self.points: be on its page and mark it. `target` is the audio time being
-- shown. `stay`: the reader turned a page by hand a moment ago, so mark but do not move.
-- Returns the audio time of a page turn still to come inside this sentence, if there is one.
function AudioFollow:show(i, target, stay)
    local pts = self.points
    local p0 = pts[i][2]
    local p1 = pts[i + 1] and pts[i + 1][2]
    local paged = self.ui.rolling.view.view_mode == "page"
    local turned = false
    local turn_at
    if paged then
        local page = self:pageFor(p0)
        if not page then return end
        local next_page = p1 and self:pageFor(p1)
        if next_page and next_page > page then
            -- the sentence runs onto the next page: turn when the narration gets there
            local frac = self:splitFraction(i, page)
            if frac < 0.98 then
                local at = pts[i][1] + frac * (pts[i + 1][1] - pts[i][1])
                if target >= at then page = page + 1 else turn_at = at end
            end
        end
        if not stay then turned = self:goToPage(page) end
    elseif stay then
        turned = false
    elseif p0 ~= self.last_xp then
        local ok, top = pcall(self.ui.document.getPosFromXPointer, self.ui.document, p0)
        local cur = self.ui.document:getCurrentPos()
        local h = self.ui.dimen and self.ui.dimen.h or 800
        if not ok or top < cur or top > cur + h * 0.7 then
            self.ui:handleEvent(Event:new("GotoXPointer", p0))
            self.turns = (self.turns or 0) + 1
            turned = true
        end
    end
    if p0 ~= self.last_xp or turned then
        self.last_xp = p0
        self:setHighlight(p0, p1, turned)
    end
    return turn_at
end

-- A page change we did not make: the reader turned it by hand. Leave the page where they put it
-- for a while (the sentence is still marked when it is on screen), then catch up.
function AudioFollow:onPageUpdate(page)
    if not (self.following and self.state) then return end
    if page == self.going_to then return end
    self.going_to = nil
    self.hold_until = socket.gettime() + HAND_TURN_HOLD
end

function AudioFollow:boxesFor(hl)
    if not hl or not hl.pos1 then return {} end
    local ok, boxes = pcall(self.ui.document.getScreenBoxesFromPositions, self.ui.document, hl.pos0, hl.pos1, true)
    return ok and boxes or {}
end

function AudioFollow:setHighlight(p0, p1, page_changed)
    local old = self.hl_boxes or {}
    -- p1 is where the next sentence starts; end the mark one character earlier (the space
    -- before it), so the full stop is shaded and the space after it is not
    if p0 and p1 then
        local head, n = p1:match("^(.*)%.(%d+)$")
        n = tonumber(n)
        if head and n and n >= 1 and (head .. "." .. (n - 1)) ~= p0 then
            p1 = head .. "." .. (n - 1)
        end
    end
    self.hl = p0 and { pos0 = p0, pos1 = p1 } or nil
    self.hl_boxes = self:boxesFor(self.hl)
    if page_changed then return end          -- the page turn repaints everything
    -- repaint only the lines that changed
    local region
    for _, list in ipairs({ old, self.hl_boxes }) do
        for _, box in ipairs(list) do
            if box.h ~= 0 then
                region = region and region:combine(box) or Geom:new{ x = box.x, y = box.y, w = box.w, h = box.h }
            end
        end
    end
    if region then
        UIManager:setDirty(self.ui.view.dialog, function() return "ui", region end)
    end
end

-- ReaderView calls this after drawing the page (registered as a view module).
function AudioFollow:paintTo(bb, x, y)
    if not (self.following and self.hl) then return end
    self.hl_boxes = self:boxesFor(self.hl)   -- positions move when the page does
    for _, box in ipairs(self.hl_boxes) do
        if box.h ~= 0 then
            if self.hl_style == "underline" then
                bb:paintRect(box.x, box.y + box.h - 1, box.w, Size.line.thick, Blitbuffer.COLOR_BLACK)
            else
                bb:darkenRect(box.x, box.y, box.w, box.h, 0.25)
            end
        end
    end
end

-- points as sent by the server: a list of {audio time, text position}; anything else is dropped
local function cleanPoints(list)
    local out = {}
    if type(list) ~= "table" then return out end
    for __, p in ipairs(list) do
        if type(p) == "table" and type(p[1]) == "number" and type(p[2]) == "string" then
            out[#out + 1] = p
        end
    end
    return out
end

function AudioFollow:onMessage(m)
    if m.type == "book" then
        if not m.ok then
            self:stop()
            UIManager:show(InfoMessage:new{ text = tostring(m.error or _("This book cannot be followed.")), timeout = 5 })
        end
    elseif m.type == "pos" then
        if type(m.t) ~= "number" then return end
        if m.points then self.points = cleanPoints(m.points); self.split_cache = {}; self.last_xp = nil end
        local first = self.state == nil
        local playing = m.playing == true
        self.state = { t = m.t, age = tonumber(m.age) or 0, rate = tonumber(m.rate) or 1,
                       playing = playing, recv = socket.gettime() }
        if playing then self.idle_since = nil elseif not self.idle_since then self.idle_since = socket.gettime() end
        if first or not playing then self.force = true end   -- jump to where the audio is
    elseif m.type == "seek" then
        UIManager:show(InfoMessage:new{ text = tostring(m.msg or ""), timeout = tonumber(m.timeout) or (m.ok and 3 or 5) })
        if m.ok then self.idle_since = socket.gettime() end
    elseif not self.dev_link then
        return                                -- the rest is for the maintenance link only
    elseif m.type == "restart" then
        self:stop()
        self.restarting = true
        self:dropLink()
        UIManager:restartKOReader()
    elseif m.type == "follow" then            -- same as ticking the menu item
        if not self.following then self:start() end
    elseif m.type == "unfollow" then
        if self.following then self:stop() end
    end
end

-- The audio has stopped as far as we can tell (link lost): hold the estimate where it is.
function AudioFollow:freeze(now)
    local st = self.state
    if st and st.playing then
        st.t, st.age, st.recv, st.playing = self:estimate(now), 0, now, false
        self.idle_since = self.idle_since or now
    end
end

-- One timer chain drives everything. An error in here must never reach KOReader's scheduler
-- (it would take the whole reader down), so the work is done under pcall.
function AudioFollow:tick()
    if self.restarting or self.dead then return end
    local ok, err = pcall(self.work, self)
    if ok then
        self.errors = 0
        return
    end
    logger.warn("AudioFollow: tick error:", err)
    self.errors = (self.errors or 0) + 1
    UIManager:unschedule(self.tick_fn)
    if self.errors >= 5 then
        self.following = false
        self.state, self.hl, self.hl_boxes = nil, nil, nil
        pcall(self.dropLink, self)
        Notification:notify(_("Follow audiobook stopped after an error."))
        return
    end
    UIManager:scheduleIn(2, self.tick_fn)
end

function AudioFollow:work()
    if self.ws and not self.ws.ready and not self.ws.closed then
        local ok, err = self.ws:step()
        if ok then
            self:onLinked()
        elseif ok == nil then
            logger.warn("AudioFollow: connect failed:", err)
            if not self.link_quiet then
                UIManager:show(InfoMessage:new{ text = _("Cannot reach the bookfollow server: ") .. tostring(err), timeout = 4 })
                self.link_quiet = true
            end
        else
            UIManager:unschedule(self.tick_fn)
            UIManager:scheduleIn(0.1, self.tick_fn)
            return
        end
    end
    if self.ws then
        for __, raw in ipairs(self.ws:poll()) do
            local ok, m = pcall(rapidjson.decode, raw)
            if ok and type(m) == "table" then
                local ok2, err = pcall(self.onMessage, self, m)
                if not ok2 then logger.warn("AudioFollow: message error:", err) end
            end
        end
    end
    if self.restarting then return end
    local now = socket.gettime()
    if self.ws and self.ws.ready and not self.ws.closed and now - (self.ws.last_rx or now) > LINK_SILENCE then
        logger.warn("AudioFollow: nothing from the server for a while; reconnecting")
        self.ws.closed = true                 -- Wi-Fi dropped without a goodbye
    end
    if self.ws and self.ws.closed then
        self.ws:close()
        self.ws = nil
        self.retry_at = self.retry_at or (now + 5)
        self:freeze(now)
    end
    if not self.ws then
        if not (self.following or self.dev_link) then return end
        if self.following and self.idle_since and now - self.idle_since > IDLE_STOP then
            self:stop(_("Lost the server; stopped following."))
            if not self.dev_link then return end
        end
        if self.following and not self.idle_since then self.idle_since = now end
        if now >= (self.retry_at or 0) then
            self.retry_at = now + 15
            if self:ensureLink(true) then return end     -- ensureLink re-arms the tick
        end
        UIManager:unschedule(self.tick_fn)
        UIManager:scheduleIn(2, self.tick_fn)
        return
    end
    self.retry_at = nil

    local st = self.state
    local next_in
    if self.following and st and self.ui.document then
        if st.playing or self.force then
            local target = self:estimate(now) + (st.playing and self.lead or 0)
            local pts, idx = self.points, nil
            for i = 1, #pts do
                if pts[i][1] <= target then idx = i else break end
            end
            if self.hold_until and now >= self.hold_until then self.hold_until = nil end
            local turn_at = idx and self:show(idx, target, self.hold_until ~= nil)
            self.force = false
            -- sleep until the next sentence starts, or the page turn inside this one
            local nxt = pts[(idx or 0) + 1]
            local due = nxt and nxt[1]
            if turn_at and (not due or turn_at < due) then due = turn_at end
            if st.playing and due and st.rate > 0 then
                next_in = (due - target) / st.rate
            end
        end
        if self.idle_since and now - self.idle_since > IDLE_STOP then
            self:stop(_("Nothing playing; stopped following."))
            if not self.dev_link then return end
        end
    end
    if self.following and st and st.playing and now - (self.last_poke or 0) >= 60 then
        -- count as activity, the way a page turn would, so the device does not go to sleep mid-chapter
        self.last_poke = now
        UIManager.event_hook:execute("InputEvent")
    end
    if self.dev_link and now - (self.last_status or 0) >= 5 then
        self.last_status = now
        local doc = self.ui.document
        self:sendJson{ type = "status", following = self.following,
                       page = doc and doc.getCurrentPage and doc:getCurrentPage() or nil,
                       pages = doc and doc.getPageCount and doc:getPageCount() or nil,
                       est = self:estimate(now), turns = self.turns or 0, points = #self.points,
                       xp = self.last_xp }
    end
    UIManager:unschedule(self.tick_fn)     -- one chain only
    -- the link is read on this timer too, so a pause or a play shows within TICK seconds
    local idle = not self.following and 3 or TICK
    UIManager:scheduleIn(math.max(0.02, math.min(idle, next_in or idle)), self.tick_fn)
end

-- ---------------------------------------------------------------- lifecycle

function AudioFollow:onUpdatePos()          -- font/layout changed: page numbers moved
    self.page_cache, self.split_cache = {}, {}
end

function AudioFollow:onCloseDocument()
    if self.following then self:stop() end
end

function AudioFollow:onSuspend()
    if self.following then self:stop() end
    if not self.dev_link then self:dropLink() end
end

function AudioFollow:onResume()
    if self.dev_link then
        UIManager:scheduleIn(8, function() self:ensureLink(true) end)
    end
end

function AudioFollow:onCloseWidget()
    self.dead = true
    UIManager:unschedule(self.tick_fn)
    self:dropLink()
end

return AudioFollow
