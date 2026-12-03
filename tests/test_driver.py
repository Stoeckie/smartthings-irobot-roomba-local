"""Run the Edge driver (src/init.lua) with a mocked SmartThings runtime against a fake Roomba:
password fetch while HOME is "held", MQTT login, state from shadow updates, commands, wrong password.

    pip install lupa pytest
    python -m pytest tests
"""
import json
import pathlib
import socket
import threading
import time

import pytest
from lupa import lua53

HERE = pathlib.Path(__file__).resolve().parent
SRC = HERE.parent / "src"
BLID = "ABCDEF0123456789"
PW = ":1:1234567890:TestPasswordXyz"


def mqtt_read(conn):
    first = conn.recv(1)
    if not first:
        return None, None
    mult, length = 1, 0
    while True:
        b = conn.recv(1)[0]
        length += (b & 0x7F) * mult
        if not b & 0x80:
            break
        mult *= 128
    body = b""
    while len(body) < length:
        chunk = conn.recv(length - len(body))
        if not chunk:
            return None, None
        body += chunk
    return first[0], body


def mqtt_str(b, pos):
    n = (b[pos] << 8) | b[pos + 1]
    return b[pos + 2:pos + 2 + n].decode(), pos + 2 + n


def publish(topic, payload, qos=1, pid=7):
    t = topic.encode()
    body = len(t).to_bytes(2, "big") + t + (pid.to_bytes(2, "big") if qos else b"") + payload.encode()
    return bytes([0x30 | (qos << 1)]) + varlen(len(body)) + body


def varlen(n):
    out = b""
    while True:
        b = n % 128
        n //= 128
        out += bytes([b | (0x80 if n else 0)])
        if not n:
            return out


class FakeRoomba:
    def __init__(self):
        self.srv = socket.socket()
        self.srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(5)
        self.port = self.srv.getsockname()[1]
        self.listening = False   # HOME held
        self.password = PW
        self.commands = []
        self.payloads = []
        self.last_command = {"command": "start", "initiator": "rmtApp", "time": 1, "ordered": 1, "pmap_id": "PMAP1",
                             "regions": [{"region_id": "5", "type": "rid"}], "user_pmapv_id": "V1"}
        self.logins = []
        self.phase = "charge"
        self.mission = {}
        self.learning = True
        self.deltas = []
        self.conn = None
        threading.Thread(target=self.serve, daemon=True).start()

    def state(self):
        cycle = "none" if self.phase in ("charge",) else "clean"
        return json.dumps({"state": {"reported": {"batPct": 87, "bin": {"present": True, "full": False},
                                                   "lastCommand": self.last_command, "pmaps": [{"PMAP1": "V2"}],
                                                   "pmapLearningAllowed": self.learning,
                                                   "cleanMissionStatus": {"cycle": cycle, "phase": self.phase,
                                                                          "error": 0, "mssnM": 3, **self.mission}}}})

    def push(self):
        self.conn.sendall(publish(f"$aws/things/{BLID}/shadow/update", self.state(), qos=0))

    def serve(self):
        while True:
            conn, _ = self.srv.accept()
            threading.Thread(target=self.handle, args=(conn,), daemon=True).start()

    def handle(self, conn):
        try:
            first = conn.recv(1, socket.MSG_PEEK)
            if first == b"\xf0":
                req = conn.recv(7)
                assert req == bytes.fromhex("f005efcc3b2900")
                if self.listening:
                    rest = bytes.fromhex("efcc3b2900") + self.password.encode() + b"\x00"
                    conn.sendall(b"\xf0" + bytes([len(rest)]) + rest)
                else:
                    time.sleep(0.5)
                conn.close()
                return
            t, body = mqtt_read(conn)
            assert t == 0x10
            pos = 10
            cid, pos = mqtt_str(body, pos)
            user, pos = mqtt_str(body, pos)
            pw, pos = mqtt_str(body, pos)
            self.logins.append((cid, user, pw))
            if user != BLID or pw != self.password:
                conn.sendall(bytes([0x20, 2, 0, 4]))
                conn.close()
                return
            conn.sendall(bytes([0x20, 2, 0, 0]))
            self.conn = conn
            while True:
                t, body = mqtt_read(conn)
                if t is None:
                    return
                kind = t >> 4
                if kind == 8:  # SUBSCRIBE
                    conn.sendall(bytes([0x90, 3]) + body[:2] + b"\x00")
                    conn.sendall(publish(f"$aws/things/{BLID}/shadow/update",
                                         json.dumps({"state": {"reported": {"name": "Nounou", "sku": "s955840"}}})))
                    conn.sendall(publish(f"$aws/things/{BLID}/shadow/update", self.state()))
                elif kind == 3:
                    topic, p = mqtt_str(body, 0)
                    cmd = json.loads(body[p:])
                    if topic == "delta":
                        self.deltas.append(cmd["state"])
                        if "pmapLearningAllowed" in cmd["state"]:
                            self.learning = cmd["state"]["pmapLearningAllowed"]
                        conn.sendall(publish(f"$aws/things/{BLID}/shadow/update", self.state(), qos=0))
                        continue
                    self.commands.append(cmd["command"])
                    self.payloads.append(cmd)
                    self.last_command = {k: v for k, v in cmd.items() if k != "time"}
                    self.phase = {"start": "run", "resume": "run", "pause": "stop", "dock": "hmUsrDock",
                                  "stop": "stop"}.get(cmd["command"], self.phase)
                    conn.sendall(publish(f"$aws/things/{BLID}/shadow/update", self.state(), qos=0))
                elif kind == 12:
                    conn.sendall(bytes([0xD0, 0]))
                elif kind == 4:
                    pass
        except (OSError, AssertionError, IndexError):
            conn.close()


HARNESS = r'''
local function capmock(path)
  return setmetatable({}, {
    __index = function(t, k)
      if k == "NAME" then return path:match("([^.]+)$") end
      local v = capmock(path .. "." .. k); rawset(t, k, v); return v end,
    __call = function(_, a) return { path = path, arg = a } end })
end
local caps = capmock("cap")
for _, id in ipairs({ "refresh", "switch", "robotCleanerMovement", "momentary", "battery", "mode" }) do caps[id].ID = id end
caps["silvervalley08660.robotFavorites"].ID = "robotFavorites"
caps["silvervalley08660.robotBin"].ID = "robotBin"
package.loaded["st.capabilities"] = caps
package.loaded["st.driver"] = function(name, tmpl) DRIVER = tmpl; return { run = function() end } end
LOG = {}
local function L(p) return function(m) LOG[#LOG + 1] = p .. m; print(p .. m) end end
package.loaded["log"] = { info = L("I "), warn = L("W "), error = L("E "), debug = function() end }
package.loaded["st.json"] = require "st_json"
TASKS = {}
SLEEPS = {}
package.loaded["cosock"] = { spawn = function(fn) TASKS[#TASKS + 1] = coroutine.create(fn) end,
  socket = { gettime = function() return py_time() end } }

local function wrap(ps)
  local w = {}
  function w:settimeout(t) ps.settimeout(t) end
  function w:send(d, i) local n, e = ps.send(d, i or 1); if n then return n end; return nil, e end
  function w:receive(n)
    local d, e = ps.receive(n)
    if d then return d end
    if e == "timeout" then coroutine.yield(); e = "wantread" end -- luasec on the hub says wantread
    return nil, e, ""
  end
  function w:close() ps.close() end
  return w
end
package.loaded["transport"] = {
  PORT = 8883,
  connect_tls = function(ip, port, timeout)
    local ps, err = py_connect(ip)
    if not ps then return nil, err end
    return wrap(ps)
  end,
  discover = function(prefix, window)
    return { { ip = "127.0.0.1", data = py_discovery() } }
  end,
  sleep = function(secs) SLEEPS[#SLEEPS + 1] = secs; coroutine.yield() end,
  http_get = function(ip, port, path, timeout) return py_http_get(ip, port, path) end,
  now = function() return py_time() end,
}
function STEP()
  for _, co in ipairs(TASKS) do
    if coroutine.status(co) == "suspended" then
      local ok, err = coroutine.resume(co)
      if not ok then print("task error " .. tostring(err)) end
    end
  end
end

DEVICES = {}
function NEW_DEVICE(info)
  local d = { id = info.id or ("dev" .. (#DEVICES + 1)), fields = {}, preferences = info.preferences or {},
              device_network_id = info.device_network_id, label = info.label, events = {}, state = "?",
              profile = { components = { main = { id = "main" }, connection = { id = "connection" }, mission = { id = "mission" } } } }
  function d:get_field(k) return self.fields[k] end
  function d:set_field(k, v) self.fields[k] = v end
  function d:emit_event(e) self.events[#self.events + 1] = e end
  function d:emit_component_event(c, e) self.events[#self.events + 1] = { path = c.id .. ":" .. e.path, arg = e.arg } end
  DELAYED = DELAYED or {}
  d.thread = { call_with_delay = function(_, secs, fn) DELAYED[#DELAYED + 1] = fn end,
               call_on_schedule = function() end }
  function d:online() self.state = "online" end
  function d:offline() self.state = "offline" end
  DEVICES[#DEVICES + 1] = d
  return d
end
DRIVER_OBJ = { get_devices = function() return DEVICES end,
  try_create_device = function(self, info) NEW_DEVICE(info) end, environment_info = { hub_ipv4 = "127.0.0.1" } }
'''


class PySock:
    def __init__(self, port):
        self.s = socket.create_connection(("127.0.0.1", port), timeout=5)
        self.t = 5

    def settimeout(self, t):
        self.t = t
        self.s.settimeout(0.2 if t is None else min(t, 0.2))

    def send(self, d, i):
        data = d[int(i) - 1:]
        self.s.sendall(data)
        return len(d), None

    def receive(self, n):
        try:
            d = self.s.recv(int(n))
        except socket.timeout:
            return None, b"timeout"   # bytes: a Python str is not equal to a Lua string with encoding=None
        except OSError as e:
            return None, str(e).encode()
        if not d:
            return None, b"closed"
        return d, None

    def close(self):
        self.s.close()


@pytest.fixture
def env():
    robot = FakeRoomba()
    lua = lua53.LuaRuntime(unpack_returned_tuples=True, encoding=None)
    g = lua.globals()
    g.py_time = time.time
    g.py_http_get = lambda ip, port, path: (None, "no bridge")
    g.py_connect = lambda ip: (PySock(robot.port), None)
    g.py_discovery = lambda: json.dumps({"hostname": f"iRobot-{BLID}", "ip": "127.0.0.1", "robotname": "Nounou",
                                         "sku": "s955840", "proto": "mqtt", "ver": "3"}).encode()
    lua.execute(f'package.path = "{SRC}/?.lua;{HERE}/?.lua;" .. package.path'.encode())
    lua.execute(HARNESS.encode())
    lua.execute(f'dofile("{SRC}/init.lua")'.encode())
    return robot, lua


def run_until(lua, cond, secs=8):
    end = time.time() + secs
    while time.time() < end:
        lua.execute(b"STEP()")
        if cond():
            return True
        time.sleep(0.02)
    return False


def events(lua, dev):
    out = {}
    for i in range(1, len(dev.events) + 1):
        e = dev.events[i]
        out[e.path] = e.arg
    return out


def test_password_login_state_commands(env):
    robot, lua = env
    lua.execute(b"DRIVER.discovery(DRIVER_OBJ, {}, function() return true end)")
    dev = lua.eval(b"DEVICES[1]")
    assert dev is not None and dev.label == b"Nounou"
    lua.execute(b"DRIVER.lifecycle_handlers.added(DRIVER_OBJ, DEVICES[1])")
    assert dev.fields[b"blid"] == BLID.encode() and dev.fields[b"ip"] == b"127.0.0.1"
    # no password yet: the driver keeps asking, robot stays quiet
    run_until(lua, lambda: False, 1)
    assert dev.fields[b"pw"] is None
    assert any(b"hold HOME" in (lua.eval(b"LOG")[i] or b"") for i in range(1, len(lua.eval(b"LOG")) + 1))
    robot.listening = True
    assert run_until(lua, lambda: dev.state == b"online")
    assert dev.fields[b"pw"] == PW.encode()
    assert robot.logins[-1] == (BLID, BLID, PW)
    assert run_until(lua, lambda: b"cap.battery.battery" in events(lua, dev))
    assert events(lua, dev)[b"cap.battery.battery"] == 87
    paths = {dev.events[i].path for i in range(1, len(dev.events) + 1)}
    assert b"cap.robotCleanerMovement.robotCleanerMovement.charging" in paths
    assert b"cap.switch.switch.off" in paths
    assert b"connection:cap.silvervalley08660.connectionStatus.status" in paths   # own card at the bottom
    assert events(lua, dev)[b"cap.silvervalley08660.robotBin.binStatus"] == b"ok"

    lua.execute(b'DRIVER.capability_handlers.switch.on(DRIVER_OBJ, DEVICES[1])')
    assert run_until(lua, lambda: "start" in robot.commands)
    assert run_until(lua, lambda: b"cap.robotCleanerMovement.robotCleanerMovement.cleaning" in
                     {dev.events[i].path for i in range(1, len(dev.events) + 1)})
    lua.execute(b'DRIVER.capability_handlers.switch.off(DRIVER_OBJ, DEVICES[1])')
    assert run_until(lua, lambda: robot.commands[-2:] == ["pause", "dock"], 10)
    lua.execute(b'DRIVER.capability_handlers.robotBin.emptyBin(DRIVER_OBJ, DEVICES[1], {component="main"})')
    assert run_until(lua, lambda: robot.commands[-1] == "evac")
    lua.execute(b'DRIVER.capability_handlers.robotCleanerMovement.setRobotCleanerMovement('
                b'DRIVER_OBJ, DEVICES[1], {args={mode="cleaning"}})')
    assert run_until(lua, lambda: robot.commands[-1] in ("start", "resume"))


def test_wrong_stored_password_is_dropped(env):
    robot, lua = env
    lua.execute(b"DRIVER.discovery(DRIVER_OBJ, {}, function() return true end)")
    lua.execute(b'DEVICES[1].fields.pw = "wrong"')
    lua.execute(b"DRIVER.lifecycle_handlers.added(DRIVER_OBJ, DEVICES[1])")
    dev = lua.eval(b"DEVICES[1]")
    assert run_until(lua, lambda: dev.fields[b"pw"] is None)
    robot.listening = True
    assert run_until(lua, lambda: dev.state == b"online")
    assert dev.fields[b"pw"] == PW.encode()


def test_model_mapping():
    lua = lua53.LuaRuntime(unpack_returned_tuples=True)
    lua.execute(f'package.path = "{SRC}/?.lua;" .. package.path')
    m = lua.eval('require("roomba_model")')
    cases = [({"phase": "run", "cycle": "clean"}, "cleaning", True),
             ({"phase": "stop", "cycle": "clean"}, "pause", True),
             ({"phase": "stop", "cycle": "none"}, "idle", False),
             ({"phase": "hmUsrDock", "cycle": "clean"}, "homing", True),
             ({"phase": "charge", "cycle": "none"}, "charging", False),
             ({"phase": "evac", "cycle": "evac"}, "charging", False),
             ({"phase": "stuck", "cycle": "clean", "error": 17}, "alarm", True)]
    for cms, movement, active in cases:
        t = lua.table_from({"cleanMissionStatus": lua.table_from(cms)})
        v = m.view(t)
        assert (v.movement, v.active) == (movement, active), cms
    assert m.view(lua.table_from({"cleanMissionStatus": lua.table_from({"phase": "stuck", "error": 17})})).error_text == "Path blocked"


def test_favorites_learned_named_and_started(env):
    robot, lua = env
    lua.execute(b"DRIVER.discovery(DRIVER_OBJ, {}, function() return true end)")
    lua.execute(b'DEVICES[1].preferences.favoriteNames = "Kamer, Hele keuken"')
    lua.execute(b"DRIVER.lifecycle_handlers.added(DRIVER_OBJ, DEVICES[1])")
    dev = lua.eval(b"DEVICES[1]")
    robot.listening = True
    assert run_until(lua, lambda: dev.fields[b"programs"] is not None)
    progs = json.loads(dev.fields[b"programs"])
    assert len(progs) == 1 and progs[0]["pmap_id"] == "PMAP1" and progs[0]["regions"][0]["region_id"] == "5"

    def last(path):
        val = None
        for i in range(1, len(dev.events) + 1):
            if dev.events[i].path == path:
                val = dev.events[i].arg
        return val
    assert run_until(lua, lambda: last(b"cap.silvervalley08660.robotFavorites.supportedFavorites") is not None)
    modes = list(last(b"cap.silvervalley08660.robotFavorites.supportedFavorites").values())
    assert modes == [b"Idle", b"Whole home", b"Kamer"]
    # charging, not active -> Idle
    assert last(b"cap.silvervalley08660.robotFavorites.favorite") == b"Idle"
    lua.execute(b'DRIVER.capability_handlers.robotFavorites.setFavorite(DRIVER_OBJ, DEVICES[1], {component="main", args={favorite="Kamer"}})')
    assert run_until(lua, lambda: robot.payloads and robot.payloads[-1].get("regions"))
    pl = robot.payloads[-1]
    # no map version by default: the robot uses the map it has now (a stale version gives error 224 or 48)
    assert pl["command"] == "start" and pl["pmap_id"] == "PMAP1" and "user_pmapv_id" not in pl
    assert pl["regions"] == [{"region_id": "5", "type": "rid"}] and pl["initiator"] == "localApp"
    assert run_until(lua, lambda: last(b"cap.silvervalley08660.robotFavorites.favorite") == b"Kamer")
    # setting "Favorite's own version": as the iRobot app sends it
    lua.execute(b'DRIVER.capability_handlers.robotFavorites.setFavorite(DRIVER_OBJ, DEVICES[1], {component="main", args={favorite="Idle"}})')
    assert run_until(lua, lambda: robot.commands[-1] == "dock", 10)
    robot.phase = "charge"; robot.push()
    assert run_until(lua, lambda: last(b"cap.silvervalley08660.robotFavorites.favorite") == b"Idle")
    lua.execute(b'DEVICES[1].preferences.mapVersion = "favorite"')
    lua.execute(b'DRIVER.capability_handlers.robotFavorites.setFavorite(DRIVER_OBJ, DEVICES[1], {component="main", args={favorite="Kamer"}})')
    assert run_until(lua, lambda: robot.payloads[-1].get("regions") and robot.payloads[-1].get("user_pmapv_id") == "V1")
    # a plain start is not a favorite and must not merge with the old regions
    lua.execute(b'DRIVER.capability_handlers.robotFavorites.setFavorite(DRIVER_OBJ, DEVICES[1], {component="main", args={favorite="Whole home"}})')
    assert run_until(lua, lambda: last(b"cap.silvervalley08660.robotFavorites.favorite") == b"Whole home")
    assert len(json.loads(dev.fields[b"programs"])) == 1
    # list opened and closed without a choice: the shown favorite comes again, nothing may be sent
    n = len(robot.commands)
    lua.execute(b'DRIVER.capability_handlers.robotFavorites.setFavorite(DRIVER_OBJ, DEVICES[1], {component="main", args={favorite="Whole home"}})')
    for _ in range(20): lua.execute(b"STEP()")
    assert len(robot.commands) == n


def test_favorites_from_bridge(env):
    robot, lua = env
    calls = []

    def http_get(ip, port, path):
        path = path.decode() if isinstance(path, bytes) else path
        calls.append(path)
        if path == "/stbridge/info":
            return json.dumps({"service": "stoeckie-bridge", "id": "b1"}).encode(), None
        if path.startswith("/stbridge/irobot/" + BLID):
            return json.dumps({"name": "Nounou", "updated": 1, "favorites": [
                {"name": "Kamer", "command": "start",
                 "params": {"pmap_id": "PMAP1", "ordered": 1, "regions": [{"region_id": "5", "type": "rid"}]}},
                {"name": "Hele keuken", "command": "start",
                 "params": {"pmap_id": "PMAP1", "ordered": 1, "regions": [{"region_id": "7", "type": "rid"}]}},
            ]}).encode(), None
        return None, "HTTP 404"
    lua.globals().py_http_get = http_get
    lua.execute(b"DRIVER.discovery(DRIVER_OBJ, {}, function() return true end)")
    lua.execute(b'DEVICES[1].preferences.bridgeAddress = "127.0.0.1"')
    lua.execute(b"DRIVER.lifecycle_handlers.added(DRIVER_OBJ, DEVICES[1])")
    dev = lua.eval(b"DEVICES[1]")
    robot.listening = True
    assert run_until(lua, lambda: dev.state == b"online")
    lua.execute(b"for _, fn in ipairs(DELAYED) do fn() end; DELAYED = {}")  # the 10 s timer
    assert run_until(lua, lambda: dev.fields[b"cloud_favs"] is not None)

    def last(path):
        val = None
        for i in range(1, len(dev.events) + 1):
            if dev.events[i].path == path:
                val = dev.events[i].arg
        return val
    assert run_until(lua, lambda: last(b"cap.silvervalley08660.robotFavorites.supportedFavorites") is not None and
                     list(last(b"cap.silvervalley08660.robotFavorites.supportedFavorites").values()) == [b"Idle", b"Whole home", b"Kamer", b"Hele keuken"])
    lua.execute(b'DRIVER.capability_handlers.robotFavorites.setFavorite(DRIVER_OBJ, DEVICES[1], {component="main", args={favorite="Hele keuken"}})')
    assert run_until(lua, lambda: robot.payloads and robot.payloads[-1].get("regions") == [{"region_id": "7", "type": "rid"}])
    assert "user_pmapv_id" not in robot.payloads[-1] or robot.payloads[-1]["user_pmapv_id"] == "V2"
    assert run_until(lua, lambda: last(b"cap.silvervalley08660.robotFavorites.favorite") == b"Hele keuken")
    # Refresh asks the bridge to fetch again
    lua.execute(b"DRIVER.capability_handlers.refresh.refresh(DRIVER_OBJ, DEVICES[1])")
    assert run_until(lua, lambda: any("refresh=1" in c for c in calls))


def last_of(dev, path):
    val = None
    for i in range(1, len(dev.events) + 1):
        if dev.events[i].path == path:
            val = dev.events[i].arg
    return val


def has_log(lua, text):
    logs = lua.eval(b"LOG")
    return any(text in (logs[i] or b"") for i in range(1, len(logs) + 1))


def test_init_keeps_platform_favorite_and_bin(env):
    # driver restart while the robot cleans with a full bin: no "Idle" / "ok" placeholder over the real state
    robot, lua = env
    lua.execute(b"DRIVER.discovery(DRIVER_OBJ, {}, function() return true end)")
    lua.execute(b"""local known = { robotFavorites = { favorite = "Whole home" }, robotBin = { binStatus = "full" } }
        DEVICES[1].get_latest_state = function(_, comp, cap, attr) return (known[cap] or {})[attr] end""")
    lua.execute(b"DRIVER.lifecycle_handlers.added(DRIVER_OBJ, DEVICES[1])")
    dev = lua.eval(b"DEVICES[1]")
    run_until(lua, lambda: False, 0.5)
    assert last_of(dev, b"cap.silvervalley08660.robotFavorites.supportedFavorites") is not None
    assert last_of(dev, b"cap.silvervalley08660.robotFavorites.favorite") is None
    assert last_of(dev, b"cap.silvervalley08660.robotBin.binStatus") is None
    # once the robot reports, the real values go out
    robot.listening = True
    assert run_until(lua, lambda: last_of(dev, b"cap.silvervalley08660.robotFavorites.favorite") == b"Idle")
    assert last_of(dev, b"cap.silvervalley08660.robotBin.binStatus") == b"ok"


def test_command_while_offline_is_not_queued(env):
    robot, lua = env
    lua.execute(b"DRIVER.discovery(DRIVER_OBJ, {}, function() return true end)")
    lua.execute(b"DRIVER.lifecycle_handlers.added(DRIVER_OBJ, DEVICES[1])")
    dev = lua.eval(b"DEVICES[1]")
    run_until(lua, lambda: False, 0.3)
    lua.execute(b"DRIVER.capability_handlers.switch.on(DRIVER_OBJ, DEVICES[1])")
    assert has_log(lua, b"command start dropped")
    robot.listening = True
    assert run_until(lua, lambda: dev.state == b"online")
    run_until(lua, lambda: False, 0.5)
    assert "start" not in robot.commands


def test_password_retry_backs_off(env):
    robot, lua = env
    off = [0]
    lua.globals().py_time = lambda: time.time() + off[0]
    lua.execute(b"DRIVER.discovery(DRIVER_OBJ, {}, function() return true end)")
    lua.execute(b"DRIVER.lifecycle_handlers.added(DRIVER_OBJ, DEVICES[1])")
    assert run_until(lua, lambda: 5 in list(lua.eval(b"SLEEPS").values()), 3)
    off[0] = 700  # 10 minutes later, still no HOME press
    assert run_until(lua, lambda: 120 in list(lua.eval(b"SLEEPS").values()), 5)
    # Refresh: fast again
    lua.execute(b"SLEEPS = {}")
    lua.execute(b"DRIVER.capability_handlers.refresh.refresh(DRIVER_OBJ, DEVICES[1])")
    assert run_until(lua, lambda: 5 in list(lua.eval(b"SLEEPS").values()), 3)


def test_bad_message_does_not_end_session(env):
    robot, lua = env
    lua.execute(b"DRIVER.discovery(DRIVER_OBJ, {}, function() return true end)")
    lua.execute(b"""local d = DEVICES[1]; local orig = d.set_field; local n = 0
        function d:set_field(k, v, o)
          if k == "programs" and n == 0 then n = 1; error("boom") end
          return orig(self, k, v, o)
        end""")
    lua.execute(b"DRIVER.lifecycle_handlers.added(DRIVER_OBJ, DEVICES[1])")
    dev = lua.eval(b"DEVICES[1]")
    robot.listening = True
    assert run_until(lua, lambda: has_log(lua, b"message skipped"))
    lua.execute(b"DRIVER.capability_handlers.switch.on(DRIVER_OBJ, DEVICES[1])")
    assert run_until(lua, lambda: "start" in robot.commands)
    assert run_until(lua, lambda: last_of(dev, b"cap.battery.battery") == 87)
    assert len(robot.logins) == 1  # same session, no reconnect


def test_bridge_favorite_without_name_is_skipped(env):
    robot, lua = env

    def http_get(ip, port, path):
        path = path.decode() if isinstance(path, bytes) else path
        if path == "/stbridge/info":
            return json.dumps({"service": "stoeckie-bridge"}).encode(), None
        if path.startswith("/stbridge/irobot/" + BLID):
            return json.dumps({"favorites": [
                {"command": "start", "params": {"pmap_id": "PMAP1", "regions": [{"region_id": "9", "type": "rid"}]}},
                {"name": "Kamer", "command": "start",
                 "params": {"pmap_id": "PMAP1", "ordered": 1, "regions": [{"region_id": "5", "type": "rid"}]}},
            ]}).encode(), None
        return None, "HTTP 404"
    lua.globals().py_http_get = http_get
    lua.execute(b"DRIVER.discovery(DRIVER_OBJ, {}, function() return true end)")
    lua.execute(b'DEVICES[1].preferences.bridgeAddress = "127.0.0.1"')
    lua.execute(b"DRIVER.lifecycle_handlers.added(DRIVER_OBJ, DEVICES[1])")
    dev = lua.eval(b"DEVICES[1]")
    robot.listening = True
    assert run_until(lua, lambda: dev.state == b"online")
    lua.execute(b"for _, fn in ipairs(DELAYED) do fn() end; DELAYED = {}")
    assert run_until(lua, lambda: dev.fields[b"cloud_favs"] is not None)
    sup = b"cap.silvervalley08660.robotFavorites.supportedFavorites"
    assert run_until(lua, lambda: last_of(dev, sup) is not None and
                     list(last_of(dev, sup).values()) == [b"Idle", b"Whole home", b"Kamer"])
    lua.execute(b"DRIVER.capability_handlers.switch.on(DRIVER_OBJ, DEVICES[1])")
    assert run_until(lua, lambda: "start" in robot.commands)
    assert not has_log(lua, b"session crashed") and not has_log(lua, b"message skipped")


def test_mission_records_who_started_and_how_it_ended(env):
    robot, lua = env
    robot.listening = True
    lua.execute(b"DRIVER.discovery(DRIVER_OBJ, {}, function() return true end)")
    dev = lua.eval(b"DEVICES[1]")
    lua.execute(b"DRIVER.lifecycle_handlers.added(DRIVER_OBJ, DEVICES[1])")
    assert run_until(lua, lambda: dev.state == b"online")
    assert run_until(lua, lambda: b"cap.battery.battery" in events(lua, dev))
    robot.phase, robot.mission = "run", {"nMssn": 7, "initiator": "schedule"}
    robot.push()
    assert run_until(lua, lambda: events(lua, dev).get(b"mission:cap.silvervalley08660.robotMission.startedBy")
                     == b"robot schedule")
    # docking: a short "run" again is the same run, not a new one
    lua.execute(b"DELAYED = {}")
    robot.phase = "charge"
    robot.push()
    run_until(lua, lambda: False, 0.5)
    robot.phase = "run"
    robot.push()
    run_until(lua, lambda: False, 0.5)
    robot.phase = "charge"
    robot.push()
    run_until(lua, lambda: False, 0.5)
    assert b"mission:cap.silvervalley08660.robotMission.lastRun" not in events(lua, dev)
    lua.execute(b"for _, f in ipairs(DELAYED) do f() end")
    assert run_until(lua, lambda: b"mission:cap.silvervalley08660.robotMission.lastRun" in events(lua, dev))
    assert sum(1 for i in range(1, len(dev.events) + 1) if dev.events[i].path.endswith(b"robotMission.startedBy")) == 1
    text = events(lua, dev)[b"mission:cap.silvervalley08660.robotMission.lastRun"]
    assert text.endswith(b"started by robot schedule, done") and b" UTC, " in text
    # a run sent home is recorded as such; without initiator in the mission the last command's counts
    robot.last_command = dict(robot.last_command, command="start", initiator="rmtApp")
    robot.phase, robot.mission = "run", {"nMssn": 8, "initiator": "none"}
    robot.push()
    assert run_until(lua, lambda: events(lua, dev).get(b"mission:cap.silvervalley08660.robotMission.startedBy")
                     == b"iRobot app")
    robot.phase = "hmUsrDock"
    robot.push()
    lua.execute(b"DELAYED = {}")
    robot.phase = "charge"
    robot.push()
    run_until(lua, lambda: False, 0.5)
    lua.execute(b"for _, f in ipairs(DELAYED) do f() end")
    assert run_until(lua, lambda: events(lua, dev)[b"mission:cap.silvervalley08660.robotMission.lastRun"]
                     .endswith(b"started by iRobot app, stopped or sent home"))


def test_dock_is_resent_when_the_robot_stays_paused(env):
    robot, lua = env
    robot.listening = True
    lua.execute(b"DRIVER.discovery(DRIVER_OBJ, {}, function() return true end)")
    dev = lua.eval(b"DEVICES[1]")
    lua.execute(b"DRIVER.lifecycle_handlers.added(DRIVER_OBJ, DEVICES[1])")
    assert run_until(lua, lambda: dev.state == b"online")
    robot.phase = "stop"
    robot.mission = {"nMssn": 9}
    robot.push()
    assert run_until(lua, lambda: b"cap.robotCleanerMovement.robotCleanerMovement.pause" in
                     {dev.events[i].path for i in range(1, len(dev.events) + 1)})
    lua.execute(b"DELAYED = {}")
    lua.execute(b'DRIVER.capability_handlers.switch.off(DRIVER_OBJ, DEVICES[1])')
    assert run_until(lua, lambda: robot.commands[-1:] == ["dock"])
    robot.phase = "stop"     # the robot ignores the dock
    robot.push()
    time.sleep(0.3)
    run_until(lua, lambda: False, 0.5)
    n = robot.commands.count("dock")
    lua.execute(b"for _, f in ipairs(DELAYED) do f() end")
    assert run_until(lua, lambda: robot.commands.count("dock") == n + 1)


def test_map_learning_is_switched_on_again_never_off(env):
    """3-12-2026: with map learning off the s9+ refused every room job with error 224. The old setting "off" and
    the setting "on" both switch learning on again; the driver never switches it off."""
    robot, lua = env
    robot.listening = True
    lua.execute(b"DRIVER.discovery(DRIVER_OBJ, {}, function() return true end)")
    dev = lua.eval(b"DEVICES[1]")
    lua.execute(b"DRIVER.lifecycle_handlers.added(DRIVER_OBJ, DEVICES[1])")
    assert run_until(lua, lambda: dev.state == b"online")
    lua.execute(b'DEVICES[1].preferences.mapLearning = "off"')    # still stored from build 2026-12-02d
    lua.execute(b'DRIVER.lifecycle_handlers.infoChanged(DRIVER_OBJ, DEVICES[1], nil, '
                b'{old_st_store={preferences={mapLearning="robot"}}})')
    run_until(lua, lambda: False, 0.5)
    assert robot.deltas == [] and robot.learning is True          # learning is on: nothing to do, never off
    robot.learning = False
    robot.push()
    assert run_until(lua, lambda: robot.deltas == [{"pmapLearningAllowed": True}])
    assert robot.learning is True
    robot.push(); robot.push()
    run_until(lua, lambda: False, 0.5)
    assert len(robot.deltas) == 1 and robot.commands == []
    text = (HERE.parent / "profiles" / "roomba.yaml").read_text()
    assert "keep the map as it is" not in text


def test_problem_says_what_kind_of_error(env):
    """3-12-2026: a notification per kind of error. Problem follows the robot's error and goes back to none."""
    robot, lua = env
    robot.listening = True
    lua.execute(b"DRIVER.discovery(DRIVER_OBJ, {}, function() return true end)")
    dev = lua.eval(b"DEVICES[1]")
    lua.execute(b"DRIVER.lifecycle_handlers.added(DRIVER_OBJ, DEVICES[1])")
    assert run_until(lua, lambda: dev.state == b"online")
    key = b"mission:cap.silvervalley08660.robotProblem.problem"
    assert run_until(lua, lambda: events(lua, dev).get(key) == b"none")
    robot.phase = "stuck"; robot.mission = {"error": 2}; robot.push()
    assert run_until(lua, lambda: events(lua, dev).get(key) == b"brushes")
    robot.mission = {"error": 224}; robot.push()
    assert run_until(lua, lambda: events(lua, dev).get(key) == b"map")
    robot.mission = {"error": 99}; robot.push()
    assert run_until(lua, lambda: events(lua, dev).get(key) == b"other")
    robot.phase = "charge"; robot.mission = {}; robot.push()
    assert run_until(lua, lambda: events(lua, dev).get(key) == b"none")
    n = sum(1 for i in range(1, len(dev.events) + 1) if dev.events[i].path.endswith(b"robotProblem.problem"))
    robot.push(); robot.push()
    run_until(lua, lambda: False, 0.4)
    assert n == sum(1 for i in range(1, len(dev.events) + 1) if dev.events[i].path.endswith(b"robotProblem.problem"))
