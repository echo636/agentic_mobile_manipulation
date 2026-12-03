-- Private warehouse judge. The only in-episode world writes change the public receipt board.
local fixture = dofile("fixture.lua")
local accepted, prepared = 0, false

local function block(w, x, y, z, id, meta)
    w:SetBlock(Vector3i(x,y,z), id, meta or 0)
end

local function setup(player)
    local w = player:GetWorld()
    for x=0,15 do
        for z=0,15 do
            block(w,x,79,z,5)
            for y=80,84 do block(w,x,y,z,0) end
            if x==0 or x==15 or z==0 or z==15 then block(w,x,80,z,85) end
        end
    end
    for _,bay in ipairs(fixture.bays) do
        local x,z,id = bay[1],bay[2],bay[3]
        local behind = z < 8 and z-1 or z+1
        for y=80,82 do block(w,x,y,behind,id) end
        block(w,x,80,z,54, z<8 and 3 or 2)
    end
    for side,x in ipairs({6,9}) do
        block(w,x,80,1,42)
        block(w,x,81,1,42)
        block(w,x,80,2,54,3)
        local filled = false
        w:DoWithChestAt(x,80,2,function(chest)
            filled = true
            local slot = 0
            for i,stack in ipairs(fixture.stock) do
                if (i-1)%2+1 == side then
                    chest:GetContents():SetSlot(slot,cItem(stack[1],stack[2]))
                    slot = slot + 1
                end
            end
        end)
        assert(filled, "Missing supply chest at setup")
        block(w,x,80,13,61,2)
    end
    for index=1,#fixture.waves do block(w,14,80,index+2,173) end
    if fixture.signal then
        for y=81,83 do block(w,14,y,3,42) end
    end
    player:GetInventory():Clear()
    player:TeleportToCoords(8.5,80,8.5)
    prepared = true
    LOG("MC_FIXTURE_READY dispatch")
end

local function matches(w, wave)
    for index,bay in ipairs(fixture.bays) do
        local valid = true
        local present = {}
        local found = false
        w:DoWithChestAt(bay[1],80,bay[2],function(chest)
            found = true
            local grid = chest:GetContents()
            for slot=0,grid:GetNumSlots()-1 do
                local item = grid:GetSlot(slot)
                if not item:IsEmpty() then
                    local id = item.m_ItemType
                    present[id] = (present[id] or 0) + item.m_ItemCount
                    if not wave[index][id] or item.m_ItemDamage ~= 0 then valid = false end
                end
            end
        end)
        if not found or not valid then return false end
        for id,count in pairs(wave[index]) do
            if present[id] ~= count then return false end
        end
    end
    return true
end

local function observe(w)
    if not prepared or w:GetName() ~= "world" then return end
    local wave = fixture.waves[accepted+1]
    if wave and matches(w, wave) then
        accepted = accepted+1
        block(w,14,80,accepted+2,41)
        if accepted == 1 and fixture.signal then
            for y=81,83 do block(w,14,y,3,fixture.signal) end
        end
        LOG("MC_DISPATCH_ACCEPTED "..accepted.." "..w:GetWorldAge())
    end
end

function Initialize(plugin)
    plugin:SetName("WorkshopReferee")
    cPluginManager:AddHook(cPluginManager.HOOK_WORLD_TICK, observe)
    cPluginManager:BindConsoleCommand("trialprepare", function()
        cRoot:Get():GetDefaultWorld():QueueTask(function()
            if not prepared then cRoot:Get():FindAndDoWithPlayer("Workshop",setup) end
        end)
        return true
    end, "Set up private dispatch fixture")
    cPluginManager:BindConsoleCommand("trialscore", function()
        local w = cRoot:Get():GetDefaultWorld()
        w:QueueTask(function()
            assert(prepared)
            observe(w)
            local stale = accepted == #fixture.waves and not matches(w,fixture.waves[accepted])
            LOG("MC_CHEST "..w:GetWorldAge().." "..(stale and 1 or 0).." "..accepted)
        end)
        return true
    end, "Read independent dispatch verdict")
    return true
end
