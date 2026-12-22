local LrFileUtils = import "LrFileUtils"
local LrPathUtils = import "LrPathUtils"
local LrTasks = import "LrTasks"
local json = require "json"

local JobState = {}

local RETENTION_SECONDS = 7 * 24 * 60 * 60
-- Captures the date and time of job_YYYYMMDD-HHMMSS-NNNNNN.
local JOB_FOLDER_PATTERN = "^job_(%d%d%d%d%d%d%d%d%-%d%d%d%d%d%d)%-%d%d%d%d%d%d$"

local function ensureDirectory(path)
    if not LrFileUtils.exists(path) then LrFileUtils.createAllDirectories(path) end
end

function JobState.defaultRoot()
    return LrPathUtils.child(LrPathUtils.getStandardFilePath("documents"), "LR Stock Metadata Jobs")
end

function JobState.activePath(jobRoot)
    ensureDirectory(jobRoot)
    return LrPathUtils.child(jobRoot, "active_job.json")
end

function JobState.createFolder(jobRoot, clientJobId)
    ensureDirectory(jobRoot)
    local folder = LrPathUtils.child(jobRoot, "job_" .. clientJobId)
    ensureDirectory(folder)
    ensureDirectory(LrPathUtils.child(folder, "previews"))
    return folder
end

function JobState.writeJson(path, value)
    local temporary, backup = path .. ".tmp", path .. ".bak"
    local file, openError = io.open(temporary, "w")
    if not file then return false, openError end
    file:write(json.encode(value)); file:write("\n"); file:close()
    if LrFileUtils.exists(backup) then LrFileUtils.delete(backup) end
    if LrFileUtils.exists(path) and not LrFileUtils.move(path, backup) then
        return false, "Could not back up local job state: " .. path
    end
    if not LrFileUtils.move(temporary, path) then
        if LrFileUtils.exists(backup) then LrFileUtils.move(backup, path) end
        return false, "Could not replace local job state: " .. path
    end
    if LrFileUtils.exists(backup) then LrFileUtils.delete(backup) end
    return true
end

function JobState.readJson(path)
    if not LrFileUtils.exists(path) and LrFileUtils.exists(path .. ".bak") then
        LrFileUtils.move(path .. ".bak", path)
    end
    local file, openError = io.open(path, "r")
    if not file then return nil, openError end
    local text = file:read("*all"); file:close()
    local ok, value = pcall(function() return json.decode(text) end)
    if not ok then return nil, tostring(value) end
    return value
end

function JobState.loadActive(jobRoot)
    local path = JobState.activePath(jobRoot)
    if not LrFileUtils.exists(path) then return nil end
    return JobState.readJson(path)
end

function JobState.saveActive(jobRoot, state)
    return JobState.writeJson(JobState.activePath(jobRoot), state)
end

function JobState.deleteActive(jobRoot)
    local path = JobState.activePath(jobRoot)
    if LrFileUtils.exists(path) and not LrFileUtils.delete(path) then
        return false, "Could not clear active job state: " .. path
    end
    return true
end

function JobState.deleteFolder(folder)
    if LrFileUtils.exists(folder) and not LrFileUtils.delete(folder) then
        return false, "Could not delete local job folder: " .. folder
    end
    return true
end

-- Permanently deletes job folders created more than 7 days ago, except the
-- active job's. Nothing is deleted unless the active-job file can be read.
-- Failures are ignored, so that submitting and applying carry on.
function JobState.deleteOldFolders(jobRoot)
    LrTasks.pcall(function()
        local active = JobState.loadActive(jobRoot)
        if type(active) ~= "table" or type(active.job_folder) ~= "string" then return end
        local activeName = string.lower(LrPathUtils.leafName(active.job_folder) or "")
        if not activeName:match("^job_") then return end

        -- Folder names use local time in this format, so text order is date order.
        local cutoff = os.date("%Y%m%d-%H%M%S", os.time() - RETENTION_SECONDS)
        local old = {}
        for path in LrFileUtils.directoryEntries(jobRoot) do
            local name = LrPathUtils.leafName(path)
            local created = name:match(JOB_FOLDER_PATTERN)
            if created and created < cutoff and string.lower(name) ~= activeName
                and LrFileUtils.exists(path) == "directory" then
                old[#old + 1] = path
            end
        end
        for _, path in ipairs(old) do
            LrTasks.pcall(function() LrFileUtils.delete(path) end)
        end
    end)
end

return JobState
