-- Roomba reported state -> SmartThings values.
local M = {}

-- error codes as shown in the iRobot app (subset; others shown as "error <n>")
M.ERRORS = {
  [224] = "Smart Map problem",
  [1] = "Left wheel off floor", [2] = "Main brushes stuck", [3] = "Right wheel off floor",
  [4] = "Left wheel stuck", [5] = "Right wheel stuck", [6] = "Stuck near a cliff",
  [7] = "Left wheel error", [8] = "Bin error", [9] = "Bumper stuck", [10] = "Right wheel error",
  [11] = "Bin error", [12] = "Cliff sensor issue", [13] = "Both wheels off floor", [14] = "Bin missing",
  [15] = "Robot rebooted", [16] = "Bumped unexpectedly", [17] = "Path blocked", [18] = "Docking issue",
  [19] = "Undocking issue", [20] = "Docking issue", [21] = "Navigation problem", [22] = "Navigation problem",
  [23] = "Battery issue", [24] = "Navigation problem", [25] = "Reboot required", [26] = "Vacuum problem",
  [27] = "Vacuum problem", [29] = "Software update needed", [30] = "Vacuum problem",
  [31] = "Reboot required", [32] = "Smart map problem", [33] = "Path blocked", [34] = "Reboot required",
  [36] = "Bin full", [38] = "Robot error", [39] = "Reboot required", [40] = "Navigation problem",
  [41] = "Timed out", [42] = "Localization problem", [43] = "Navigation problem", [46] = "Low battery",
  [47] = "Reboot required", [48] = "Path blocked", [62] = "Stop button pushed", [63] = "Hardware error",
  [65] = "Hardware problem detected", [66] = "Low memory", [67] = "Handle lifted", [68] = "Dead camera",
  [85] = "Path to charging station blocked", [86] = "Path to charging station blocked",
}

-- Error groups (attribute "problem" of Robot Mission), so a routine can send a notification per kind of error
M.PROBLEMS = {
  brushes = { 2 }, wheels = { 1, 3, 4, 5, 7, 10, 13 }, stuck = { 6, 12, 16, 17, 33, 48, 67 },
  bin = { 8, 11, 14, 36 }, bumper = { 9 }, battery = { 23, 46 }, map = { 21, 22, 24, 32, 40, 42, 43, 224 },
  dock = { 18, 19, 20, 85, 86 }, restart = { 15, 25, 29, 31, 34, 39, 47, 66 }, vacuum = { 26, 27, 30 },
}
local problem_of = {}
for name, codes in pairs(M.PROBLEMS) do for _, c in ipairs(codes) do problem_of[c] = name end end
function M.problem(err)
  err = tonumber(err) or 0
  if err == 0 then return "none" end
  return problem_of[err] or "other"
end

-- "not ready" codes: the robot refuses or ends a job without an error code but beeps (cleanMissionStatus.notReady)
M.NOT_READY = { [15] = "Low battery", [16] = "Bin full" } -- other codes are shown as their number

--- Deep merge `src` into `dst` (tables merge, everything else replaces).
function M.merge(dst, src)
  for k, v in pairs(src) do
    if type(v) == "table" and type(dst[k]) == "table" and next(v) ~= nil and v[1] == nil then
      M.merge(dst[k], v)
    else
      dst[k] = v
    end
  end
  return dst
end

--- Extract `state.reported` from a shadow update payload (decoded JSON), or nil.
function M.reported(msg)
  return type(msg) == "table" and type(msg.state) == "table" and type(msg.state.reported) == "table"
    and msg.state.reported or nil
end

local CLEANING = { run = true, new = true, resume = true, spot = true }
local HOMING = { hmUsrDock = true, hmPostMsn = true, hmMidMsn = true, dock = true, dockend = true }

-- who started a mission ("initiator" in the robot's report)
M.INITIATORS = { localApp = "SmartThings or local app", rmtApp = "iRobot app", schedule = "robot schedule",
  manual = "button on robot", admin = "iRobot service" }
function M.initiator_text(i)
  if i == nil or i == "" or i == "none" then return "unknown" end
  return M.INITIATORS[i] or tostring(i)
end

--- Flatten the merged reported state into what the driver emits.
function M.view(r)
  local cms = type(r.cleanMissionStatus) == "table" and r.cleanMissionStatus or {}
  local phase = cms.phase or ""
  local cycle = cms.cycle or "none"
  local err = tonumber(cms.error) or 0
  local nr = tonumber(cms.notReady) or 0
  local active = cycle ~= "none" and cycle ~= "" and phase ~= "evac"
  local movement
  if err ~= 0 or phase == "stuck" or phase == "chargingerror" then
    movement = "alarm"
  elseif CLEANING[phase] then
    movement = "cleaning"
  elseif HOMING[phase] then
    movement = "homing"
  elseif phase == "pause" or (phase == "stop" and active) then
    movement = "pause"
  elseif phase == "charge" or phase == "recharge" or phase == "evac" then
    movement = "charging"
  else
    movement = "idle"
  end
  local bin = type(r.bin) == "table" and r.bin or {}
  return {
    movement = movement,
    phase = phase,
    cycle = cycle,
    active = active,
    battery = tonumber(r.batPct),
    error = err,
    error_text = err ~= 0 and (M.ERRORS[err] or ("error " .. err)) or nil,
    not_ready = nr,
    not_ready_text = nr ~= 0 and (M.NOT_READY[nr] or ("not ready " .. nr)) or nil,
    bin_full = bin.full == true,
    mission_minutes = tonumber(cms.mssnM),
    mission_no = tonumber(cms.nMssn),
    initiator = cms.initiator,
    last_initiator = type(r.lastCommand) == "table" and r.lastCommand.initiator or nil,
    last_command = type(r.lastCommand) == "table" and r.lastCommand.command or nil,
    name = r.name,
    sku = r.sku,
    software = r.softwareVer,
  }
end

--- A cleaning job for chosen rooms (a favorite started in the iRobot app) from `lastCommand`, or nil.
--- Returns {key=..., pmap_id=..., regions={...}, ordered=..., user_pmapv_id=...}.
function M.program_from(last)
  if type(last) ~= "table" then return nil end
  if last.command ~= "start" and last.command ~= "clean" then return nil end
  if type(last.regions) ~= "table" or #last.regions == 0 or not last.pmap_id then return nil end
  local regions, ids = {}, {}
  for _, r in ipairs(last.regions) do
    if type(r) == "table" and r.region_id ~= nil then
      local t = { region_id = tostring(r.region_id), type = r.type or "rid" }
      if r.params ~= nil then t.params = r.params end
      regions[#regions + 1] = t
      ids[#ids + 1] = t.type .. ":" .. t.region_id
    end
  end
  if #regions == 0 then return nil end
  return {
    key = tostring(last.pmap_id) .. "|" .. table.concat(ids, ","),
    pmap_id = tostring(last.pmap_id),
    regions = regions,
    ordered = last.ordered,
    user_pmapv_id = last.user_pmapv_id,
  }
end

--- Current map version for `pmap_id` from the reported `pmaps` list ([{pmap_id = pmapv_id}, ...]).
function M.map_version(r, pmap_id)
  for _, m in ipairs(type(r.pmaps) == "table" and r.pmaps or {}) do
    if type(m) == "table" and m[pmap_id] then return m[pmap_id] end
  end
end

return M
