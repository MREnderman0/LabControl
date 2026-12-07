import time

from ..profile import Stage

STAGE = Stage("PRM1-Z8", 512 * 67 / 17.87, 0, 360, "simulated_profile")


class Symbol:
    def __init__(self, peer, name):
        self.peer, self.name = peer, name

    def __call__(self, *args):
        return self.peer.call(self.name, args)


class Peer:
    def __init__(self, serial="27000001"):
        self.serial = serial
        self.position = STAGE.encode(20)
        self.bits = 0x80000400
        self.backlash = 1920
        self.target = None
        self.calls, self.writes, self.queue = [], [], []
        self.last_reply = time.perf_counter() - 1
        self.stale = False
        self.fail_write = False
        self.fail_restore = False
        self.symbols = {}

    def __getattr__(self, name):
        if name not in self.symbols:
            self.symbols[name] = Symbol(self, name)
        return self.symbols[name]

    def call(self, name, args):
        self.calls.append((name, args))
        if name == "TLI_BuildDeviceList":
            return 0
        assert args[0] == self.serial.encode()
        values = args[1:]
        if name == "CC_GetHardwareInfoBlock":
            obj = values[0]._obj
            obj.serial, obj.model, obj.firmware, obj.channels = int(self.serial), b"KDC101", 131595, 1
        elif name == "CC_TimeSinceLastMsgReceived":
            values[0]._obj.value = int((time.perf_counter() - self.last_reply) * 1000)
            return True
        elif name.startswith("CC_Request"):
            if not self.stale:
                self.last_reply = time.perf_counter()
        elif name == "CC_GetNextMessage":
            if not self.queue:
                return False
            for value, target in zip(self.queue.pop(0), values):
                target._obj.value = value
            return True
        elif name == "CC_GetVelParams":
            values[0]._obj.value, values[1]._obj.value = 147, 429410
        elif name == "CC_GetHomingParamsBlock":
            home = values[0]._obj
            home.direction, home.limit_switch, home.velocity, home.offset = 2, 1, 429410, 7680
        elif name == "CC_GetBacklash":
            return self.backlash
        elif name == "CC_GetLimitSwitchParams":
            for target, value in zip(values, (4, 1, 1920, 1920, 1)):
                target._obj.value = value
        elif name == "CC_GetMotorParamsExt":
            for target, value in zip(values, (512, 67, 17.87)):
                target._obj.value = value
        elif name == "CC_GetPositionCounter":
            return self.position
        elif name == "CC_GetStatusBits":
            return self.bits
        elif name in {"CC_MoveToPosition", "CC_Home", "CC_StopImmediate"}:
            self.writes.append((name, values))
            if self.fail_write or (
                self.fail_restore and name == "CC_MoveToPosition" and values[0] == STAGE.encode(20)
            ):
                return 1
            if name == "CC_MoveToPosition":
                self.target = values[0]
                self.bits |= 0x10
            elif name == "CC_StopImmediate":
                self.bits &= ~0x2F0
            else:
                self.target = 0
                self.bits |= 0x200
        elif name not in {"CC_Open", "CC_Close", "CC_EnableLastMsgTimer"}:
            raise AssertionError(name)
        return 0

    def complete(self):
        self.position = self.target
        self.bits = 0x80000400
        self.queue.append((2, 1, self.position))
