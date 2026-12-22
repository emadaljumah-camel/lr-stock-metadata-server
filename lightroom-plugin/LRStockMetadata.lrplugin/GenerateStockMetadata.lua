local LrApplication = import "LrApplication"
local LrDate = import "LrDate"
local LrDialogs = import "LrDialogs"
local LrTasks = import "LrTasks"
local LrExportSession = import "LrExportSession"
local LrPathUtils = import "LrPathUtils"
local LrProgressScope = import "LrProgressScope"
local LrPrefs = import "LrPrefs"
local pluginConfig = require "PluginConfig"
local JobClient = require "JobClient"
local JobState = require "JobState"

local prefs = LrPrefs.prefsForPlugin()
local DEFAULT_SERVER_URL = pluginConfig.serverUrl or "http://127.0.0.1:8008"

local MAX_LISTED_PHOTOS_WITHOUT_GPS = 20

local AGENCY_TAGS = {
    ["agency:getty_editorial"] = true,
    ["agency:getty_commercial"] = true,
    ["agency:adobe_shutterstock"] = true,
    ["agency:shutterstock_editorial"] = true,
}

-- Lightroom's metadata calls can yield, so they need LrTasks.pcall, not pcall.
local function readRaw(photo, key)
    return LrTasks.pcall(function() return photo:getRawMetadata(key) end)
end

local function readFormatted(photo, key)
    return LrTasks.pcall(function() return photo:getFormattedMetadata(key) end)
end

local function getMeta(photo, key)
    local ok, value = readRaw(photo, key)
    if ok and value ~= nil then return tostring(value) end
    return ""
end

local function getFormattedMeta(photo, key)
    local ok, value = readFormatted(photo, key)
    if ok and value ~= nil then return tostring(value) end
    return ""
end

local function photoFilename(photo, index)
    local filename = getFormattedMeta(photo, "fileName")
    if filename == "" then
        local originalPath = getMeta(photo, "path")
        if originalPath ~= "" then filename = LrPathUtils.leafName(originalPath) or "" end
    end
    if filename == "" then
        filename = "photo-" .. tostring(photo.localIdentifier or index) .. ".jpg"
    end
    return filename
end

local function isBlank(value)
    return value == nil or tostring(value):match("^%s*$") ~= nil
end

local function isAgencyTag(value)
    return AGENCY_TAGS[tostring(value or ""):match("^%s*(.-)%s*$")] == true
end

-- Returns true or false, or nil when Lightroom returns an error for a read.
local function hasCompleteMetadata(photo)
    local titleOk, title = readFormatted(photo, "title")
    local captionOk, caption = readFormatted(photo, "caption")
    local keywordsOk, keywords = readRaw(photo, "keywords")
    local instructionsOk, instructions = readFormatted(photo, "instructions")
    if not (titleOk and captionOk and keywordsOk and instructionsOk) then return nil end
    return not isBlank(title)
        and not isBlank(caption)
        and #(keywords or {}) > 0
        and isAgencyTag(instructions)
end

local function hasGps(photo)
    local ok, gps = readRaw(photo, "gps")
    return ok
        and type(gps) == "table"
        and type(gps.latitude) == "number"
        and type(gps.longitude) == "number"
end

local function showMissingGpsDialog(missing)
    local lines = {}
    for index = 1, math.min(#missing, MAX_LISTED_PHOTOS_WITHOUT_GPS) do
        lines[#lines + 1] = missing[index]
    end
    if #missing > MAX_LISTED_PHOTOS_WITHOUT_GPS then
        lines[#lines + 1] = "and " .. tostring(#missing - MAX_LISTED_PHOTOS_WITHOUT_GPS) .. " more"
    end
    LrDialogs.message(
        "Photos without GPS",
        "These photos have no readable GPS location:\n\n"
            .. table.concat(lines, "\n")
            .. "\n\nRun Fill Missing Location Metadata or remove these photos from the selection, "
            .. "then submit again. Nothing was exported or submitted.",
        "warning"
    )
end

local function exportKey(photo, fallback)
    if photo.localIdentifier ~= nil then
        return "local-" .. tostring(photo.localIdentifier)
    end
    local uuid = getMeta(photo, "uuid")
    if uuid ~= "" then
        return "uuid-" .. uuid
    end
    return "position-" .. tostring(fallback)
end

local function exportPreviews(photos, folder, progress)
    local settings = {
        LR_export_destinationType = "specificFolder",
        LR_export_destinationPathPrefix = folder,
        LR_format = "JPEG",
        LR_jpeg_quality = 0.80,
        LR_size_doConstrain = true,
        LR_size_maxHeight = 1200,
        LR_size_maxWidth = 1200,
        LR_size_resizeType = "wh",
        LR_collisionHandling = "rename",
        LR_renamingTokensOn = true,
        LR_initialSequenceNumber = 1,
        LR_tokens = "lr-stock-metadata-{{naming_sequenceNumber_5Digits}}",
        LR_minimizeEmbeddedMetadata = false,
        LR_removeLocationMetadata = false,
        LR_embeddedMetadataOption = "all",
    }
    local session = LrExportSession { photosToExport = photos, exportSettings = settings }
    local previews = {}
    local rendered = 0
    for _, rendition in session:renditions {
        progressScope = progress,
        stopIfCanceled = true,
    } do
        if progress:isCanceled() then return nil, "Export canceled" end
        local success, pathOrMessage = rendition:waitForRender()
        if not success then return nil, pathOrMessage end
        rendered = rendered + 1
        local key = exportKey(rendition.photo, rendered)
        if previews[key] then return nil, "Duplicate preview photo" end
        previews[key] = pathOrMessage
    end
    if rendered ~= #photos then return nil, "Not every preview was rendered" end
    return previews
end

LrTasks.startAsyncTask(function()
    math.randomseed(os.time())
    local catalog = LrApplication.activeCatalog()
    local photos = catalog:getTargetPhotos()
    if #photos == 0 then
        LrDialogs.message("Generate Stock Metadata", "Select one or more photos first.", "info")
        return
    end

    local settings = {
        serverUrl = prefs.serverUrl or DEFAULT_SERVER_URL,
        jobRoot = prefs.jobRoot or JobState.defaultRoot(),
        timeoutSeconds = 120,
    }
    local active, activeError = JobState.loadActive(settings.jobRoot)
    if activeError then
        LrDialogs.message("Stock metadata job error", activeError, "critical")
        return
    end
    if active and not active.applied and not active.closed then
        LrDialogs.message(
            "Stock metadata job pending",
            "Job " .. tostring(active.job_id)
                .. " has not been applied. Use 'Check Job Status / Apply Results' first.",
            "warning"
        )
        return
    end

    local choice = LrDialogs.confirm(
        "Overwrite existing metadata?",
        "Overwrite submits every selected photo.\n\n"
            .. "Skip Existing leaves out photos that already have a title, caption, keywords "
            .. "and agency routing. A photo missing any of these is submitted.\n\n"
            .. "For submitted photos, title, caption and agency routing are replaced "
            .. "and new keywords are added.",
        "Overwrite",
        "Cancel",
        "Skip Existing"
    )
    if choice ~= "ok" and choice ~= "other" then return end
    local overwrite = choice == "ok"

    local progress = LrProgressScope { title = "Generating stock metadata" }
    progress:setCancelable(true)
    local skipped = 0
    local queued = {}
    local missingGps = {}
    for index, photo in ipairs(photos) do
        if progress:isCanceled() then break end
        progress:setPortionComplete(index - 1, #photos)
        local complete = false
        if not overwrite then
            complete = hasCompleteMetadata(photo)
            if complete == nil then
                progress:done()
                LrDialogs.message("Generate Stock Metadata", "Could not read existing metadata.", "critical")
                return
            end
        end
        if complete then
            skipped = skipped + 1
        else
            local filename = photoFilename(photo, index)
            local uuid = getMeta(photo, "uuid")
            local photoId = "photo-" .. tostring(photo.localIdentifier or index)
            if not hasGps(photo) then missingGps[#missingGps + 1] = filename end
            queued[#queued + 1] = {
                photo = photo,
                photo_id = photoId,
                catalog_uuid = uuid,
                local_identifier = tostring(photo.localIdentifier or ""),
                original_path = getMeta(photo, "path"),
                filename = filename,
            }
        end
    end

    if progress:isCanceled() then progress:done(); return end
    if #queued == 0 then
        progress:done()
        LrDialogs.message("Generate Stock Metadata", "No photos were queued; all selected photos already have complete metadata.", "info")
        return
    end
    if #missingGps > 0 then
        progress:done()
        showMissingGpsDialog(missingGps)
        return
    end

    local clientJobId = os.date("%Y%m%d-%H%M%S") .. "-"
        .. tostring(math.random(100000, 999999))
    local jobFolder = JobState.createFolder(settings.jobRoot, clientJobId)
    local previewDir = LrPathUtils.child(jobFolder, "previews")
    local manifest = {
        schema_version = 1,
        client_job_id = clientJobId,
        plugin_version = "1.4.0",
        catalog_path = tostring(catalog:getPath() or ""),
        endpoint_url = settings.serverUrl,
        overwrite = overwrite,
        photos = {},
        server_photos = {},
    }
    progress:setCaption("Exporting " .. tostring(#queued) .. " previews")
    local exportPhotos = {}
    for index, item in ipairs(queued) do exportPhotos[index] = item.photo end
    local previews, exportErr = exportPreviews(exportPhotos, previewDir, progress)
    if not previews then
        progress:done()
        LrDialogs.message("Export failed", exportErr or "Could not export previews.", "critical")
        return
    end
    for index, item in ipairs(queued) do
        local previewPath = previews[exportKey(item.photo, index)]
        if not previewPath then
            progress:done()
            LrDialogs.message("Export failed", "A preview could not be matched to " .. item.filename, "critical")
            return
        end
        item.photo = nil
        item.preview_path = previewPath
        manifest.photos[#manifest.photos + 1] = item
        manifest.server_photos[#manifest.server_photos + 1] = {
            photo_id = item.photo_id,
            original_filename = item.filename,
        }
    end
    local saved, saveError = JobState.writeJson(LrPathUtils.child(jobFolder, "job.json"), manifest)
    if not saved then
        progress:done(); LrDialogs.message("Stock metadata job error", saveError, "critical"); return
    end
    local activeState = {
        schema_version = 1,
        job_id = clientJobId,
        client_job_id = clientJobId,
        job_folder = jobFolder,
        catalog_path = manifest.catalog_path,
        endpoint_url = settings.serverUrl,
        status = "submitting",
        applied = false,
        closed = false,
        submitted_at = os.time(),
    }
    local activeSaved, activeSaveError = JobState.saveActive(settings.jobRoot, activeState)
    if not activeSaved then
        progress:done(); LrDialogs.message("Stock metadata job error", activeSaveError, "critical"); return
    end
    local response, submitError = JobClient.submit(settings, manifest, progress)
    if not response then
        progress:done()
        LrDialogs.message(
            "Stock metadata submission interrupted",
            submitError .. "\n\nThe local job is saved. Use 'Check Job Status / Apply Results' to resume.",
            "warning"
        )
        return
    end
    activeState.job_id = response.job_id or clientJobId
    activeState.status = response.status or "running"
    JobState.saveActive(settings.jobRoot, activeState)
    progress:setPortionComplete(100, 100); progress:done()
    LrDialogs.message(
        "Stock metadata job submitted",
        "Job " .. activeState.job_id .. " is processing on the server.\n\n"
            .. "It is safe to disconnect. Reconnect later and use "
            .. "'Check Job Status / Apply Results'.\nSkipped (already complete): " .. tostring(skipped),
        "info"
    )
    JobState.deleteOldFolders(settings.jobRoot)
end)
