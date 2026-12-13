"""python3 util/linux/test_orbweaver_apps.py"""

import orbweaver_apps as apps

assert apps.combo("Ctrl+Shift+T") == [29, 42, 20]
assert apps.combo("Ctrl+Num +") == [29, 78] and apps.combo("ctrl + =") == [29, 13] and apps.combo("") == []
assert apps.steps(["Ctrl+C", "wait 100", "type aB!", ""]) == [[29, 46], 0.1, [30], [42, 48], [42, 2]]
for bad in (["Ctrl+Nope"], ["Ctrl+"], ["wait soon"], ["type é"]):
    try:
        apps.steps(bad)
        raise SystemExit(f"{bad} should have failed")
    except ValueError:
        pass

bits = apps.key_bits()
assert len(bits) == 26 and bits["01"] == 0 and bits["Thumb lower"] == 5
config = apps.validate({"any": {"01": {"keys": "A"}, "02": {"keys": "B"}, "03": {"keys": "C"}},
                        "apps": [{"id": "org.Test", "name": "Test", "keys": {"02": {"keys": "X"}, "03": {"keypad": True}}}]})
assert apps.actions_for(config, "other") == {bits["01"]: {"keys": "A"}, bits["02"]: {"keys": "B"}, bits["03"]: {"keys": "C"}}
assert apps.actions_for(config, "org.test") == {bits["01"]: {"keys": "A"}, bits["02"]: {"keys": "X"}}


class Log:
    def __init__(self):
        self.said = []

    def start(self, bit, action):
        self.said.append(("start", bit, action))

    def end(self, bit):
        self.said.append(("end", bit))

    def end_all(self):
        self.said.append("end all")


def held(*keys):
    data = [1, 0, 0, 0, 0, 0]
    for bit in keys:
        data[1 + bit // apps.COLS] |= 1 << bit % apps.COLS
    return data


log = Log()
t = apps.Takeover(log)
a, b = {0: "a", 8: "b"}, {0: "other"}
t.reply(a, held(8), 1.0)  # pressed before the keypad had our mask: it typed that one itself
t.reply(a, held(), 1.01)
t.reply(a, held(0, 8), 1.02)  # ours now
t.reply(b, held(0, 8), 1.03)  # another application comes to the front while both are held
t.reply(b, held(), 1.04)
t.reply(a, held(8), 1.05)  # 8 was not in the mask just before
t.reply(a, held(), 1.06)
t.reply(a, held(0), 2.0)  # so long since the last request that the keypad took its keys back
assert log.said == [("end", 8), ("start", 0, "a"), ("start", 8, "b"), ("end", 0), ("end", 8), ("end", 8)], log.said
t.lost()
assert log.said[-1] == "end all"


class Keyboard(apps.VirtualKeyboard):
    def __init__(self):
        self.lock, self.down, self.events = apps.threading.Lock(), apps.collections.Counter(), []

    def _event(self, kind, code, value):
        if kind:
            self.events.append((code, value))


k = Keyboard()
acts = apps.Actions(k)
acts.start(0, {"keys": "Ctrl+C"})
acts.start(1, {"keys": "Ctrl"})
acts.end(0)
acts.end(1)
assert k.events == [(29, 1), (46, 1), (46, 0), (29, 0)], k.events  # Ctrl stays down until both are up
print("ok")
