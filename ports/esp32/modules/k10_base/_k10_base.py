import gc
from machine import Pin,PWM,ADC,Timer,I2C,I2S,SPI,SDCard
from micropython import schedule
import lvgl as lv
import time,vfs,camera,network,ubinascii
from umqtt.robust import MQTTClient as MQTT
from ili9xxx import Ili9341
import _thread
import fs_driver, math
from _thread import allocate_lock
import uasyncio as asyncio
gc.collect()
import struct

_k10_lv_fs_registered = False

def _k10_ensure_lv_fs():
    global _k10_lv_fs_registered
    if _k10_lv_fs_registered:
        return
    try:
        fs_drv = lv.fs_drv_t()
        fs_driver.fs_register(fs_drv, 'S')
    except Exception:
        pass
    _k10_lv_fs_registered = True

def _k10_to_lv_path(path):
    if not path:
        return None
    if isinstance(path, bytes):
        try:
            p = path.decode("utf-8")
        except Exception:
            return None
    else:
        p = str(path)
    if p.startswith("S:"):
        return p
    if p.startswith("/"):
        return "S:" + p
    return "S:/" + p

def _k10_lv_path_candidates(path):
    lv_path = _k10_to_lv_path(path)
    if lv_path is None:
        return ()
    # 先尝试 str；非 ASCII 文件名再回退尝试 utf-8 bytes
    candidates = [lv_path]
    try:
        if any(ord(ch) > 127 for ch in lv_path):
            candidates.append(lv_path.encode("utf-8"))
    except Exception:
        pass
    return tuple(candidates)

def _k10_abs_path(path):
    if not isinstance(path, str):
        raise TypeError("path must be str")
    p = path.strip()
    if not p:
        raise ValueError("path must not be empty")
    if p.startswith("/"):
        return p
    import os
    cwd = os.getcwd()
    if cwd.endswith("/"):
        return cwd + p
    return cwd + "/" + p

def _k10_ensure_exists(path, kind="path"):
    import uos
    try:
        uos.stat(path)
    except OSError:
        raise OSError("{} not found: {}".format(kind, path))

def _k10_parent_dir(path):
    idx = path.rfind("/")
    if idx <= 0:
        return "/"
    return path[:idx]

def _k10_tf_path(name):
    if not isinstance(name, str):
        raise TypeError("name must be str")
    name = name.strip()
    if not name:
        raise ValueError("name must not be empty")
    if name.startswith("/sd/"):
        return name
    return "/sd/" + name

def _k10_prepare_sd(path):
    if path.startswith("/sd/"):
        if not smart_sd_mount():
            raise Exception("SD卡智能挂载失败")

_K10_FRAME_BYTES = 240 * 320 * 2
_K10_SCR_W = 240
_K10_SCR_H = 320

def _k10_rgb565_to_bmp24(path, rgb565_data, swap=True):
    """Write standard 24-bit BMP (PC-readable) from RGB565 camera frame."""
    width = _K10_SCR_W
    height = _K10_SCR_H
    if len(rgb565_data) != _K10_FRAME_BYTES:
        raise OSError("Invalid frame size")

    frame = bytearray(rgb565_data)
    if swap:
        try:
            lv.draw_sw_rgb565_swap(frame, len(frame) // 2)
        except Exception:
            pass

    row_size = ((width * 3 + 3) // 4) * 4
    pixel_data_size = row_size * height
    file_size = 54 + pixel_data_size
    header = bytearray(54)
    header[0:2] = b"BM"
    struct.pack_into("<I", header, 2, file_size)
    struct.pack_into("<I", header, 10, 54)
    struct.pack_into("<I", header, 14, 40)
    struct.pack_into("<i", header, 18, width)
    struct.pack_into("<i", header, 22, height)
    struct.pack_into("<H", header, 26, 1)
    struct.pack_into("<H", header, 28, 24)
    struct.pack_into("<I", header, 34, pixel_data_size)

    row = bytearray(row_size)
    with open(path, "wb") as f:
        f.write(header)
        for y in range(height - 1, -1, -1):
            off = 0
            base = y * width * 2
            for x in range(width):
                i = base + x * 2
                pixel = frame[i] | (frame[i + 1] << 8)
                r = ((pixel >> 11) & 0x1F) * 255 // 31
                g = ((pixel >> 5) & 0x3F) * 255 // 63
                b = (pixel & 0x1F) * 255 // 31
                row[off] = b
                row[off + 1] = g
                row[off + 2] = r
                off += 3
            f.write(row)

def _k10_bmp24_to_rgb565(data):
    """Read 24-bit BMP (written by _k10_rgb565_to_bmp24) back to RGB565."""
    width = _K10_SCR_W
    height = _K10_SCR_H
    if len(data) < 54 or data[:2] != b"BM":
        raise OSError("Not a BMP file")
    w = struct.unpack_from("<i", data, 18)[0]
    h = struct.unpack_from("<i", data, 22)[0]
    if w != width or h != height:
        raise OSError("Unsupported BMP size")
    row_size = ((width * 3 + 3) // 4) * 4
    if len(data) < 54 + row_size * height:
        raise OSError("Truncated BMP file")
    frame = bytearray(_K10_FRAME_BYTES)
    offset = 54
    for bmp_y in range(height):
        row = data[offset:offset + row_size]
        offset += row_size
        screen_y = height - 1 - bmp_y
        base = screen_y * width * 2
        for x in range(width):
            b = row[x * 3]
            g = row[x * 3 + 1]
            r = row[x * 3 + 2]
            r5 = (r * 31 + 127) // 255
            g6 = (g * 63 + 127) // 255
            b5 = (b * 31 + 127) // 255
            pixel = (r5 << 11) | (g6 << 5) | b5
            i = base + x * 2
            frame[i] = pixel & 0xFF
            frame[i + 1] = (pixel >> 8) & 0xFF
    return frame

'''
K10的引脚操作类
K10分为原生esp32S3的引脚和IO扩展芯片的引脚
引脚编号大于等于50的是IO扩展芯片的引脚
'''
# K10的引脚映射   P0, P1, P2, P3, P4, P5, P6, P7, P8, P9, P10, P11, P12, P13, P14, P15, P16, P17, P18, P19, P20    
pins_remap_k10 = (1, 2,  57, 66, 65, 64, 63, -1, 60, 61, 62,  52,  53,  54,  55,  56,  -1,  -1,  -1,  48,  47)
k10_i2c = I2C(0, scl=48, sda=47, freq=100000)
'''
定时读取IO扩展的所有IO口，这样可以避免频繁操作不同IO口时，频繁的去读取
也是为了同步解决所有IO都设置为了输入时，因为是浮空状态会频繁的产生中断去读，就会导致I2C总线上拥挤
'''
__extio_dfrobot_value = bytearray([0x00, 0x00])  # 确保变量在全局范围内初始化
__dfrobot_buttons = {}

def dfrobot_global_irq_handler_timer():
    # 遍历所有按钮，根据引脚状态处理
    try:
        #time.sleep_ms(10)  # 防抖处理
        if not __dfrobot_buttons:
            pass
        else:
            for btn in __dfrobot_buttons.values():
                btn.check_state()
    except KeyboardInterrupt:
        Button._pin.irq(handler=None)

def dfrobot_global_extio_timer_handler(_):
    global __extio_dfrobot_value
    k10_i2c.writeto(0x20, bytearray([0x00]))
    __extio_dfrobot_value = k10_i2c.readfrom(0x20, 2)
    dfrobot_global_irq_handler_timer()

class PinMode(object):
    IN = 1
    OUT = 2
    PWM = 3
    ANALOG = 4
    OUT_DRAIN = 5

class extIO(object):
    """
    引脚拓展模块控制类

    :param i2c: I2C实例对象,默认i2c=i2c.
    输入端口寄存器
    地址：0x00和0x01
    功能：读取16个IO引脚的输入电平
    0x00对应P00-P07，0x01对应P10-P17

    输出端口寄存器
    地址：0x02和0x03
    功能：控制16个IO引脚的输出电平
    0x02对应P00-P07，0x03对应P10-P17

    极性反转寄存器
    地址：0x04，0x05
    功能：反转输入信号的逻辑电平
    0x04对应P00-P7，0x05对应P10-P17
    暂不使用

    配置寄存器
    地址：0x06和0x07
    功能：配置引脚为输入或输出
    0x06对应P00-P07，0x07对应P10-P17
    设置为1时为输入，为0时为输出
    """
    def __init__(self, pin, mode=PinMode.OUT):
        self._i2c = k10_i2c
        self._addr = 0x20
        self._mode = mode
        self._pin = pin
        _real_pin = 0
        if pin >= 60:
            self._i2c.writeto(self._addr,bytearray([0x07]))
            _real_pin = pin -60
        else:
            self._i2c.writeto(self._addr,bytearray([0x06]))
            _real_pin = pin - 50
        _mode_old = self._i2c.readfrom(self._addr, 1)[0]
        _mode_new = 0
        if self._mode == PinMode.IN:
            _mode_new = _mode_old | (1 << _real_pin)
        elif self._mode == PinMode.OUT:
            _mode_new = _mode_old & ~(1 << _real_pin)
        if pin >= 60:
            self._i2c.writeto(self._addr,bytearray([0x07, _mode_new]))
        else:
            self._i2c.writeto(self._addr,bytearray([0x06, _mode_new]))
    def value(self,value=None):
        if value == None:
            return self.readIO()
        else:
            return self.writeIO(value)
    def readIO(self):
        #因为扩展IO有A、B按键、需要定时读取IO状态，所以这里直接获取全局buf即可
        _real_pin = 0
        dat = 0
        if self._pin >= 60:
            _real_pin = self._pin -60
            dat = __extio_dfrobot_value[1]
        else:
            _real_pin = self._pin - 50
            dat = __extio_dfrobot_value[0]
        return (dat >> _real_pin) & 0x01
    
    def writeIO(self,value):
        _real_pin = 0
        if self._pin >= 60:
            _real_pin = self._pin - 60
            _reg = bytearray([0x03])
        else:
            _real_pin = self._pin - 50
            _reg = bytearray([0x02])
        self._i2c.writeto(self._addr, _reg)
        _status_old = self._i2c.readfrom(self._addr, 1)[0]
        _status_new = 0
        if value == 1:
            _status_new = _status_old | (1 << _real_pin)
        elif value == 0:
            _status_new = _status_old & ~(1 << _real_pin)
        self._i2c.writeto(self._addr,bytearray([_reg[0], _status_new]))

class k10_pin(object):
    def __init__(self, pin_num, mode=PinMode.IN, pull=None):
        self._num = pin_num
        if mode not in [PinMode.IN, PinMode.OUT, PinMode.PWM, PinMode.ANALOG, PinMode.OUT_DRAIN]:
            raise ValueError('mode must be IN, OUT, PWM, ANALOG or OUT_DRAIN')
        try:
            self.id = pins_remap_k10[pin_num]
            if self.id == -1:
                raise ValueError('P%d is not defined in K10' % pin_num)
        except IndexError:
            raise ValueError("Out of Pin range")
        if self.id >= 50:
            # IO扩展芯片
            if mode == PinMode.PWM:
                raise ValueError('PWM not supported on P%d' % pin_num)
            elif mode == PinMode.ANALOG:
                raise ValueError('ANALOG not supported on P%d' % pin_num)
            elif mode == PinMode.OUT_DRAIN:
                raise ValueError('OUT_DRAIN not supported on P%d' % pin_num)
            self._pin = extIO(self.id, mode=mode)
        else:
            # 原生esp32S3引脚
            if mode == PinMode.IN:
                self._pin = Pin(self.id, mode=Pin.IN, pull=Pin.PULL_UP)
            elif mode == PinMode.OUT:
                self._pin = Pin(self.id, mode=Pin.OUT, pull=Pin.PULL_UP)
            elif mode == PinMode.PWM:
                self.pwm = PWM(Pin(self.id), duty=0)
            elif mode == PinMode.ANALOG:
                self.adc = ADC(Pin(self.id))
                self.adc.atten(ADC.ATTN_11DB)
        self._mode = mode

    def irq(self, handler=None, trigger=Pin.IRQ_RISING):
        if self.id >= 50:
            raise ValueError('IRQ not supported on P%d' % self._num)
        if not self._mode == PinMode.IN:
            raise ValueError('P%d is not in IN mode' % self._num)
        return self._pin.irq(handler, trigger)
    
    def read_digital(self):
        if not self._mode == PinMode.IN:
            raise ValueError('P%d is not in IN mode' % self._num)
        return self._pin.value()
    
    def write_digital(self, value):
        if not self._mode == PinMode.OUT:
            raise ValueError('P%d is not in OUT mode' % self._num)
        self._pin.value(value)
    
    def read_analog(self):
        if self.id >= 50:
            raise ValueError('ANALOG not supported on P%d' % self._num)
        if not self._mode == PinMode.ANALOG:
            raise ValueError('P%d is not in ANALOG mode' % self._num)
        return self.adc.read()
    
    def write_analog(self, duty=0, freq=1000):
        if self.id >= 50:
            raise ValueError('PWM not supported on P%d' % self._num)
        if not self._mode == PinMode.PWM:
            raise ValueError('P%d is not in PWM mode' % self._num)
        self.pwm.duty(duty)
        self.pwm.freq(freq)

class pin(object):
    def __init__(self, pin_num, mode = PinMode.IN, pull=None):
        self.pin_num = pin_num
        self.mode = mode
        self.pull = pull
        self._pin = k10_pin(self.pin_num, self.mode, self.pull)

    def read_digital(self):
        self._pin = k10_pin(self.pin_num, PinMode.IN)
        return self._pin.read_digital()
    
    def write_digital(self, value):
        self._pin = k10_pin(self.pin_num, PinMode.OUT, Pin.PULL_UP)
        self._pin.write_digital(value)

    def read_analog(self):
        self._pin = k10_pin(self.pin_num, PinMode.ANALOG)
        return self._pin.read_analog()
    
    def write_analog(self, value=0, freq=5000):
        self._pin = k10_pin(self.pin_num, PinMode.PWM)
        self._pin.write_analog(duty=value, freq=freq)

    def irq(self, handler=None, trigger=Pin.IRQ_FALLING):
        self._pin = k10_pin(self.pin_num, PinMode.IN)
        self._pin.irq(handler, trigger)

class Button(object):
    def __init__(self, pin_num, reverse=False):
        '''
        :param pin_num: 按键引脚编号
        :param reverse: 是否反转按键逻辑电平
        '''
        self._reverse = reverse
        (self._press_level, self._release_level) = (0, 1) if not self._reverse else (1, 0)
        self._id = pins_remap_k10[pin_num]
        self._pin = None
        self._last_value = None
        #检查是否已经存在绑定到同一引脚的按钮
        if self._id in __dfrobot_buttons:
            #覆盖已有的按钮回调
            __dfrobot_buttons[self._id] = self
        else:
            #添加到按钮字典中
            __dfrobot_buttons[self._id] = self

        if self._id >= 50:
            self._pin = extIO(self._id, mode=PinMode.IN)
        else:
            self._pin = Pin(self._id, mode=Pin.IN, pull=Pin.PULL_UP)
        
        self.event_pressed = None
        self.event_released = None
        self._pressed_count = 0
        self._was_pressed = False

        #初始化按钮状态
        try:
            self._last_value = self._pin.value() if self._pin is not None else None
        except Exception as e:
            # 初始化读取失败时，保持为 None，后续检查会跳过
            self._last_value = None
        #配置中断引脚
        if self._pin is not None:
            if self._id >= 50:
                #IO扩展芯片
                pass
            else:
                #原生IO口
                try:
                    self._pin.irq(trigger=Pin.IRQ_FALLING, handler = self._irq_handler)
                except Exception as e:
                    pass
    def _irq_handler(self, pin):
        if self._pin is None:
            return
        try:
            _irq_falling = True if pin.value() == self._press_level else False
            if self._pin.value() == (self._press_level if _irq_falling else self._release_level):
                if _irq_falling:
                    if self.event_pressed is not None:
                        schedule(self.event_pressed, self._pin)
                    self._was_pressed = True
                    if(self._pressed_count < 100):
                        self._pressed_count += 1
                else:
                    if self.event_released is not None:
                        schedule(self.event_released, self._pin)
        except Exception as e:
            pass
    def check_state(self):
        if self._pin is None:
            return
        try:
            _current_value = self._pin.value()
        except Exception as e:
            return
        #按下事件
        if _current_value == self._press_level and self._last_value != self._press_level:
            if self.event_pressed is not None:
                try:
                    schedule(self.event_pressed, None)
                except:
                    pass
            self._was_pressed = True
            if(self._pressed_count < 100):
                self._pressed_count += 1
        #释放事件
        elif _current_value == self._release_level and self._last_value != self._release_level:
            if self.event_released is not None:
                try:
                    schedule(self.event_released, None)
                except:
                    pass
        self._last_value = _current_value

    def is_pressed(self):
        if self._pin is None:
            return False
        try:
            if self._pin.value() == self._press_level:
                return True
            else:
                return False
        except Exception:
            return True
        
    def was_pressed(self):
        #返回按键是否按下过,并清除按键按下状态
        if self._was_pressed:
            self._was_pressed = False
            return True
        else:
            return False
        
    def get_presses(self):
        #返回按键按下次数，并清除按键按下次数
        _count = self._pressed_count
        self._pressed_count = 0
        return _count
    
    def value(self):
        #返回按键电平值
        return self._pin.value()

    def status(self):
        #返回按键状态,按下返回1，未按下返回0
        _val = self._pin.value()
        if _val == 0:
            return 1
        else:
            return 0
    
    def irq(self, *args, **kwargs):
        if self._id >= 50:
            pass
        else:
            self._pin.irq(*args, **kwargs)

'''待优化'''        
class button(object):
    a = 'a'
    b = 'b'
    def __init__(self, type = 'a'):
        self._pin = None
        if type == 'a':
            self._pin = 5
        elif type == 'b':
            self._pin = 11
        else:
            self._pin = type
        self.func_event_change = None
        self.func_event_released = None
        self.button = Button(self._pin)

    def func(self, _):
        self.func_event_change()

    def func_released(self, _):
        self.func_event_released()

    @property
    def event_pressed(self):
        return self.func_event_change
    
    @event_pressed.setter
    def event_pressed(self, new_event_change):
        if new_event_change != self.func_event_change:
            self.func_event_change = new_event_change
            self.button.event_pressed = self.func

    @property
    def event_released(self):
        return self.func_event_released
    
    @event_released.setter
    def event_released(self, new_event_released):
        if new_event_released != self.func_event_released:
            self.func_event_released = new_event_released
            self.button.event_released = self.func_released
    def status(self):
        return self.button.status()


class AHT20(object):
    ## Default I2C address of AHT20 sensor 
    AHT20_DEF_I2C_ADDR           = 0x38
    ## Init command
    CMD_INIT                     = 0xBE  
    ## The first parameter of init command: 0x08
    CMD_INIT_PARAMS_1ST          = 0x08  
    ## The second parameter of init command: 0x00
    CMD_INIT_PARAMS_2ND          = 0x00  
    ## Waiting time for init completion: 0.01s
    CMD_INIT_TIME                = 0.01    
    ## Trigger measurement command
    CMD_MEASUREMENT              = 0xAC  
    ## The first parameter of trigger measurement command: 0x33
    CMD_MEASUREMENT_PARAMS_1ST   = 0x33  
    ## The second parameter of trigger measurement command: 0x00
    CMD_MEASUREMENT_PARAMS_2ND   = 0x00  
    ## Measurement command completion time：0.08s
    CMD_MEASUREMENT_TIME         = 0.08   
    ## Return data length when the measurement command is without CRC check.
    CMD_MEASUREMENT_DATA_LEN     = 6     
    ## Return data length when the measurement command is with CRC check.
    CMD_MEASUREMENT_DATA_CRC_LEN = 7     
    ## Soft reset command
    CMD_SOFT_RESET               = 0xBA  
    ## Soft reset time: 0.02s
    CMD_SOFT_RESET_TIME          = 0.02   
    ## Get status word command
    CMD_STATUS                   = 0x71

    _humidity = 0.0
    _temperature = 0.0

    def __init__(self):
        self._addr = self.AHT20_DEF_I2C_ADDR
        self._value_buffer = bytearray(1)
        self._i2c = k10_i2c
        self._measurement_crc_en = True
        self._measurement_recv_len = self.CMD_MEASUREMENT_DATA_CRC_LEN
        self.reset()
        #self.init()
    def init(self):
      #解决新版硬件异常问题
        if self._ready():
            print("true 0")
        else:
            print("false 0")
        self._write_command_args(self.CMD_INIT, self.CMD_INIT_PARAMS_1ST, self.CMD_INIT_PARAMS_2ND)
        time.sleep(self.CMD_INIT_TIME)
        if self._ready():
            print("true 1")
        else:
            print("false 1")

    def reset(self):
      '''!
        @brief   Sensor soft reset, restore the sensor to the initial status
        @return  NONE
      '''
      self._write_command(self.CMD_SOFT_RESET)
      time.sleep(self.CMD_SOFT_RESET_TIME)

    def _write_command(self, cmd):
      self._value_buffer[0] = cmd
      self._i2c.writeto(self._addr, self._value_buffer)
      time.sleep(self.CMD_SOFT_RESET_TIME)

    def _write_command_args(self, cmd, args1, args2):
      #
      l = bytearray(2)
      l[0] = args1
      l[1] = args2
      self._write_bytes(cmd, l)

    def _read_bytes(self, reg, size):
        rslt = self._i2c.readfrom_mem(self._addr, reg, size)
        return rslt

    
    def _write_bytes(self, reg, buf):
        self._i2c.writeto_mem(self._addr, reg, buf)
        return len(buf)
    def _check_crc8(self, crc8, data):
      # CRC initial value: 0xFF
      # CRC8 check polynomial: CRC[7: 0] = X8 + X5 + X4 + 1  -  0x1 0011 0001 - 0x131
      crc = 0xFF
      pos = 0
      size = len(data)
      #print(data)
      while pos < size:
        i = 8
        #crc &= 0xFF
        crc ^= data[pos]
        while i > 0:
          if crc & 0x80:
            crc <<= 1
            crc ^= 0x31
          else:
            crc <<= 1
          i -= 1
        pos += 1
      crc &= 0xFF
      #print(crc)
      if crc8 == crc:
        return True
      return False
    
    def _ready(self):
      status = self._get_status_data()
      if status & 0x08:
        return True
      return False
    
    def _get_status_data(self):
      status = self._read_data(self.CMD_STATUS, 1)
      if len(status):
        return status[0]
      else:
        return 0
      
    def _read_data(self, cmd, len):
      return self._read_bytes(cmd, len)
    
    def start_measurement(self, crc_en=True):
      if self._ready() == False:
        return False
      self._measurement_crc_en = crc_en
      self._measurement_recv_len = self.CMD_MEASUREMENT_DATA_LEN
      if crc_en:
        self._measurement_recv_len = self.CMD_MEASUREMENT_DATA_CRC_LEN
      self._write_command_args(self.CMD_MEASUREMENT, self.CMD_MEASUREMENT_PARAMS_1ST, self.CMD_MEASUREMENT_PARAMS_2ND)
      return True

    def finish_measurement(self):
      l_data = self._i2c.readfrom(self._addr, self._measurement_recv_len)
      return self._parse_measurement_data(l_data, self._measurement_crc_en)

    def _parse_measurement_data(self, l_data, crc_en):
      if l_data[0] & 0x80:
        return False
      if crc_en and self._check_crc8(l_data[6], l_data[:6]) == False:
        return False
      temp = l_data[1]
      temp <<= 8
      temp |= l_data[2]
      temp <<= 4
      temp = temp | (l_data[3] >> 4)
      temp = (temp & 0xFFFFF) * 100.0
      self._humidity = temp / 0x100000
  
      temp = l_data[3] & 0x0F
      temp <<= 8
      temp |= l_data[4]
      temp <<= 8
      temp |= l_data[5]
      temp = (temp & 0xFFFFF) * 200.0
      self._temperature = temp / 0x100000 - 50
      return True

    def _start_measurement_ready(self, crc_en=False):
      if not self.start_measurement(crc_en):
        return False
      time.sleep(self.CMD_MEASUREMENT_TIME)
      return self.finish_measurement()
    
    def temperature(self):
        return round(self._temperature, 2)
    
    def humidity(self):
        return round(self._humidity, 2)
    
    def measure(self):
        return self._start_measurement_ready(crc_en = True)

class aht20(object):
    def __init__(self):
        self._aht20 = AHT20()
        time.sleep(1.5)
        self._aht20.measure()

    def measure(self):
        try:
            return self._aht20.measure()
        except Exception as e:
            return False

    def start_measurement(self):
        return self._aht20.start_measurement(crc_en=True)

    def finish_measurement(self):
        return self._aht20.finish_measurement()

    def measurement_time_ms(self):
        return int(self._aht20.CMD_MEASUREMENT_TIME * 1000)
    def read(self):
        return self._aht20.temperature(), self._aht20.humidity()
    
    def read_temp(self):
        return self._aht20.temperature()
    
    def read_temp_f(self):
        return round(self._aht20.temperature() * 1.8 + 32, 2)

    def read_humi(self):
        return self._aht20.humidity()      

'''
k10的环境光传感器类
'''
class Light(object):
    LTR303_DATA_CH1_0    = 0x88
    LTR303ALS_CTRL       = 0x80
    LTR303ALS_GAIN_MODE  = 0x01
    LTR303ALS_MEAS_RATE  = 0x85
    LTR303ALS_INTEG_RATE = 0x03
    def __init__(self):
        self._i2c = k10_i2c
        self._addr = 0x29
        try:
            self._begin()
        except:
            print("Light not detected")
    def _begin(self):
        self._writeReg(self.LTR303ALS_CTRL, self.LTR303ALS_GAIN_MODE)
        self._writeReg(self.LTR303ALS_MEAS_RATE, self.LTR303ALS_INTEG_RATE)

    def _writeReg(self, reg, value):
        self._i2c.writeto_mem(self._addr, reg, value.to_bytes(1, 'little'))

    def _read_bytes(self, reg, size):
        rslt = self._i2c.readfrom_mem(self._addr, reg, size)
        return rslt
    def read(self):
        _als = 0
        buf = self._read_bytes(self.LTR303_DATA_CH1_0,4)
        _als_ch1 = (buf[1] << 8) | buf[0]
        _als_ch0 = (buf[3] << 8) | buf[2]
        if(_als_ch1 + _als_ch0) != 0:
            _ratio = _als_ch1/(_als_ch1 + _als_ch0)
        else:
            _ratio = 0
        if _ratio < 0.45:
            _als = (1.7743 * _als_ch0 + 1.1059 * _als_ch1)
        elif _ratio < 0.64 and _ratio >= 0.45:
            _als = (4.2785*_als_ch0 - 1.9548*_als_ch1)
        elif _ratio<0.85 and _ratio>=0.64:
            _als = (0.5926*_als_ch0 + 0.1185*_als_ch1)
        else:
            _als = 0
        return round(_als, 2)

'''
k10的麦克风类
'''
class Es7243e(object):
    ES7243E_ADDR1 = 0X15
    ES7243E_ADDR2 = 0X11
    def __init__(self, i2c):
        self.i2c = i2c
        self.devices = self.i2c.scan()
        if self.devices:
            if self.ES7243E_ADDR1 in self.devices:
                self.ctrl_state(self.ES7243E_ADDR1,False)
                time.sleep(0.1)
                self.config(self.ES7243E_ADDR1)
                time.sleep(0.1)
                self.ctrl_state(self.ES7243E_ADDR1,True)
            elif self.ES7243E_ADDR2 in self.devices:
                self.ctrl_state(self.ES7243E_ADDR2,False)
                time.sleep(0.1)
                self.config(self.ES7243E_ADDR2)
                time.sleep(0.1)
                self.ctrl_state(self.ES7243E_ADDR2,True)
            else:
                print("mic init error")
                pass
    def write_cmd(self,addr, reg, cmd):
        send_buf = bytearray(2)
        send_buf[0] = reg
        send_buf[1] = cmd
        self.i2c.writeto(addr, send_buf)
    
    def ctrl_state(self, addr, state):
        if state:
            self.write_cmd(addr, 0xF9, 0x00)
            self.write_cmd(addr, 0xF9, 0x00)
            self.write_cmd(addr, 0x04, 0x01)
            self.write_cmd(addr, 0x17, 0x01)
            self.write_cmd(addr, 0x20, 0x10)
            self.write_cmd(addr, 0x21, 0x10)
            self.write_cmd(addr, 0x00, 0x80)
            self.write_cmd(addr, 0x01, 0x3A)
            self.write_cmd(addr, 0x16, 0x3F)
            self.write_cmd(addr, 0x16, 0x00)
        else:
            self.write_cmd(addr, 0x04, 0x02)
            self.write_cmd(addr, 0x04, 0x01)
            self.write_cmd(addr, 0xF7, 0x30)
            self.write_cmd(addr, 0xF9, 0x01)
            self.write_cmd(addr, 0x16, 0xFF)
            self.write_cmd(addr, 0x17, 0x00)
            self.write_cmd(addr, 0x01, 0x38)
            self.write_cmd(addr, 0x20, 0x00)
            self.write_cmd(addr, 0x21, 0x00)
            self.write_cmd(addr, 0x00, 0x00)
            self.write_cmd(addr, 0x00, 0x1E)
            self.write_cmd(addr, 0x01, 0x30)
            self.write_cmd(addr, 0x01, 0x00)
    
    def config(self,addr):
        self.write_cmd(addr, 0x01, 0x3A)
        self.write_cmd(addr, 0x00, 0x80)
        self.write_cmd(addr, 0xF9, 0x00)
        self.write_cmd(addr, 0x04, 0x02)
        self.write_cmd(addr, 0x04, 0x01)
        self.write_cmd(addr, 0xF9, 0x01)
        self.write_cmd(addr, 0x00, 0x1E)
        self.write_cmd(addr, 0x01, 0x00)
        
        self.write_cmd(addr, 0x02, 0x00)
        self.write_cmd(addr, 0x03, 0x20)
        self.write_cmd(addr, 0x04, 0x03)
        self.write_cmd(addr, 0x0D, 0x00)
        self.write_cmd(addr, 0x05, 0x00)
        self.write_cmd(addr, 0x06, 0x03)
        self.write_cmd(addr, 0x07, 0x00)
        self.write_cmd(addr, 0x08, 0xFF)

        self.write_cmd(addr, 0x09, 0xCA)
        self.write_cmd(addr, 0x0A, 0x85)
        self.write_cmd(addr, 0x0B, 0x2C)
        self.write_cmd(addr, 0x0E, 0xff)
        self.write_cmd(addr, 0x0F, 0x80)
        self.write_cmd(addr, 0x14, 0x0C)
        self.write_cmd(addr, 0x15, 0x0C)
        self.write_cmd(addr, 0x17, 0x02)
        self.write_cmd(addr, 0x18, 0x26)
        self.write_cmd(addr, 0x19, 0x77)
        self.write_cmd(addr, 0x1A, 0xF4)
        self.write_cmd(addr, 0x1B, 0x66)
        self.write_cmd(addr, 0x1C, 0x44)
        self.write_cmd(addr, 0x1E, 0x00)
        self.write_cmd(addr, 0x1F, 0x0C)
        self.write_cmd(addr, 0x20, 0x1A)
        self.write_cmd(addr, 0x21, 0x1A)
        
        self.write_cmd(addr, 0x00, 0x80)
        self.write_cmd(addr, 0x01, 0x3A)
        self.write_cmd(addr, 0x16, 0x3F)
        self.write_cmd(addr, 0x16, 0x00)


_sd_card_mounted = False
_sd_card_obj = None
_sd_working_freq = 10000000

def smart_sd_mount(verbose=False):
    """智能SD卡挂载，避免重复初始化 SPI/SDCard。"""
    global _sd_card_mounted, _sd_card_obj, _sd_working_freq
    import uos
    from machine import SDCard
    import vfs
    import time
    
    # 优先使用缓存状态，避免重复初始化底层 SPI 总线
    if _sd_card_mounted:
        try:
            uos.statvfs("/sd")
            uos.listdir("/sd")
            if verbose:
                print("[sd] already mounted (cache)")
            return True
        except Exception:
            _sd_card_mounted = False
            _sd_card_obj = None

    # 检查是否已挂载（外部已挂载但状态未缓存）
    try:
        uos.statvfs("/sd")
        uos.listdir("/sd")
        _sd_card_mounted = True
        if verbose:
            print("[sd] already mounted")
        return True
    except:
        pass
    
    if verbose:
        print("[sd] start mount")
    
    # 尝试之前成功过的频率（如果有的话）
    working_frequencies = [_sd_working_freq, 10000000, 5000000, 1000000, 20000000]
    
    for freq in working_frequencies:
        try:
            if verbose:
                print("[sd] try freq={}".format(freq))
            
            # 清理所有挂载点
            for mount_point in ["/sd", "/sd0", "/sd1", "/sd2"]:
                try:
                    uos.umount(mount_point)
                except:
                    pass
            
            time.sleep(0.3)
            
            # 创建SD卡对象
            if verbose:
                print("[sd] SDCard init...")
            _sd_card_obj = SDCard(slot=2, miso=41, mosi=42, sck=44, cs=40, freq=freq)
            if verbose:
                print("[sd] vfs mount...")
            vfs.mount(_sd_card_obj, "/sd")
            
            # 等待挂载完成
            time.sleep(0.3)
            
            # 验证挂载
            uos.statvfs("/sd")
            uos.listdir("/sd")
            _sd_card_mounted = True
            _sd_working_freq = freq
            if verbose:
                print("[sd] ok freq={}".format(freq))
            return True
            
        except Exception as e:
            if verbose:
                print("[sd] fail freq={}: {}".format(freq, e))
            _sd_card_mounted = False
            try:
                if _sd_card_obj:
                    _sd_card_obj.deinit()
            except:
                pass
            _sd_card_obj = None
            continue
    
    if verbose:
        print("[sd] all attempts failed")
    return False    
class Mic(object):
    def __init__(self,bits=16,sample_rate=16000,channels=1):
        self.mic = Es7243e(k10_i2c)
        self.i2s = I2S(0,sck = 0, ws = 38, sd = 39,mode=I2S.RX, bits=bits, 
                       format=I2S.MONO if channels == 1 else I2S.STEREO, rate=sample_rate, ibuf=20000)
        self.i2s.deinit()
        self.bits = bits
        self.sample_rate = sample_rate
        self.channels = channels
        self.time = time

    def reinit(self,bits=16,sample_rate=16000,channels=1):
        self.i2s = I2S(0,sck = 0, ws = 38, sd = 39,mode=I2S.RX, bits=bits, 
                       format=I2S.MONO if channels == 1 else I2S.STEREO, rate=sample_rate, ibuf=20000)
    def deinit(self):
        print("mic deinit\n")
        if self.i2s:
            self.i2s.deinit()
            self.i2s = None

    def mount_sd_card(self):
        """使用您原始验证的挂载方式挂载SD卡"""
        import uos
        from machine import SDCard
        import vfs
        import time
        
        try:
            # 先检查是否已挂载
            uos.statvfs("/sd")
            print("✓ SD卡已挂载")
            
            # 额外检查目录访问
            try:
                uos.listdir("/sd")
                print("✓ SD卡目录可访问")
                return True
            except Exception as e:
                print(f"✗ SD卡目录访问失败: {e}")
                print("尝试重新挂载...")
                # 如果目录访问失败，强制重新挂载
                return self.force_remount_sd()
                
        except OSError:
            print("SD卡未挂载，开始挂载...")
            return self.force_remount_sd()

    def force_remount_sd(self):
        """强制重新挂载SD卡"""
        import uos
        from machine import SDCard
        import vfs
        import time
        
        print("=== 强制重新挂载SD卡 ===")
        
        # 1. 强制卸载所有可能的挂载点
        mount_points = ["/sd", "/sd0", "/sd1", "/sd2"]
        for mount_point in mount_points:
            try:
                uos.umount(mount_point)
                print(f"✓ 卸载 {mount_point} 成功")
            except:
                pass
        
        # 2. 等待一下，确保卸载完成
        time.sleep(0.3)
        
        # 3. 尝试多种挂载配置
        mount_configs = [
            {"slot": 2, "miso": 41, "mosi": 42, "sck": 44, "cs": 40, "freq": 1000000},
            {"slot": 2, "miso": 41, "mosi": 42, "sck": 44, "cs": 40, "freq": 20000000},
            {"slot": 2, "miso": 41, "mosi": 42, "sck": 44, "cs": 40, "freq": 10000000},
            {"slot": 2, "miso": 41, "mosi": 42, "sck": 44, "cs": 40, "freq": 5000000},
        ]
        
        for i, config in enumerate(mount_configs):
            print(f"尝试配置 {i+1}: {config}")
            try:
                # 创建SD卡对象
                sd = SDCard(**config)
                vfs.mount(sd, "/sd")
                
                # 等待挂载完成
                time.sleep(0.2)
                
                # 严格验证挂载
                uos.statvfs("/sd")
                uos.listdir("/sd")  # 确保目录可访问
                print(f"✓ 配置 {i+1} 挂载成功")
                return True
                
            except Exception as e:
                print(f"✗ 配置 {i+1} 失败: {e}")
                try:
                    sd.deinit()
                except:
                    pass
                continue
        
        print("✗ 所有配置都失败")
        return False

    def fix_sd_card_state(self):
        """修复SD卡ESP_ERR_INVALID_STATE错误，带自动重试"""
        import uos
        from machine import SDCard
        import vfs
        import time
        
        print("=== 修复SD卡状态错误（带重试） ===")
        
        # 1. 强制卸载所有挂载点
        mount_points = ["/sd", "/sd0", "/sd1", "/sd2"]
        for mount_point in mount_points:
            try:
                uos.umount(mount_point)
                print(f"✓ 卸载 {mount_point}")
            except:
                pass
        
        # 2. 等待硬件状态重置
        time.sleep(1.0)
        
        # 3. 尝试多种频率配置，带重试机制
        frequencies = [1000000, 5000000, 10000000, 20000000]
        
        for attempt in range(3):  # 最多重试3次
            print(f"尝试第 {attempt + 1} 次修复...")
            
            for freq in frequencies:
                try:
                    print(f"  尝试频率: {freq} Hz")
                    
                    # 每次尝试前都重新卸载
                    for mount_point in mount_points:
                        try:
                            uos.umount(mount_point)
                        except:
                            pass
                    
                    time.sleep(0.5)  # 等待卸载完成
                    
                    # 创建SD卡对象
                    sd = SDCard(slot=2, miso=41, mosi=42, sck=44, cs=40, freq=freq)
                    vfs.mount(sd, "/sd")
                    
                    # 等待挂载完成
                    time.sleep(0.3)
                    
                    # 验证挂载
                    uos.statvfs("/sd")
                    uos.listdir("/sd")
                    print(f"✓ SD卡状态修复成功 (频率: {freq} Hz, 尝试: {attempt + 1})")
                    return True
                    
                except Exception as e:
                    print(f"  ✗ 频率 {freq} Hz 失败: {e}")
                    try:
                        sd.deinit()
                    except:
                        pass
                    continue
            
            # 如果所有频率都失败，等待更长时间再重试
            if attempt < 2:
                print(f"第 {attempt + 1} 次尝试失败，等待更长时间...")
                time.sleep(2.0)
        
        print("✗ 所有尝试都失败")
        return False

    

    def write_wav_header(self, file, num_samples):
        # 计算文件大小
        byte_rate = self.sample_rate * self.channels * self.bits // 8
        block_align = self.channels * self.bits // 8
        data_size = num_samples * block_align
        file_size = data_size + 36
        
        # 写入 WAV 文件头
        file.write(b'RIFF')
        file.write(file_size.to_bytes(4, 'little'))
        file.write(b'WAVE')
        file.write(b'fmt ')  # 子块ID
        file.write((16).to_bytes(4, 'little'))  # 子块大小
        file.write((1).to_bytes(2, 'little'))   # 音频格式（1是PCM）
        file.write(self.channels.to_bytes(2, 'little'))
        file.write(self.sample_rate.to_bytes(4, 'little'))
        file.write(byte_rate.to_bytes(4, 'little'))
        file.write(block_align.to_bytes(2, 'little'))
        file.write(self.bits.to_bytes(2, 'little'))
        file.write(b'data')
        file.write(data_size.to_bytes(4, 'little'))

    def recode_to_wav(self,path,time):
        _k10_prepare_sd(path)
        self.reinit(bits = self.bits, sample_rate = self.sample_rate, channels=self.channels)
        #创建录音缓存区
        buffer_size = 1024
        audio_buf = bytearray(buffer_size)

        try:
            #print(f"尝试创建文件: {path}")
            #打开WAV文件
            with open(path, 'wb') as wav_file:
                #暂时写入WAV文件头，后续更新数据大小
                self.write_wav_header(wav_file,num_samples=0)

                #开始录音
                num_samples = 0
                start_time = self.time.time()
                while self.time.time() - start_time < time:
                    #从I2S中读取数据
                    self.i2s.readinto(audio_buf)
                    wav_file.write(audio_buf)
                    num_samples += len(audio_buf) // (self.bits // 8)
                #更新文件头中的实际数据大小
                wav_file.seek(0)
                self.write_wav_header(wav_file, num_samples)
            self.i2s.deinit()
        except Exception as e:
            self.i2s.deinit()
            print(f"录音失败: {e}")
            raise
    def recode_sys(self, name="",time=10):
        full_path = _k10_abs_path(name)
        _k10_ensure_exists(_k10_parent_dir(full_path), "directory")
        self.recode_to_wav(path=full_path, time=time)

    def recode_tf(self, name="",time=10):
        if not name.endswith('.wav'):
            name += '.wav'
        full_path = _k10_tf_path(name)
        self.recode_to_wav(path=full_path, time=time)
'''
def ensure_sd_mounted():
    """确保 SD 卡已挂载，如果未挂载则尝试挂载"""
    import uos
    from machine import SDCard
    import vfs
    
    try:
        # 检查是否已挂载
        uos.statvfs("/sd")
        print("SD 卡已挂载")
        return True
    except OSError:
        print("SD 卡未挂载，尝试挂载...")
        try:
            # 尝试挂载 SD 卡
            sd = SDCard(slot=2, miso=41, mosi=42, sck=44, cs=40, freq=1000000)
            vfs.mount(sd, "/sd")
            print("SD 卡挂载成功")
            return True
        except Exception as e:
            print(f"SD 卡挂载失败: {e}")
            return False

# 全局变量跟踪 SD 卡状态
_sd_card_initialized = False
_sd_card_object = None

def safe_sd_mount():
    """安全的 SD 卡挂载，避免重复初始化"""
    global _sd_card_initialized, _sd_card_object
    import uos
    from machine import SDCard
    import vfs
    
    # 如果已经初始化，直接返回
    if _sd_card_initialized:
        try:
            uos.statvfs("/sd")
            return True
        except OSError:
            # 如果检查失败，重置状态
            _sd_card_initialized = False
            _sd_card_object = None
    
    try:
        # 检查是否已挂载
        uos.statvfs("/sd")
        print("SD 卡已挂载")
        _sd_card_initialized = True
        return True
    except OSError:
        print("SD 卡未挂载，尝试挂载...")
        try:
            # 先尝试卸载旧的挂载
            try:
                uos.umount("/sd")
            except:
                pass
            
            # 创建新的 SD 卡对象
            _sd_card_object = SDCard(slot=2, miso=41, mosi=42, sck=44, cs=40, freq=1000000)
            vfs.mount(_sd_card_object, "/sd")
            
            # 验证挂载
            uos.statvfs("/sd")
            _sd_card_initialized = True
            print("SD 卡挂载成功")
            return True
        except Exception as e:
            print(f"SD 卡挂载失败: {e}")
            _sd_card_initialized = False
            _sd_card_object = None
            return False

def safe_sd_unmount():
    """安全的 SD 卡卸载"""
    global _sd_card_initialized, _sd_card_object
    import vfs
    
    if _sd_card_initialized:
        try:
            vfs.umount("/sd")
            if _sd_card_object:
                _sd_card_object.deinit()
            print("SD 卡已卸载")
        except Exception as e:
            print(f"SD 卡卸载失败: {e}")
        finally:
            _sd_card_initialized = False
            _sd_card_object = None

'''



'''
K10扬声器类
'''
class Speaker(object):
    def __init__(self):

        self.i2s = I2S(1,sck = 0,ws=38, sd= 45, mode=I2S.TX, bits=32, format=I2S.MONO, rate=16000, ibuf=20000)
        self.i2s.deinit()
        self._i2c = k10_i2c

        self.buzzMelody = 2
        self.playTone = 2
        self.freqTable = [ 31, 33, 35, 37, 39, 41, 44, 46, 49, 52, 55, 58, 62, 65, 69, 73, 78, 82, 87, 92, 98, 104, 110, 
                          117, 123, 131, 139, 147, 156, 165, 175, 185, 196, 208, 220, 233, 247, 262, 277, 294, 311, 330, 349, 370, 392, 
                          415, 440, 466, 494, 523, 554, 587, 622, 659, 698, 740, 784, 831, 880, 932, 988, 1047, 1109, 1175, 1245, 1319, 
                          1397, 1480, 1568, 1661, 1760, 1865, 1976, 2093, 2217, 2349, 2489, 2637, 2794, 2960, 3136, 3322, 3520, 3729, 3951, 4186]
        self.currentDuration = 4  # Default duration (Crotchet)
        self.currentOctave = 4    # Middle octave
        self.beatsPerMinute = 15  # Default BPM
        self.TWO_PI = 6.283185307179586476925286766559
        self._play_stop = False
        self._play_path = None
        self.music_notes={"DADADADUM":"r4:2|g|g|g|eb:8|r:2|f|f|f|d:8|",
                          "ENTERTAINER":"d4:1|d#|e|c5:2|e4:1|c5:2|e4:1|c5:3|c:1|d|d#|e|c|d|e:2|b4:1|d5:2|c:4|",
                          "PRELUDE":"c4:1|e|g|c5|e|g4|c5|e|c4|e|g|c5|e|g4|c5|e|c4|d|g|d5|f|g4|d5|f|c4|d|g|d5|f|g4|d5|f|b3|d4|g|d5|f|g4|d5|f|b3|d4|g|d5|f|g4|d5|f|c4|e|g|c5|e|g4|c5|e|c4|e|g|c5|e|g4|c5|e|",
                          "ODE":"e4|e|f|g|g|f|e|d|c|c|d|e|e:6|d:2|d:8|e:4|e|f|g|g|f|e|d|c|c|d|e|d:6|c:2|c:8|",
                          "NYAN":"f#5:2|g#|c#:1|d#:2|b4:1|d5:1|c#|b4:2|b|c#5|d|d:1|c#|b4:1|c#5:1|d#|f#|g#|d#|f#|c#|d|b4|c#5|b4|d#5:2|f#|g#:1|d#|f#|c#|d#|b4|d5|d#|d|c#|b4|c#5|d:2|b4:1|c#5|d#|f#|c#|d|c#|b4|c#5:2|b4|c#5|b4|f#:1|g#|b:2|f#:1|g#|b|c#5|d#|b4|e5|d#|e|f#|b4:2|b|f#:1|g#|b|f#|e5|d#|c#|b4|f#|d#|e|f#|b:2|f#:1|g#|b:2|f#:1|g#|b|b|c#5|d#|b4|f#|g#|f#|b:2|b:1|a#|b|f#|g#|b|e5|d#|e|f#|b4:2|c#5|",
                          "RINGTONE":"c4:1|d|e:2|g|d:1|e|f:2|a|e:1|f|g:2|b|c5:4|",
                          "FUNK":"c2:2|c|d#|c:1|f:2|c:1|f:2|f#|g|c|c|g|c:1|f#:2|c:1|f#:2|f|d#|",
                          "BIRTHDAY":"c4:3|c:1|d:4|c:4|f|e:8|c:3|c:1|d:4|c:4|g|f:8|c:3|c:1|c5:4|a4|f|e|d|a#:3|a#:1|a:4|f|g|f:8|",
                          "WEDDING":"c4:4|f:3|f:1|f:8|c:4|g:3|e:1|f:8|c:4|f:3|a:1|c5:4|a4:3|f:1|f:4|e:3|f:1|g:8|",
                          "FUNERAL":"c3:4|c:3|c:1|c:4|d#:3|d:1|d:3|c:1|c:3|b2:1|c3:4|",
                          "PUNCHLINE":"c4:3|g3:1|f#|g|g#:3|g|r|b|c4|",
                          "BADDY":"c3:3|r|d:2|d#|r|c|r|f#:8|",
                          "CHASE":"a4:1|b|c5|b4|a:2|r|a:1|b|c5|b4|a:2|r|a:2|e5|d#|e|f|e|d#|e|b4:1|c5|d|c|b4:2|r|b:1|c5|d|c|b4:2|r|b:2|e5|d#|e|f|e|d#|e|",
                          "BA_DING":"b5:1|e6:3|",
                          "JUMP_UP":"c5:1|d|e|f|g|",
                          "JUMP_DOWN":"g5:1|f|e|d|c|",
                          "POWER_UP":"g4:1|c5|e|g:2|e:1|g:3|",
                          "POWER_DOWN":"g5:1|d#|c|g4:2|b:1|c5:3|"}
        

    def __del__(self):
        print("Speaker deleted\n")
        if self.i2s:
            self.i2s.deinit()
            self.i2s = None
        try:
            self._i2c.writeto_mem(0x20,0x2A,bytearray([0x00]))
        except:
            pass

    def deinit(self):
        print("Speaker deinit\n")
        if self.i2s:
            self.i2s.deinit()
            self.i2s = None
        try:
            self._i2c.writeto_mem(0x20,0x2A,bytearray([0x00]))
        except:
            pass
        
    def reinit(self,bits=16,sample_rate=16000,channels=1):
        self.i2s = I2S(1,sck = 0, ws = 38, sd = 45,mode=I2S.TX, bits=bits, 
                       format=I2S.MONO if channels == 1 else I2S.STEREO, rate=sample_rate, ibuf=20000)

    def parse_wav_header(self, wav_file):
        # 解析 WAV 文件头部
        wav_file.seek(0)
        riff = wav_file.read(4)
        if riff != b'RIFF':
            raise ValueError("Not a valid WAV file")

        wav_file.seek(22)
        num_channels = int.from_bytes(wav_file.read(2), 'little')
        sample_rate = int.from_bytes(wav_file.read(4), 'little')

        wav_file.seek(34)
        bits_per_sample = int.from_bytes(wav_file.read(2), 'little')

        return sample_rate, bits_per_sample, num_channels
    
    def play_tone(self,freq, beat):
        buf = bytearray(4)
        for i in range(beat):
            sample = int(32767.0 * math.sin(i * 2 * math.pi  * freq / 8000))
            struct.pack_into('<hh', buf, 0, sample, sample)  # 打包左右声道
            self.i2s.write(buf)

    def play_tone_music(self,tone_music: str):
        name = tone_music.upper()  # 确保输入大写
        if name in self.music_notes:
            music_sequence = self.music_notes[name]
            for note in music_sequence.split("|"):
                if note:  # 跳过空字符串
                    self.play_next_note(note)  # 调用实际播放方法
                    
        else:
            print(f"Error: {name} not found in music_data")
            pass

    def play_next_note(self, tone: str):
        curr_note = tone
        current_duration = self.currentDuration
        current_octave = self.currentOctave
        is_rest = False
        parsing_octave = True
        note = 0
        beat_pos = 0

        for pos, note_char in enumerate(curr_note):
            if note_char in ['c', 'C']:
                note = 1
            elif note_char in ['d', 'D']:
                note = 3
            elif note_char in ['e', 'E']:
                note = 5
            elif note_char in ['f', 'F']:
                note = 6
            elif note_char in ['g', 'G']:
                note = 8
            elif note_char in ['a', 'A']:
                note = 10
            elif note_char in ['b', 'B']:
                note = 12
            elif note_char in ['r', 'R']:
                is_rest = True
            elif note_char == '#':
                note += 1
            elif note_char == ':':
                parsing_octave = False
                beat_pos = pos
            elif parsing_octave and note_char.isdigit():
                current_octave = int(note_char)
        
        if not parsing_octave and beat_pos + 1 < len(curr_note) and curr_note[beat_pos + 1].isdigit():
            current_duration = int(curr_note[beat_pos + 1])

        beat = (60000 / self.beatsPerMinute) / 4

        if not is_rest:
            key_number = note + (12 * (current_octave - 1))
            frequency = self.freqTable[key_number] if 0 <= key_number < len(self.freqTable) else 0
            self.play_tone(frequency, current_duration * beat) #发送声音效果

        self.currentDuration = current_duration
        self.currentOctave = current_octave

    def play_sys_music(self,path):
        full_path = _k10_abs_path(path)
        _k10_ensure_exists(full_path, "file")
        self._start_music_async(full_path)

    def play_tf_music(self, path):
        full_path = _k10_tf_path(path)
        _k10_prepare_sd(full_path)
        self._start_music_async(full_path)

    def stop_sys_music(self, path):
        full_path = _k10_abs_path(path)
        return self._stop_music_path(full_path)

    def stop_tf_music(self, path):
        full_path = _k10_tf_path(path)
        return self._stop_music_path(full_path)

    def _start_music_async(self, path):
        if self._play_path is not None:
            self.stop_music()
            time.sleep_ms(20)
        self._play_stop = False
        self._play_path = path
        _thread.start_new_thread(self._run_music, (path,))

    def _stop_music_path(self, full_path):
        if self._play_path == full_path:
            self.stop_music()
            return True
        return False

    def _music_amp_on(self):
        try:
            self._i2c.writeto_mem(0x20, 0x2A, bytearray([0x01]))
        except:
            pass

    def _music_amp_off(self):
        try:
            self._i2c.writeto_mem(0x20, 0x2A, bytearray([0x00]))
        except:
            pass

    def play_music(self,path):
        self._play_stop = False
        self._play_path = path
        self._run_music(path)

    def _run_music(self, path):
        try:
            self._music_amp_on()
            with open(path, "rb") as wav_file:
                sample_rate, bits_per_sample, num_channels = self.parse_wav_header(wav_file)
                self.reinit(bits=bits_per_sample, sample_rate=sample_rate, channels=num_channels)
                while not self._play_stop:
                    audio_buf = wav_file.read(1024)
                    if not audio_buf:
                        break
                    try:
                        self.i2s.write(audio_buf)
                    except OSError:
                        break
        except Exception:
            pass
        finally:
            try:
                if self.i2s:
                    self.i2s.deinit()
            except:
                pass
            self._music_amp_off()
            if self._play_path == path:
                self._play_path = None
            self._play_stop = False

    def stop_music(self):
        self._play_stop = True
        self._play_path = None
        try:
            if self.i2s:
                self.i2s.deinit()
        except:
            pass
        self._music_amp_off()



'''
K10的SD卡类
'''
class TF_card(object):
    def __init__(self):
        try:
            #self.spi_bus = SPI(2, mosi = 42, miso = 41, sck = 44)
            #self.sd = SDCard(spi_bus = self.spi_bus, cs = 40, freq = 1000000)
            self.sd = SDCard(slot=2, miso=41, mosi=42, sck=44, cs=40, freq=1000000)
            vfs.mount(self.sd, "/sd")

        except:
            print("SD card not detected")
    def __del__(self):
        if self.spi_bus:
            self.spi_bus = None
    def deinit(self):
        self.sd.deinit()
        if self.spi_bus:
            self.spi_bus = None
''' 
K10的摄像头类
'''
class Camera(object):
    def __init__(self):
        self.cam = camera
        self._i2c = k10_i2c
        
    def init(self):
        #复位摄像头
        temp = self._i2c.readfrom_mem(0x20, 0x06, 1)
        self._i2c.writeto(0x20,bytearray([0x06, (temp[0] & 0xFD)]))
        temp = self._i2c.readfrom_mem(0x20, 0x02, 1)
        self._i2c.writeto(0x20,bytearray([0x02, (temp[0] | 0x00)]))
        time.sleep(0.1)
        temp = self._i2c.readfrom_mem(0x20, 0x02, 1)
        self._i2c.writeto(0x20,bytearray([0x02, (temp[0] | 0x02)]))
        self.cam.init(0, framesize=self.cam.FRAME_HVGA)

    def camera_capture(self):
        return self.cam.capture()
    def save(self):
        pass

'''
K10的屏幕类
'''
class Screen(object):
    def __init__(self,dir=2):
        self.spi_bus = SPI(1,baudrate=40_000_000,sck=Pin(12),mosi=Pin(21))
        self.display_bus = Ili9341(spi= self.spi_bus, cs=14, dc=13,rot=dir)
        self.linewidth = 1
        self._camera_running = False
        self._camera_obj = None
        # Thonny 多次 Run 时模块缓存，screen 单例复用；重复 init 会重复创建 LVGL/canvas 导致崩溃
        self._screen_init_done = False
        self._screen_dir = dir

    def _canvas_wh(self):
        # 方向 1/3 为横屏 320x240；0/2 为竖屏 240x320
        if self._screen_dir in (1, 3):
            return 320, 240
        return 240, 320

    def _text_wrap_width(self):
        return self._canvas_wh()[0]

    def _update_canvas_for_dir(self):
        """随屏幕方向调整 LVGL 显示分辨率与 canvas 缓冲区。"""
        if not hasattr(self, 'canvas') or self.canvas is None:
            return
        cw, ch = self._canvas_wh()
        try:
            disp = getattr(self.display_bus, 'disp_drv', None)
            if disp is not None:
                disp.set_resolution(cw, ch)
        except Exception:
            pass
        try:
            if hasattr(self, 'screen') and self.screen is not None:
                self.screen.set_size(cw, ch)
        except Exception:
            pass
        buf_len = cw * ch * 4
        if not hasattr(self, 'canvas_buf') or self.canvas_buf is None or len(self.canvas_buf) != buf_len:
            self.canvas_buf = bytearray(buf_len)
        self.canvas.set_size(cw, ch)
        try:
            self.canvas.set_pos(0, 0)
        except Exception:
            try:
                self.canvas.align(lv.ALIGN.TOP_LEFT, 0, 0)
            except Exception:
                pass
        self.canvas.set_buffer(self.canvas_buf, cw, ch, lv.COLOR_FORMAT.ARGB8888)
        self.canvas.fill_bg(lv.color_white(), lv.OPA.TRANSP)
        if hasattr(self, 'layer') and self.layer is not None:
            self.canvas.init_layer(self.layer)

    #初始化屏幕，设置方向为(0~3)
    def init(self,dir=2):
        self._screen_dir = dir
        if getattr(self, "_screen_init_done", False):
            try:
                self.display_bus.apply_rotation(dir)
                self._update_canvas_for_dir()
            except Exception:
                pass
            return
        #用来打开屏幕背光
        myi2c = I2C(0, scl=Pin(48), sda=Pin(47), freq=100000)

        temp = myi2c.readfrom_mem(0x20, 0x06, 1)
        myi2c.writeto(0x20,bytearray([0x06, (temp[0] & 0XFC)]))
        time.sleep(0.01)
        temp = myi2c.readfrom_mem(0x20, 0x02, 1)
        myi2c.writeto(0x20,bytearray([0x02, (temp[0] | 0x00)]))
        time.sleep(0.01)
        temp = myi2c.readfrom_mem(0x20, 0x02, 1)
        myi2c.writeto(0x20,bytearray([0x02, (temp[0] | 0x01)]))
        time.sleep(0.01)

        self.display_bus.apply_rotation(dir)

        #self.screen = lv.obj()
        self.screen = lv.screen_active()
        self.img = lv.image(self.screen)
        self.canvas = lv.canvas(self.screen)
        self.screen.set_scrollbar_mode(lv.SCROLLBAR_MODE.OFF)
        self.img.set_scrollbar_mode(lv.SCROLLBAR_MODE.OFF)
        self.canvas.set_scrollbar_mode(lv.SCROLLBAR_MODE.OFF)


        self.layer = lv.layer_t()
        self._update_canvas_for_dir()
        self.area = lv.area_t()
        self.clear_rect = lv.draw_rect_dsc_t()
        
        # 创建初始的黑色图像数据
        self.display_buf = bytearray(_K10_FRAME_BYTES)

        self.img_dsc = lv.image_dsc_t(
            dict(
                header = dict(cf =lv.COLOR_FORMAT.RGB565, w=240, h=320),
                data_size = _K10_FRAME_BYTES,
                data = self.display_buf
            )
        )
        #显示摄像头画面的timer
        self.camera_timer = None
        # 记录当前图片宽高
        self._img_wh = (240, 320)
        self._screen_init_done = True

    #显示指定颜色背景
    def show_bg(self,color=0xFFFFFF):
        self.screen.set_style_bg_color(lv.color_hex(color),0)

    #将缓存内容显示
    def show_draw(self):
        self.canvas.finish_layer(self.layer)
        self.canvas.invalidate()
        #lv.screen_load(self.screen)

    #清除全屏，颜色为指定颜色
    def clear(self,line=0,font=None,color=None):
        if font == None:
            #清除全屏，颜色为指定颜色
            if color == None:
                self.canvas.fill_bg(lv.color_white(), lv.OPA.TRANSP)
            else:
                self.canvas.fill_bg(lv.color_hex(color), lv.OPA.COVER)
        else:
            #清除第几行文字
            pass
        pass

    #显示文字xxx在第line行,字号font_size,颜色color
    def draw_text(self,text="",line=None, x=0,y=0,font_size=16,color=0x0000FF):
        #self.canvas.finish_layer(self.layer)
        #self.canvas.get_draw_buf().clear(self.area)
        self.desc = lv.draw_label_dsc_t()
        self.desc.init()
        self.desc.color = lv.color_hex(color)
        self.desc.text = text
        if font_size == 16:
            self.desc.font = lv.font_k10_16
        elif font_size == 24:
            self.desc.font = lv.font_k10_24
        elif font_size == 14:
            self.desc.font = lv.font_montserrat_14
        elif font_size == 12:
            self.desc.font = lv.font_montserrat_12
        else:
            self.desc.font = lv.font_k10_16

        #按坐标显示
        if line == None:
            self.area.x1 = x
            self.area.y1 = y
        #按行显示 
        else:
            self.area.x1 = 0
            self.area.y1 = line * (font_size + 2)
        line_space = 2
        cw, ch = self._canvas_wh()
        max_w = self._text_wrap_width() - self.area.x1
        if max_w < 1:
            max_w = 1
        self.desc.line_space = line_space
        self.desc.letter_space = 0
        self.desc.flag = 0
        self.area.set_width(max_w)
        try:
            text_size = lv.point_t()
            text_size.x = 0
            text_size.y = 0
            lv.txt_get_size(text_size, text, self.desc.font, 0, line_space, max_w, 0)
            text_h = text_size.y if text_size.y > 0 else font_size
        except Exception:
            text_h = font_size + line_space
        area_h = text_h + line_space
        if self.area.y1 + area_h > ch:
            area_h = ch - self.area.y1
        if area_h < font_size + line_space:
            area_h = font_size + line_space
        self.area.set_height(area_h)

        self.layer.draw_buf.clear(self.area)  # 清除图层缓冲区
        lv.draw_label(self.layer, self.desc, self.area)

    #画点
    def draw_point(self,x=0,y=0,color=0x0000FF):
        #self.canvas.set_px(x=x, y=y, color = lv.color_hex(color))
        self.draw_line(x0=x,y0=y,x1=(x+self.linewidth),y1=y,color = color)

    #设置线宽/边框宽
    def set_width(self,width=1):
        self.linewidth = width

    #画线
    def draw_line(self,x0=0,y0=0,x1=0,y1=0,color=0x000000):
        self.desc = lv.draw_line_dsc_t()
        self.desc.init()
        self.desc.p1.x = x0
        self.desc.p1.y = y0
        self.desc.p2.x = x1
        self.desc.p2.y = y1
        self.desc.color = lv.color_hex(color)
        self.desc.width = self.linewidth
        self.desc.opa = 255
        self.desc.blend_mode = lv.BLEND_MODE.NORMAL
        self.desc.round_start = 0
        self.desc.round_end = 0
        lv.draw_line(self.layer, self.desc)

    #画圆,圆心(x,y),r半径,边框颜色bcolor,填充颜色fcolor
    def draw_circle(self, x=0,y=0,r=0,bcolor=0x000000,fcolor=None):
        self.desc = lv.draw_rect_dsc_t()
        self.desc.init()
        self.desc.radius = lv.RADIUS_CIRCLE
        if fcolor == None:
            #设置矩形背景透明度为透明色
            self.desc.bg_opa = lv.OPA.TRANSP
        else:
            #设置矩形背景透明度为不透明
            self.desc.bg_opa = lv.OPA.COVER
            #设置矩形背景色
            self.desc.bg_color = lv.color_hex(fcolor)
        #设置矩形边框宽度
        self.desc.border_width = self.linewidth
        #设置矩形边框颜色
        self.desc.border_color = lv.color_hex(bcolor)
        area = lv.area_t()
        area.x1 = x-r
        area.y1 = y-r
        area.set_width(2*r)
        area.set_height(2*r)
        lv.draw_rect(self.layer, self.desc, area)
        pass
    
    #显示矩形顶点(x,y),宽w、高h,边框颜色bcolor,填充颜色fcolor
    def draw_rect(self, x = 0, y = 0, w = 0, h = 0, bcolor = 0x000000, fcolor = None):
        self.desc = lv.draw_rect_dsc_t()
        self.desc.init()
        
        if fcolor == None:
            #设置矩形背景透明度为透明色
            self.desc.bg_opa = lv.OPA.TRANSP
        else:
            #设置矩形背景透明度为不透明
            self.desc.bg_opa = lv.OPA.COVER
            #设置矩形背景色
            self.desc.bg_color = lv.color_hex(fcolor)
        #设置矩形边框宽度
        self.desc.border_width = self.linewidth
        #设置矩形边框颜色
        self.desc.border_color = lv.color_hex(bcolor)
        area = lv.area_t()
        area.x1 = x
        area.y1 = y
        area.set_width(w)
        area.set_height(h)
        lv.draw_rect(self.layer, self.desc, area)
        pass

    def draw_sys_img(self, image="/q.bmp", x=0, y=0, debug=False):
        """显示文件系统中的图片到屏幕指定坐标，成功返回 True，失败返回 False。"""
        try:
            if not hasattr(self, 'screen') or self.screen is None:
                if debug:
                    print("draw_sys_img: screen not initialized")
                return False

            raw_path = _k10_abs_path(image)
            _k10_ensure_exists(raw_path, "file")
            lv_path_list = _k10_lv_path_candidates(raw_path)
            if not lv_path_list:
                if debug:
                    print("draw_sys_img: invalid path")
                return False

            _k10_ensure_lv_fs()
            img_x = int(x)
            img_y = int(y)
            key = (raw_path, img_x, img_y)

            # 支持同一图片在不同坐标重复显示：每个(src, x, y)一个独立image对象
            if not hasattr(self, '_sys_img_items') or self._sys_img_items is None:
                self._sys_img_items = {}

            img_obj = self._sys_img_items.get(key, None)
            if img_obj is None:
                img_obj = lv.image(self.screen)
                # 首次加载优先直接解码；对中文路径额外尝试 utf-8 bytes 形式。
                set_ok = False
                last_err = None
                for lv_path in lv_path_list:
                    try:
                        img_obj.set_src(lv_path)
                        set_ok = True
                        break
                    except Exception as e:
                        last_err = e
                if not set_ok:
                    gc.collect()
                    for lv_path in lv_path_list:
                        try:
                            img_obj.set_src(lv_path)
                            set_ok = True
                            break
                        except Exception as e:
                            last_err = e
                if not set_ok:
                    if debug:
                        print("draw_sys_img: set_src failed:", last_err)
                    return False
                self._sys_img_items[key] = img_obj

            img_obj.set_pos(img_x, img_y)
            try:
                img_obj.move_foreground()
            except Exception:
                pass
            img_obj.invalidate()
            return True
        except Exception as e:
            if debug:
                print("draw_sys_img: set_src failed:", e)
            return False

        """将文件系统图片绘制到240x320画布（不创建多个lv.image对象）。"""
        try:
            if not hasattr(self, 'canvas') or self.canvas is None:
                if debug:
                    print("draw_sys_img_canvas: canvas not initialized")
                return False

            raw_path = str(image)
            lv_path = _k10_to_lv_path(raw_path)
            if lv_path is None:
                if debug:
                    print("draw_sys_img_canvas: invalid path")
                return False

            _k10_ensure_lv_fs()
            # 明确使用 240x320 画布
            self.canvas.set_size(240, 320)
            if not hasattr(self, 'canvas_buf') or self.canvas_buf is None or len(self.canvas_buf) != 240 * 320 * 4:
                self.canvas_buf = bytearray(240 * 320 * 4)
            self.canvas.set_buffer(self.canvas_buf, 240, 320, lv.COLOR_FORMAT.ARGB8888)

            draw_dsc = lv.draw_image_dsc_t()
            draw_dsc.init()
            draw_dsc.src = lv_path

            img_x = int(x)
            img_y = int(y)
            if img_x >= 240 or img_y >= 320:
                if debug:
                    print("draw_sys_img_canvas: out of canvas", img_x, img_y)
                return False

            # 该绑定中无法稳定读取文件图片宽高，直接在240x320画布内按坐标绘制并裁剪。
            coords = lv.area_t(dict(
                x1=img_x,
                y1=img_y,
                x2=239,
                y2=319
            ))
            lv.draw_image(self.layer, draw_dsc, coords)

            return True
        except Exception as e:
            if debug:
                print("draw_sys_img_canvas failed:", e)
            return False

    def show_camera_feed(self, buf):
        # 将摄像头数据填充到canvas缓冲区
        #self.canvas_buf[:] = buf[:len(self.canvas_buf)]  # 假设buf与canvas分辨率匹配
        #self.show_draw()
        img_dsc = lv.draw_image_dsc_t()
        img_dsc.init()
        img_dsc.src = buf
        area = lv.area_t()
        area.x1 = 0
        area.y1 = 0
        area.set_width(240)
        area.set_height(320)
        lv.draw_image(self.layer,self.desc, area)
        lv.screen_load(self.screen)

    def show_camera_img(self, buf, swap=True, copy=True):
        try:
            if buf is None or buf is False:
                return
            if len(buf) != _K10_FRAME_BYTES:
                return

            buflen = _K10_FRAME_BYTES

            if not hasattr(self, 'img') or self.img is None:
                self.img = lv.image(self.screen)
                self.img.set_src(self.img_dsc)
                try:
                    self.img.align(lv.ALIGN.CENTER, 0, 0)
                except:
                    pass
                try:
                    lv.screen_load(self.screen)
                except:
                    pass

            if copy:
                if not hasattr(self, 'display_buf'):
                    self.display_buf = bytearray(_K10_FRAME_BYTES)
                if isinstance(buf, (bytes, bytearray, memoryview)):
                    self.display_buf[:buflen] = buf
                else:
                    b = bytes(buf)
                    if len(b) != buflen:
                        return
                    self.display_buf[:buflen] = b
                frame_buf = self.display_buf
            else:
                # camera_capture返回指向C层裁剪缓冲区的可写memoryview。
                # 保留引用并直接交给LVGL，避免每帧复制153600字节。
                self._camera_frame = buf
                frame_buf = self._camera_frame

            if swap:
                try:
                    lv.draw_sw_rgb565_swap(frame_buf, buflen // 2)
                except:
                    pass

            self.img_dsc.data = frame_buf
            self.img.set_src(self.img_dsc)
            try:
                lv.screen_load(self.screen)
            except:
                pass
            try:
                self.img.invalidate()
            except:
                pass

        except Exception:
            pass

    def save_to_bmp(self, path, resume_preview=True):
        """Save camera frame as standard 24-bit BMP (readable on PC)."""
        resume_camera = getattr(self, '_camera_obj', None) if resume_preview else None
        self.stop_camera()
        try:
            if not getattr(self, "_screen_init_done", False):
                self.init()
            _k10_prepare_sd(path)
            camera.capture()
            buf = camera.capture()
            if not buf or len(buf) != _K10_FRAME_BYTES:
                raise OSError("Failed to capture camera frame")
            self.show_camera_img(buf)
            if not hasattr(self, 'display_buf'):
                raise OSError("Display buffer not ready")
            _k10_rgb565_to_bmp24(path, self.display_buf, swap=False)
            try:
                import uos
                uos.stat(path)[6]
            except Exception:
                raise OSError("BMP file verify failed")
        finally:
            if resume_camera is not None:
                self.show_camera(resume_camera)

    def save(self, name="path/photo.bmp", resume_preview=True):
        """Capture camera frame and save to TF card (same pattern as Mic.recode_tf)."""
        if not name.endswith('.bmp'):
            name += '.bmp'
        full_path = _k10_tf_path(name)
        self.save_to_bmp(full_path, resume_preview=resume_preview)
        return full_path

    def show_tfcardpic(self, name="path/photo.bmp", x=0, y=0, debug=False):
        """Display a photo saved by save()/save_to_bmp() from TF card."""
        if not getattr(self, "_screen_init_done", False):
            self.init()
        full_path = _k10_tf_path(name)
        _k10_prepare_sd(full_path)
        self.stop_camera()
        try:
            with open(full_path, "rb") as f:
                data = f.read()
            if len(data) == _K10_FRAME_BYTES:
                self.show_camera_img(data)
                return True
            if len(data) > 2 and data[:2] == b"BM":
                frame = _k10_bmp24_to_rgb565(data)
                self.show_camera_img(frame, swap=False)
                return True
            raise OSError("Unsupported image format")
        except Exception as e:
            if debug:
                print("show_tfcardpic failed:", e)
            return False

    def _camera_preview_tick(self, camera):
        if not getattr(self, '_camera_running', False):
            return
        buf = camera.camera_capture()
        if not buf or buf is False:
            n = getattr(self, '_capture_fail_count', 0) + 1
            self._capture_fail_count = n
            if n in (1, 30, 100):
                print("[preview] capture failed x{} (WiFi后内存不足?)".format(n))
            return
        try:
            if len(buf) != _K10_FRAME_BYTES:
                return
        except TypeError:
            return
        self._capture_fail_count = 0
        self.show_camera_img(buf, copy=False)

    def show_camera(self,camera):
        # 停掉已有的定时器，避免重复
        try:
            if self.camera_timer is not None:
                self.camera_timer.delete()
        except:
            pass
        self.camera_timer = None
        self._camera_obj = camera
        self._camera_running = True
        self._capture_fail_count = 0
        self.camera_timer = lv.timer_create(lambda t: self._camera_preview_tick(camera), 33, None)

    def stop_camera(self):
        # 安全停止摄像头显示定时器
        self._camera_running = False
        try:
            if self.camera_timer is not None:
                self.camera_timer.delete()
        except:
            pass
        self.camera_timer = None
    
    def show_camera_img_safe(self, buf):
        """安全的摄像头图像显示函数，专门用于处理中断情况"""
        try:
            # 快速检查，避免不必要的处理
            if buf is None or len(buf) != _K10_FRAME_BYTES:
                return False
            
            # 检查是否在中断状态，如果是则跳过显示
            import micropython
            if micropython.opt_level() > 0:
                # 在优化模式下，减少处理以避免阻塞
                return True
            
            # 调用原始显示函数
            self.show_camera_img(buf)
            return True
            
        except Exception as e:
            # 静默处理所有异常，避免影响主程序
            return False

    def deinit(self, full=False, backlight_off=False):
        """清理Screen资源。
        full=False: 安全释放（推荐在 Ctrl+C/重复 Run 场景），不销毁 LVGL 核心。
        full=True: 彻底释放（含 display_bus/lv），仅在确认不会立即再次使用屏幕时调用。
        backlight_off=False: 默认不改背光电源位，避免部分板卡在下次 Run 时掉线。
        """
        print("Screen deinit...")
        try:
            # 1. 停止摄像头显示
            try:
                self.stop_camera()
            except:
                pass
            # 非 full 模式下只做“软回收”：不销毁 LV 对象，不释放总线，
            # 以保证 Thonny Ctrl+C 后再次 Run 的稳定性。
            if not full:
                print("Screen soft deinit completed")
                return

            # 2/3. full=True 时清理LVGL对象与缓冲区
            if hasattr(self, 'canvas') and self.canvas:
                self.canvas = None
            if hasattr(self, 'img') and self.img:
                self.img = None
            if hasattr(self, 'screen') and self.screen:
                self.screen = None
            if hasattr(self, 'canvas_buf'):
                self.canvas_buf = None
            if hasattr(self, 'img_dsc'):
                self.img_dsc = None

            # 4/5. 重度释放仅在 full=True 时执行
            if full:
                if hasattr(self, 'spi_bus') and self.spi_bus:
                    print("Screen deinit spi_bus")
                    self.spi_bus.deinit()
                    self.spi_bus = None
                if hasattr(self, 'display_bus') and self.display_bus:
                    print("Screen deinit display_bus")
                    self.display_bus.deinit()
                    self.display_bus = None
                    print("Screen deinit lv")
                    lv.deinit()
            
            # 6. 默认不关闭背光电源位，避免 Ctrl+C 后再次 Run 出现 USB/串口掉线
            if backlight_off:
                try:
                    myi2c = I2C(0, scl=Pin(48), sda=Pin(47), freq=100000)
                    temp = myi2c.readfrom_mem(0x20, 0x02, 1)
                    myi2c.writeto(0x20, bytearray([0x02, (temp[0] & 0xFE)]))  # 关闭背光
                    myi2c.deinit()
                except:
                    pass
            
            print("Screen deinit completed")
        except Exception as e:
            print(f"Error in Screen deinit: {e}")
        finally:
            # full 释放后，允许下次完整 init；软回收保持 init 状态，避免重复创建对象。
            if full:
                self._screen_init_done = False


class Wifibase(object):
    def __init__(self):
        self.sta = network.WLAN(network.STA_IF)
        #self.ap = network.WLAN(network.AP_IF)

    def connectWiFi(self, ssid, passwd, timeout=10):
        if self.sta.isconnected():
            self.sta.disconnect()
        self.sta.active(True)
        list = self.sta.scan()
        for i, wifi_info in enumerate(list):
            try:
                if wifi_info[0].decode() == ssid:
                    self.sta.connect(ssid, passwd)
                    wifi_dbm = wifi_info[3]
                    break
            except UnicodeError:
                self.sta.connect(ssid, passwd)
                wifi_dbm = '?'
                break
            if i == len(list) - 1:
                raise OSError("SSID invalid / failed to scan this wifi")
        start = time.time()
        print("Connection WiFi", end="")
        while (self.sta.ifconfig()[0] == '0.0.0.0'):
            if time.ticks_diff(time.time(), start) > timeout:
                print("")
                raise OSError("Timeout!,check your wifi password and keep your network unblocked")
            print(".", end="")
            time.sleep_ms(500)
        print("")
        print('WiFi(%s,%sdBm) Connection Successful, Config:%s' % (ssid, str(wifi_dbm), str(self.sta.ifconfig())))

    def disconnectWiFi(self):
        if self.sta.isconnected():
            self.sta.disconnect()
        self.sta.active(False)
        print('disconnect WiFi...')

    def enable_APWiFi(self, essid, password=b'',channel=10):
        self.ap.active(True)
        if password:
            authmode=4
        else:
            authmode=0
        self.ap.config(essid=essid,password=password,authmode=authmode, channel=channel)

    def disable_APWiFi(self):
        self.ap.active(False)
        print('disable AP WiFi...')

'''继承Wifibase'''
class WiFi(Wifibase):
    def __init__(self):
        super().__init__()

    def connect(self, ssid, psd, timeout=10000):
        self.connectWiFi(ssid, psd, int(timeout/1000))
    
    def status(self):
        return self.sta.isconnected()

    def info(self):
        return str(self.sta.ifconfig())

'''
k10的mqtt客户端类
'''
class MqttClient():
    def __init__(self):
        self.client = None
        self.server = None
        self.port = None
        self.client_id = None
        self.user = None
        self.passsword = None
        self.topic_msg_dict = {}
        self.topic_callback = {}
        self.topic_handlers = {}
        self.tim_count = 0
        self._connected = False
        self.lock = False

    def connect(self, **kwargs):
        server = kwargs.get('server',"iot.mpython.cn" )
        port = kwargs.get('port',1883 )
        client_id = kwargs.get('client_id',"" )
        user = kwargs.get('user',"" )
        psd = kwargs.get('psd',None)
        password = kwargs.get('password',None)
        if(psd==None and password==None):
            psd = ""
        elif(password!=None):
            psd = password
        try:
            self.client = MQTT(client_id, server, port, user, psd, 60)
            self.client.connect()
            self.server = server
            self.port = port
            self.client_id = client_id
            self.user = user
            self.passsword = psd
            print('Connected to MQTT Broker "{}"'.format(self.server))
            self._connected = True
            self.client.set_callback(self.on_message)
            time.sleep(0.5)
            self.tim = Timer(1)
            self.tim.init(period=100, mode=Timer.PERIODIC, callback=self.mqtt_heartbeat)
            gc.collect()
        except Exception as e:
            print('Connected to MQTT Broker error:{}'.format(e))

    def connected(self):
        return self._connected
    
    def _safe_encode_utf8(self, text):
        """安全编码UTF-8字符串"""
        if isinstance(text, str):
            return text.encode("utf-8")
        elif isinstance(text, bytes):
            return text
        else:
            return str(text).encode("utf-8")
    
    def _safe_decode_utf8(self, data):
        """安全解码UTF-8字节数据"""
        if isinstance(data, str):
            return data
        try:
            return data.decode('utf-8')
        except UnicodeDecodeError:
            return data.decode('utf-8', 'replace')

    def _safe_encode_utf8(self, text):
        """安全编码UTF-8字符串"""
        if isinstance(text, str):
            return text.encode("utf-8")
        elif isinstance(text, bytes):
            return text
        else:
            return str(text).encode("utf-8")
    
    def _safe_decode_utf8(self, data):
        """安全解码UTF-8字节数据"""
        if isinstance(data, str):
            return data
        try:
            return data.decode('utf-8')
        except UnicodeDecodeError:
            return data.decode('utf-8', 'replace')



    def publish(self, topic, content, _qos = 1):
        try:
            self.lock = True
            topic_bytes = self._safe_encode_utf8(topic)
            content_bytes = self._safe_encode_utf8(content)
            self.client.publish(topic_bytes, content_bytes, qos=_qos)
            self.lock = False
        except Exception as e:
            print('publish error:{}'.format(e))

    def message(self, topic):
        topic = str(topic)
        if(not topic in self.topic_msg_dict):
            # self.topic_msg_dict[topic] = None
            self.topic_callback[topic] = False 
            self.subscribe(topic, self.default_callbak)
            return self.topic_msg_dict[topic]
        else:
            return self.topic_msg_dict[topic]
        
    def received(self, topic, callback):
        self.subscribe(topic, callback)

    def subscribe(self, topic, callback):
        self.lock = True
        try:
            topic = str(topic)
            if(not topic in self.topic_msg_dict):
                self.topic_msg_dict[topic] = None
                self.topic_callback[topic] = True
                self.topic_handlers[topic] = callback
                self.client.subscribe(self._safe_encode_utf8(topic))
                time.sleep(0.1)
            elif(topic in self.topic_msg_dict and self.topic_callback[topic] == False):
                self.topic_callback[topic] = True
                self.topic_handlers[topic] = callback
                time.sleep(0.1)
            else:
                print('Already subscribed to the topic:{}'.format(topic))
        except Exception as e:
            print('MQTT subscribe error:'+str(e))
        finally:
            self.lock = False

    def on_message(self, topic, msg):
        try:
            gc.collect()
            # 将主题和消息安全地解码为 UTF-8 字符串（支持中文）
            topic_str = self._safe_decode_utf8(topic)
            msg_str = self._safe_decode_utf8(msg)

            if(topic_str in self.topic_msg_dict):
                self.topic_msg_dict[topic_str] = msg_str
                if(self.topic_callback[topic_str]):
                    cb = self.topic_handlers.get(topic_str, None)
                    if callable(cb):
                        try:
                            # 新回调风格：callback(_message)
                            cb(msg_str)
                        except TypeError:
                            # 兼容旧回调风格：callback()
                            cb()
        except Exception as e:
            print('MQTT on_message error:'+str(e))
    
    def default_callbak(self):
        pass
    
    def mqtt_check_msg(self):
        try:
            self.client.check_msg()
        except Exception as e:
            print('MQTT check msg error:'+str(e))

    def mqtt_heartbeat(self,_):
        self.tim_count += 1 
        if(not self.lock):
            self.mqtt_check_msg()
        if(self.tim_count==200):
            self.tim_count = 0
            try:
                self.client.ping() # 心跳消息
                self._connected = True
            except Exception as e:
                print('MQTT keepalive ping error:'+str(e))
                self._connected = False

'''
k10的内置定时器类
用来加载固件后就定时获取部分板载外设的状态
'''
class _k10_timer(object):
    def __init__(self, temp = None, acc = None):
        self._temp = temp
        self._num = 0
        self._scheduled = False
        self._temp_measure_pending = False
        self._temp_measure_started_ms = 0
        self._timer = Timer(3)
        self._timer.init(period=50, mode=Timer.PERIODIC, callback=self.timer_callback)

    def timer_callback(self, _):
        # 硬件定时器回调中不能执行I2C、分配对象或sleep。
        # 投递到MicroPython软调度器，并用标志避免上一轮未结束时重入。
        if self._scheduled:
            return
        self._scheduled = True
        try:
            schedule(self._scheduled_callback, None)
        except Exception:
            self._scheduled = False

    def _scheduled_callback(self, _):
        try:
            try:
                dfrobot_global_extio_timer_handler(None)
            except OSError:
                # I2C短暂超时时保留上一轮IO值，下个周期重试。
                pass

            if isinstance(self._temp, aht20) and self._temp_measure_pending:
                elapsed = time.ticks_diff(
                    time.ticks_ms(), self._temp_measure_started_ms
                )
                if elapsed >= self._temp.measurement_time_ms():
                    try:
                        self._temp.finish_measurement()
                    except OSError:
                        pass
                    finally:
                        self._temp_measure_pending = False

            self._num += 1
            if self._num >= 20:
                self._num = 0
                if isinstance(self._temp, aht20) and not self._temp_measure_pending:
                    try:
                        if self._temp.start_measurement():
                            self._temp_measure_started_ms = time.ticks_ms()
                            self._temp_measure_pending = True
                    except OSError:
                        self._temp_measure_pending = False
        finally:
            self._scheduled = False

temp_humi = aht20()
_k10_measure_timer =_k10_timer(temp = temp_humi)

def test_sd_mount_simple():
    """使用您之前的挂载方式测试SD卡"""
    import uos
    from machine import SDCard
    import vfs
    
    print("=== 使用原始挂载方式测试SD卡 ===")
    
    try:
        # 先卸载可能存在的挂载
        try:
            uos.umount("/sd")
        except:
            pass
        
        # 使用您之前的挂载方式
        sd = SDCard(slot=2, miso=41, mosi=42, sck=44, cs=40, freq=1000000)
        vfs.mount(sd, "/sd")
        
        # 验证挂载
        uos.statvfs("/sd")
        print("✓ SD卡挂载成功")
        
        # 测试文件操作
        test_file = "/sd/test_simple.txt"
        with open(test_file, 'w') as f:
            f.write("test")
        print("✓ 文件创建成功")
        
        # 读取文件
        with open(test_file, 'r') as f:
            content = f.read()
        print(f"文件内容: {content}")
        
        # 删除文件
        uos.remove(test_file)
        print("✓ 文件删除成功")
        
        print("✓ 原始挂载方式测试通过")
        return True
        
    except Exception as e:
        print(f"✗ 原始挂载方式测试失败: {e}")
        try:
            sd.deinit()
        except:
            pass
        return False
