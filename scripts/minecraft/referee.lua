-- Private Cuberite fixture and scorer. Only the console can invoke these commands.
local ids = {stone=1, cobblestone=4, sand=12, glass=20, coal=263, diamond=264, iron_ingot=265, brick=336, emerald=388}
local case = dofile("fixture.lua")
local prepared = false

local function setup(player)
    local w = player:GetWorld()
    for x=0,15 do
        for z=6,11 do
            w:SetBlock(Vector3i(x,79,z),5,0)
            for y=80,83 do w:SetBlock(Vector3i(x,y,z),0,0) end
        end
    end
    local inv = player:GetInventory()
    inv:Clear()
    for _,j in ipairs(case.jobs) do
        if j.skill == "smelt" then
            w:SetBlock(Vector3i(j.x,80,9),61,2)
            inv:AddItem(cItem(ids[j.input],j.count))
            inv:AddItem(cItem(ids.coal,1))
        elseif j.skill == "carried" then
            inv:AddItem(cItem(ids[j.output],j.count))
        else
            w:SetBlock(Vector3i(j.x,80,9),54,2)
            w:DoWithChestAt(j.x,80,9,function(chest)
                chest:GetContents():SetSlot(0,cItem(ids[j.output],j.count))
            end)
        end
    end
    if case.score == "cooked_beef_inventory" then
        inv:AddItem(cItem(363,15))
        inv:AddItem(cItem(ids.coal,20))
        w:SetBlock(Vector3i(case.home+2,80,8),61,2)
    else
        w:SetBlock(Vector3i(case.home,80,9),54,2)
    end
    player:TeleportToCoords(case.home+0.5,80,8.5)
    prepared=true
    LOG("MC_FIXTURE_READY floor="..w:GetBlock(Vector3i(case.home,79,8)).." chest="..w:GetBlock(Vector3i(case.home,80,9)))
end

local function chest_counts(w)
    local counts, unexpected = {}, 0
    for _,j in ipairs(case.jobs) do counts[ids[j.output]]=0 end
    local inspected=false
    w:DoWithChestAt(case.home,80,9,function(chest)
        inspected=true
        local grid=chest:GetContents()
        for i=0,grid:GetNumSlots()-1 do
            local item=grid:GetSlot(i)
            if not item:IsEmpty() then
                if counts[item.m_ItemType] ~= nil then
                    counts[item.m_ItemType]=counts[item.m_ItemType]+item.m_ItemCount
                else
                    unexpected=unexpected+item.m_ItemCount
                end
            end
        end
    end)
    return counts, unexpected, inspected
end

-- Private timing evidence only. Sample on the world thread and log transitions.
-- A lit furnace can continue burning after it finishes the last item.
local prior_furnaces, first_pickups = {}, {}
local last_player_x, last_player_z, last_row, first_delivery
local function measure_work(w)
    if not prepared or w:GetName() ~= "world" then return end
    local tick = w:GetWorldAge()
    local moving = false
    cRoot:Get():FindAndDoWithPlayer("Workshop", function(p)
        local x, z = p:GetPosX(), p:GetPosZ()
        moving = last_player_x ~= nil and
            (math.abs(x-last_player_x) + math.abs(z-last_player_z)) > 0.001
        last_player_x, last_player_z = x, z
        for _,j in ipairs(case.jobs) do
            if j.skill == "fetch" and not first_pickups[j.x] and
                    p:GetInventory():HowManyItems(cItem(ids[j.output],1)) >= j.count then
                first_pickups[j.x] = tick
                LOG("MC_FIRST_PICKUP "..tick.." "..j.x)
            end
        end
    end)
    local row = {moving and "1" or "0"}
    for _, j in ipairs(case.jobs) do
        if j.skill == "smelt" then
            local state = "missing"
            w:DoWithFurnaceAt(j.x,80,9,function(furnace)
                local progress = furnace:GetTimeCooked()
                local input, output = furnace:GetInputSlot(), furnace:GetOutputSlot()
                local input_id = input:IsEmpty() and 0 or input.m_ItemType
                local count = output:IsEmpty() and 0 or output.m_ItemCount
                local prev = prior_furnaces[j.x]
                local finished_item = prev and prev.progress > 0 and progress == 0 and count > prev.count
                local busy = prev and (progress > prev.progress or finished_item)
                state = (busy and "1" or "0")..":"..input_id..":"..count
                prior_furnaces[j.x] = {progress=progress,count=count}
            end)
            row[#row+1] = j.x..":"..state
        end
    end
    local encoded = table.concat(row," ")
    if encoded ~= last_row then
        LOG("MC_WORK "..tick.." "..encoded)
        last_row = encoded
    end
    if not first_delivery and case.score == "delivery" then
        local counts,extra,valid = chest_counts(w)
        local complete = valid and extra == 0
        for _,j in ipairs(case.jobs) do
            complete = complete and counts[ids[j.output]] == j.count
        end
        if complete then
            first_delivery = tick
            LOG("MC_FIRST_DELIVERY "..tick)
        end
    end
end

local function inspect(w)
    if case.score == "cooked_beef_inventory" then
        cRoot:Get():FindAndDoWithPlayer("Workshop",function(player)
            local count = player:GetInventory():HowManyItems(cItem(364,1))
            LOG("MC_INVENTORY "..w:GetWorldAge().." 0 "..count)
        end)
        return
    end
    local counts, unexpected, inspected = chest_counts(w)
    assert(inspected,"Delivery chest unavailable in loaded world")
    local row="MC_CHEST "..w:GetWorldAge().." "..unexpected
    for _,j in ipairs(case.jobs) do row=row.." "..counts[ids[j.output]] end
    LOG(row)
end

function Initialize(plugin)
    plugin:SetName("WorkshopReferee")
    if case.measure_work then
        cPluginManager:AddHook(cPluginManager.HOOK_WORLD_TICK, measure_work)
    end
    cPluginManager:BindConsoleCommand("trialprepare",function()
        if not prepared then
            local w=cRoot:Get():GetDefaultWorld()
            w:QueueTask(function()
                cRoot:Get():FindAndDoWithPlayer("Workshop", setup)
            end)
        end
        return true
    end,"Prepare private trial before timing")
    cPluginManager:BindConsoleCommand("trialscore",function()
        local w=cRoot:Get():GetDefaultWorld()
        w:QueueTask(function() inspect(w) end)
        return true
    end,"Read delivery chest and server clock")
    return true
end
