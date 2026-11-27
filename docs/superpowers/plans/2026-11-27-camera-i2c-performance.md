# K10 Camera and I²C Performance Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Keep buttons and temperature/humidity updates active while delivering a stable 15 FPS camera preview without recurring I²C timeout traces.

**Architecture:** Keep hardware timer callbacks limited to `micropython.schedule`. Convert periodic AHT20 acquisition into a two-phase soft-callback state machine, then remove the full-frame Python copy from the camera preview path while retaining copying for file-save operations.

**Tech Stack:** MicroPython, ESP32-S3 machine timers and I²C, LVGL 9, C camera module, Python `unittest`/AST regression tests.

## Global Constraints

- Camera preview target is approximately 15 FPS.
- Buttons remain on a 50 ms polling interval during preview.
- Temperature and humidity continue updating approximately once per second.
- Existing public APIs remain unchanged.
- C camera output remains 480×320 RGB565 cropped centrally to 240×320.

---

### Task 1: Non-blocking periodic AHT20 measurement

**Files:**
- Modify: `ports/esp32/modules/k10_base/_k10_base.py:695-758`
- Modify: `ports/esp32/modules/k10_base/_k10_base.py:2485-2520`
- Test: `tests/test_k10_timer_safety.py`

**Interfaces:**
- Produces: `aht20.start_measurement() -> bool`
- Produces: `aht20.finish_measurement() -> bool`
- Produces: `aht20.measurement_time_ms() -> int`
- Consumes: `time.ticks_ms()` and `time.ticks_diff()`

- [ ] **Step 1: Add failing state-machine safety tests**

Extend `tests/test_k10_timer_safety.py` to assert that `_scheduled_callback` contains no `sleep` call and calls both `start_measurement` and `finish_measurement`. Also assert `_k10_timer` initializes `_temp_measure_pending`.

- [ ] **Step 2: Run the tests and verify RED**

Run:

```bash
python -m unittest tests/test_k10_timer_safety.py
```

Expected: failures because `start_measurement`, `finish_measurement`, and `_temp_measure_pending` do not yet exist.

- [ ] **Step 3: Split AHT20 acquisition into start and finish phases**

In `AHT20`, move command transmission and result parsing into:

```python
def start_measurement(self, crc_en=True):
    if not self._ready():
        return False
    self._measurement_crc_en = crc_en
    self._measurement_recv_len = (
        self.CMD_MEASUREMENT_DATA_CRC_LEN
        if crc_en else self.CMD_MEASUREMENT_DATA_LEN
    )
    self._write_command_args(
        self.CMD_MEASUREMENT,
        self.CMD_MEASUREMENT_PARAMS_1ST,
        self.CMD_MEASUREMENT_PARAMS_2ND,
    )
    return True

def finish_measurement(self):
    l_data = self._i2c.readfrom(self._addr, self._measurement_recv_len)
    return self._parse_measurement_data(l_data, self._measurement_crc_en)
```

Keep the existing synchronous `measure()` API by calling `start_measurement()`, sleeping for `CMD_MEASUREMENT_TIME`, then calling `finish_measurement()`. Expose delegating methods with the same names on the lowercase `aht20` wrapper, plus:

```python
def measurement_time_ms(self):
    return int(self._aht20.CMD_MEASUREMENT_TIME * 1000)
```

- [ ] **Step 4: Drive periodic measurement without sleeping**

Initialize:

```python
self._temp_measure_pending = False
self._temp_measure_started_ms = 0
```

In `_scheduled_callback`, poll expansion IO first. If a temperature measurement is pending and at least `self._temp.measurement_time_ms()` milliseconds elapsed, call `finish_measurement()` and clear pending state. Every twentieth callback, start a new measurement only when none is pending. On `OSError`, clear pending state and retain previous sensor values.

- [ ] **Step 5: Run timer tests and verify GREEN**

Run:

```bash
python -m unittest tests/test_k10_timer_safety.py
```

Expected: all timer safety tests pass.

### Task 2: 15 FPS preview without a Python full-frame copy

**Files:**
- Modify: `ports/esp32/modules/k10_base/_k10_base.py:2008-2058`
- Modify: `ports/esp32/modules/k10_base/_k10_base.py:2116-2147`
- Create: `tests/test_camera_preview_path.py`

**Interfaces:**
- Produces: `Screen.show_camera_img(buf, swap=True, copy=True)`
- Preview consumes: `show_camera_img(buf, copy=False)`
- Save and external callers retain the default `copy=True`

- [ ] **Step 1: Add failing preview-path tests**

Create AST tests that assert:

```python
self.assertEqual(timer_period, 66)
self.assertTrue(preview_calls_show_camera_img_with_copy_false)
self.assertTrue(show_camera_img_has_copy_parameter_defaulting_true)
```

- [ ] **Step 2: Run the preview tests and verify RED**

Run:

```bash
python -m unittest tests/test_camera_preview_path.py
```

Expected: failures because the timer is 33 ms and `copy` is not a parameter.

- [ ] **Step 3: Add the no-copy preview branch**

Change the method signature to:

```python
def show_camera_img(self, buf, swap=True, copy=True):
```

For `copy=True`, preserve the current `display_buf` copy. For `copy=False`, retain the object as `self._camera_frame`, use that writable buffer directly for RGB565 swap, and assign it to `self.img_dsc.data`. Do not modify save paths, which depend on `display_buf`.

- [ ] **Step 4: Set the preview timer to 66 ms**

Change `_camera_preview_tick` to call:

```python
self.show_camera_img(buf, copy=False)
```

Create the LVGL timer with:

```python
self.camera_timer = lv.timer_create(
    lambda t: self._camera_preview_tick(camera), 66, None
)
```

- [ ] **Step 5: Run all Python regression tests**

Run:

```bash
python -m unittest tests/test_k10_timer_safety.py tests/test_camera_preview_path.py
```

Expected: all tests pass.

### Task 3: Firmware and hardware verification

**Files:**
- Verify: `ports/esp32/build-ESP32_GENERIC_S3/micropython.bin`

**Interfaces:**
- Consumes the implementations from Tasks 1 and 2.
- Produces a flashable ESP32-S3 firmware image.

- [ ] **Step 1: Check source formatting and IDE diagnostics**

Run `git diff --check` for changed source and test files, then check IDE diagnostics for those files. Expected: no new errors.

- [ ] **Step 2: Build the complete firmware**

Run:

```bash
source /home/haha/桌面/K10_Micropython/esp-idf/export.sh
cd ports/esp32
make -j2
```

Expected: exit code 0 and a generated `build-ESP32_GENERIC_S3/micropython.bin`.

- [ ] **Step 3: Perform the device soak test**

Flash the firmware and run the approved camera sample for at least 10 minutes. Expected:

- no `[Errno 116] ETIMEDOUT` traceback;
- no one-second periodic preview pause;
- preview remains near 15 FPS;
- buttons respond and temperature/humidity values continue changing.

- [ ] **Step 4: Commit only task-owned files**

Commit source, tests, spec, and plan after Git identity is configured. Do not stage unrelated existing workspace changes.

