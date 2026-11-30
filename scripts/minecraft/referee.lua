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

local function inspect(w)
    if case.score == "cooked_beef_inventory" then
        cRoot:Get():FindAndDoWithPlayer("Workshop",function(player)
            local count = player:GetInventory():HowManyItems(cItem(364,1))
            LOG("MC_INVENTORY "..w:GetWorldAge().." 0 "..count)
        end)
        return
    end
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
    assert(inspected,"Delivery chest unavailable in loaded world")
    local row="MC_CHEST "..w:GetWorldAge().." "..unexpected
    for _,j in ipairs(case.jobs) do row=row.." "..counts[ids[j.output]] end
    LOG(row)
end

function Initialize(plugin)
    plugin:SetName("WorkshopReferee")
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
