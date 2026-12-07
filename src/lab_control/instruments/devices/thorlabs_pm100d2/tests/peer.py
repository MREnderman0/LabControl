import ctypes as ct


class Symbol:
    def __init__(self, fn):
        self.fn = fn

    def __call__(self, *args):
        return self.fn(*args)


class Peer:
    def __init__(self):
        self.wavelength, self.unit, self.power = 1550.0, 0, 0.001
        self.sensor, self.serial, self.model = b"S154C", b"MTEST", b"PM100D2"
        self.writes, self.calls = [], []
        self.fail_write = False
        self.fail_read = False
        self.ignore_write = False

    def __getattr__(self, name):
        symbol = Symbol(lambda *args: self.call(name, args))
        setattr(self, name, symbol)
        return symbol

    def call(self, name, args):
        self.calls.append((name, args))
        if name == "TLPMX_init":
            assert args[1:3] == (1, 0)
            args[3]._obj.value = 42
        elif name == "TLPMX_identificationQuery":
            for b, v in zip(args[1:], (b"Thorlabs", self.model, self.serial, b"5.7")):
                b.value = v
        elif name == "TLPMX_getSensorInfo":
            assert args[-1] == 1
            args[1].value, args[2].value = self.sensor, b"SENSOR"
        elif name == "TLPMX_getWavelength":
            if self.fail_read:
                return -1
            args[2]._obj.value = {0: self.wavelength, 1: 800, 2: 1700}[args[1]]
        elif name == "TLPMX_getPowerUnit":
            args[1]._obj.value = self.unit
        elif name == "TLPMX_measPower":
            args[1]._obj.value = self.power
        elif name.startswith("TLPMX_set"):
            self.writes.append((name, args[1]))
            if self.fail_write:
                return -1
            if not self.ignore_write:
                if name == "TLPMX_setWavelength":
                    self.wavelength = args[1]
                elif name == "TLPMX_setPowerUnit":
                    self.unit = args[1]
        elif name != "TLPMX_close":
            raise AssertionError(name)
        return 0


def write(pointer, value, kind=ct.c_uint32):
    ct.cast(pointer, ct.POINTER(kind))[0] = value
