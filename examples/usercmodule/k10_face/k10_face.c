#include <string.h>
#include <stdarg.h>
#include "py/nlr.h"
#include "py/obj.h"
#include "py/objtype.h"
#include "py/runtime.h"
#include "py/binary.h"
#include "py/mpstate.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/queue.h"
#include "ai_data.h"
#include "esp_camera.h"
#include "esp_heap_caps.h"


int register_face_flag = 0;
int recognize_face_flag = 0;
int remove_face_flag = 0;
int reset_faces_flag = 0;

void mp_print_face_cstr(const char *str) {
    mp_printf(&mp_plat_print, "%s", str);
}

extern void face_recognize_start_task(void* arg);
extern void camera_start_task(void* arg);
extern void init_ai(void);
extern void cat_detect_task(void* arg);
extern void code_scanner_task(void* arg);
extern void move_detect_task(void* arg);
extern QueueHandle_t camera_queue;

static mp_obj_t g_ai_callback = mp_const_none;
static QueueHandle_t result_queue = NULL;
static TaskHandle_t ai_callback_task_handle = NULL;
static TaskHandle_t face_recognize_task_handle = NULL;
static TaskHandle_t camera_start_task_handle = NULL;
static TaskHandle_t cat_detect_task_handle = NULL;
static TaskHandle_t code_scanner_task_handle = NULL;
static TaskHandle_t move_detect_task_handle = NULL;
static QueueHandle_t camera_output_queue = NULL;
static ai_data_obj_t g_latest_ai_data;
static bool g_ai_data_updated = false;
static int init_ai_flag = 0;
int free_camera_flag = 0;
int free_ai_flag = 0;

// 设置回调
static mp_obj_t mp_set_ai_callback(mp_obj_t callback) {
    if (callback == mp_const_none || mp_obj_is_callable(callback)) {
        g_ai_callback = callback;
    } else {
        mp_raise_ValueError(MP_ERROR_TEXT("callback must be callable or None"));
    }
    return mp_const_none;
}
static MP_DEFINE_CONST_FUN_OBJ_1(mp_set_ai_callback_obj, mp_set_ai_callback);

// 提供给 C++ 调用，用于把数据塞进队列
void ai_push_result(ai_data_obj_t *data) {
    if (result_queue) {
        ai_data_obj_t copy = *data;
        xQueueSend(result_queue, &copy, 0); // 立即返回，满了就丢弃最新数据
    }
}

void camera_push_result(camera_fb_t *data) {
    if (camera_output_queue) {
        xQueueSend(camera_output_queue, &data, 0); // 传递指针，立即返回，满了就丢弃最新数据
    }
}

// 专门的队列消费任务
static void ai_callback_task(void* arg) {
    ai_data_obj_t data;
    while (1) {
        if (free_ai_flag == 1) {
            break;
        }
        if (xQueueReceive(result_queue, &data, portMAX_DELAY)) {
            // 更新全局数据
            g_latest_ai_data = data;
            g_ai_data_updated = true;
            
            if (g_ai_callback != mp_const_none) {
                // 只发送简单的通知，不发送数据
                mp_sched_schedule(g_ai_callback, mp_const_none);
            }
        }
    }
    vTaskDelete(NULL);
}




static mp_obj_t mp_camera_start(void) {
    // 检查任务是否已存在
    if (camera_start_task_handle != NULL) {
        mp_print_face_cstr("Camera task already running\n");
        return mp_const_none;
    }
    
    camera_config_t config;
    memset(&config, 0, sizeof(config));
    config.ledc_channel = LEDC_CHANNEL_0;
    config.ledc_timer = LEDC_TIMER_0;
    config.pin_d0 = CAMERA_PIN_D0;
    config.pin_d1 = CAMERA_PIN_D1;
    config.pin_d2 = CAMERA_PIN_D2;
    config.pin_d3 = CAMERA_PIN_D3;
    config.pin_d4 = CAMERA_PIN_D4;
    config.pin_d5 = CAMERA_PIN_D5;
    config.pin_d6 = CAMERA_PIN_D6;
    config.pin_d7 = CAMERA_PIN_D7;
    config.pin_xclk = CAMERA_PIN_XCLK;
    config.pin_pclk = CAMERA_PIN_PCLK;
    config.pin_vsync = CAMERA_PIN_VSYNC;
    config.pin_href = CAMERA_PIN_HREF;
    // 板载 I2C0 已经占用 GPIO47/48。这里再安装另一个控制器会让后续访问超时。
    config.pin_sscb_sda = -1;
    config.pin_sscb_scl = -1;
    config.sccb_i2c_port = 0;
    config.pin_pwdn = CAMERA_PIN_PWDN;
    config.pin_reset = CAMERA_PIN_RESET;
    config.xclk_freq_hz = XCLK_FREQ_HZ;//XCLK_FREQ_HZ
    config.pixel_format = PIXFORMAT_RGB565;
    config.frame_size = FRAMESIZE_QVGA;
    config.jpeg_quality = 5;
    config.fb_count = 2; // 减少缓冲区数量，节省内存

    config.fb_location = CAMERA_FB_IN_PSRAM;
    config.grab_mode = CAMERA_GRAB_WHEN_EMPTY;

    esp_err_t err = esp_camera_deinit();
    err = esp_camera_init(&config);
    if (err != ESP_OK)
    {
        char error_msg[100];
        snprintf(error_msg, sizeof(error_msg), "Camera init failed with error 0x%x\n", err);
        mp_print_face_cstr(error_msg);
        return mp_const_none;
    }
    
    // 创建摄像头队列
    if (!camera_queue) {
        camera_queue = xQueueCreate(10, sizeof(camera_fb_t *)); // 最多缓存10个结果
    }
    
    // 创建摄像头任务
    BaseType_t result = xTaskCreatePinnedToCore(camera_start_task, "camera_start_task", 1024*16, NULL, 1, &camera_start_task_handle, 0);
    if (result != pdPASS) {
        mp_print_face_cstr("Failed to create camera task\n");
        camera_start_task_handle = NULL;
        return mp_const_none;
    }
    
    return mp_const_none;
}

static MP_DEFINE_CONST_FUN_OBJ_0(mp_camera_start_obj, mp_camera_start);

// 启动任务
static mp_obj_t mp_face_recognize_start(void) {
    init_ai_flag = 1;
    xTaskCreatePinnedToCore(face_recognize_start_task, "face_recognize_start_task", 1024*16, NULL, 1, &face_recognize_task_handle, 0);
    return mp_const_none;
}
static MP_DEFINE_CONST_FUN_OBJ_0(mp_face_recognize_start_obj, mp_face_recognize_start);

static mp_obj_t mp_register_face(void) {
    register_face_flag = 1;
    return mp_const_none;
}
static MP_DEFINE_CONST_FUN_OBJ_0(mp_register_face_obj, mp_register_face);

static mp_obj_t mp_recognize_face(void) {
    recognize_face_flag = 1;
    return mp_const_none;
}
static MP_DEFINE_CONST_FUN_OBJ_0(mp_recognize_face_obj, mp_recognize_face);


static mp_obj_t mp_remove_face(void) {
    remove_face_flag = 1;
    return mp_const_none;
}
static MP_DEFINE_CONST_FUN_OBJ_0(mp_remove_face_obj, mp_remove_face);


static mp_obj_t mp_reset_faces(void) {
    reset_faces_flag = 1;
    return mp_const_none;
}
static MP_DEFINE_CONST_FUN_OBJ_0(mp_reset_faces_obj, mp_reset_faces);

static mp_obj_t mp_init_ai(void) {
    init_ai_flag = 0;
    free_ai_flag = 0;
    free_camera_flag = 0;
    if (!result_queue) {
        result_queue = xQueueCreate(10, sizeof(ai_data_obj_t)); // 最多缓存10个结果
    }
    // 创建AI回调任务
    if (!ai_callback_task_handle) {
        xTaskCreatePinnedToCore(ai_callback_task, "ai_cb_task", 1024*4, NULL, 4, &ai_callback_task_handle, 1);
    }
    if (!camera_output_queue) {
        camera_output_queue = xQueueCreate(5, sizeof(camera_fb_t *)); // 最多缓存5个帧指针
    }
    
    init_ai();
    return mp_const_none;
}
static MP_DEFINE_CONST_FUN_OBJ_0(mp_init_ai_obj, mp_init_ai);

static mp_obj_t mp_cat_detect(void) {
    init_ai_flag = 1;
    xTaskCreatePinnedToCore(cat_detect_task, "cat_detect_task", 1024*16, NULL, 1, &cat_detect_task_handle, 0);
    return mp_const_none;
}
static MP_DEFINE_CONST_FUN_OBJ_0(mp_cat_detect_obj, mp_cat_detect);

static mp_obj_t mp_code_scanner(void) {
    init_ai_flag = 1;
    xTaskCreatePinnedToCore(code_scanner_task, "code_scanner_task", 1024*8, NULL, 4, &code_scanner_task_handle, 0);
    return mp_const_none;
}
static MP_DEFINE_CONST_FUN_OBJ_0(mp_code_scanner_obj, mp_code_scanner);

static mp_obj_t mp_move_detect(void) {
    init_ai_flag = 1;
    xTaskCreatePinnedToCore(move_detect_task, "move_detect_task", 1024*8, NULL, 4, &move_detect_task_handle, 0);
    return mp_const_none;
}
static MP_DEFINE_CONST_FUN_OBJ_0(mp_move_detect_obj, mp_move_detect);

static uint8_t *ai_screen_frame;

// 单独摄像头按传感器行方向直接显示，方向是正确的。
// QVGA 仍是 320x240，这里保持同一轴向并缩放到 240x320，不再旋转。
static void ai_qvga_to_portrait(const uint8_t *src, uint8_t *dst) {
    const uint16_t *s = (const uint16_t *)src;
    uint16_t *d = (uint16_t *)dst;
    for (int y = 0; y < 320; y++) {
        const uint16_t *row = s + (y * 240 / 320) * 320;
        uint16_t *dst_row = d + y * 240;
        for (int x = 0; x < 240; x++) {
            dst_row[x] = row[x * 320 / 240];
        }
    }
}

static void ai_hvga_center_crop(const uint8_t *src, uint8_t *dst) {
    const size_t src_stride = 480 * 2;
    const size_t dst_stride = 240 * 2;
    const size_t xoff = 120 * 2;
    for (int y = 0; y < 320; y++) {
        memcpy(dst + y * dst_stride, src + y * src_stride + xoff, dst_stride);
    }
}

static mp_obj_t ai_frame_for_screen(const camera_fb_t *frame) {
    const size_t n = 240 * 320 * 2;
    bool convertible = (frame->width == 320 && frame->height == 240 && frame->len >= 320 * 240 * 2) ||
                       (frame->width == 480 && frame->height == 320 && frame->len >= 480 * 320 * 2);
    if (!convertible) {
        return mp_obj_new_bytes(frame->buf, frame->len);
    }
    if (ai_screen_frame == NULL) {
        ai_screen_frame = heap_caps_malloc(n, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
        if (ai_screen_frame == NULL) {
            return mp_const_none;
        }
    }
    if (frame->width == 480) {
        ai_hvga_center_crop(frame->buf, ai_screen_frame);
    } else {
        ai_qvga_to_portrait(frame->buf, ai_screen_frame);
    }
    return mp_obj_new_bytes(ai_screen_frame, n);
}

static mp_obj_t mp_camera_capture(void) {
    camera_fb_t *frame = NULL;
    QueueHandle_t queue = (init_ai_flag == 0) ? camera_queue : camera_output_queue;
    if (queue != NULL && xQueueReceive(queue, &frame, pdMS_TO_TICKS(10))) {
        if (frame) {
            mp_obj_t image = ai_frame_for_screen(frame);
            esp_camera_fb_return(frame);
            if (image != mp_const_none) {
                return image;
            }
        }
    }
    return mp_const_none;
}
static MP_DEFINE_CONST_FUN_OBJ_0(mp_camera_capture_obj, mp_camera_capture);

// 获取完整的AI数据
static mp_obj_t mp_get_ai_data(void) {
    mp_obj_t result_dict = mp_obj_new_dict(0);
    
    // 添加基本标志
    mp_obj_dict_store(result_dict, MP_OBJ_NEW_QSTR(MP_QSTR_move_flag), mp_obj_new_bool(g_latest_ai_data.move_flag));
    mp_obj_dict_store(result_dict, MP_OBJ_NEW_QSTR(MP_QSTR_face_flag), mp_obj_new_bool(g_latest_ai_data.face_flag));
    mp_obj_dict_store(result_dict, MP_OBJ_NEW_QSTR(MP_QSTR_cat_flag), mp_obj_new_bool(g_latest_ai_data.cat_flag));
    mp_obj_dict_store(result_dict, MP_OBJ_NEW_QSTR(MP_QSTR_code_flag), mp_obj_new_bool(g_latest_ai_data.code_flag));
    
    // 添加人脸检测数据（总是创建，即使没有检测到人脸）
    mp_obj_t face_dict = mp_obj_new_dict(0);
    mp_obj_dict_store(face_dict, MP_OBJ_NEW_QSTR(MP_QSTR_face_id), mp_obj_new_int(g_latest_ai_data.face_detect.face_id));
    mp_obj_dict_store(face_dict, MP_OBJ_NEW_QSTR(MP_QSTR_frame_length), mp_obj_new_int(g_latest_ai_data.face_detect.face_frame_length));
    mp_obj_dict_store(face_dict, MP_OBJ_NEW_QSTR(MP_QSTR_frame_width), mp_obj_new_int(g_latest_ai_data.face_detect.face_frame_width));
    
    // 添加面部特征点坐标
    mp_obj_t left_eye = mp_obj_new_tuple(2, (mp_obj_t[]){mp_obj_new_int(g_latest_ai_data.face_detect.face_left_eys[0]), mp_obj_new_int(g_latest_ai_data.face_detect.face_left_eys[1])});
    mp_obj_t right_eye = mp_obj_new_tuple(2, (mp_obj_t[]){mp_obj_new_int(g_latest_ai_data.face_detect.face_right_eys[0]), mp_obj_new_int(g_latest_ai_data.face_detect.face_right_eys[1])});
    mp_obj_t nose = mp_obj_new_tuple(2, (mp_obj_t[]){mp_obj_new_int(g_latest_ai_data.face_detect.face_nose[0]), mp_obj_new_int(g_latest_ai_data.face_detect.face_nose[1])});
    mp_obj_t left_mouth = mp_obj_new_tuple(2, (mp_obj_t[]){mp_obj_new_int(g_latest_ai_data.face_detect.face_left_mouth[0]), mp_obj_new_int(g_latest_ai_data.face_detect.face_left_mouth[1])});
    mp_obj_t right_mouth = mp_obj_new_tuple(2, (mp_obj_t[]){mp_obj_new_int(g_latest_ai_data.face_detect.face_right_mouth[0]), mp_obj_new_int(g_latest_ai_data.face_detect.face_right_mouth[1])});
    
    mp_obj_dict_store(face_dict, MP_OBJ_NEW_QSTR(MP_QSTR_left_eye), left_eye);
    mp_obj_dict_store(face_dict, MP_OBJ_NEW_QSTR(MP_QSTR_right_eye), right_eye);
    mp_obj_dict_store(face_dict, MP_OBJ_NEW_QSTR(MP_QSTR_nose), nose);
    mp_obj_dict_store(face_dict, MP_OBJ_NEW_QSTR(MP_QSTR_left_mouth), left_mouth);
    mp_obj_dict_store(face_dict, MP_OBJ_NEW_QSTR(MP_QSTR_right_mouth), right_mouth);
    
    mp_obj_dict_store(result_dict, MP_OBJ_NEW_QSTR(MP_QSTR_face_detect), face_dict);
    
    // 添加猫咪检测数据（总是创建，即使没有检测到猫咪）
    mp_obj_t cat_dict = mp_obj_new_dict(0);
    mp_obj_dict_store(cat_dict, MP_OBJ_NEW_QSTR(MP_QSTR_frame_length), mp_obj_new_int(g_latest_ai_data.cat_detect.cat_frame_length));
    mp_obj_dict_store(cat_dict, MP_OBJ_NEW_QSTR(MP_QSTR_frame_width), mp_obj_new_int(g_latest_ai_data.cat_detect.cat_frame_width));
    mp_obj_dict_store(result_dict, MP_OBJ_NEW_QSTR(MP_QSTR_cat_detect), cat_dict);
    
    // 添加二维码数据（总是创建，即使没有检测到二维码）
    if (g_latest_ai_data.code_data != NULL) {
        mp_obj_dict_store(result_dict, MP_OBJ_NEW_QSTR(MP_QSTR_code_data), mp_obj_new_str(g_latest_ai_data.code_data, strlen(g_latest_ai_data.code_data)));
    } else {
        mp_obj_dict_store(result_dict, MP_OBJ_NEW_QSTR(MP_QSTR_code_data), mp_const_none);
    }
    
    return result_dict;
}
static MP_DEFINE_CONST_FUN_OBJ_0(mp_get_ai_data_obj, mp_get_ai_data);

// 检查AI数据是否已更新
static mp_obj_t mp_is_ai_data_updated(void) {
    bool updated = g_ai_data_updated;
    g_ai_data_updated = false; // 重置标志
    return mp_obj_new_bool(updated);
}
static MP_DEFINE_CONST_FUN_OBJ_0(mp_is_ai_data_updated_obj, mp_is_ai_data_updated);

// 释放AI系统和资源 - 修复队列死锁问题
static mp_obj_t mp_deinit_ai(void) {
    
    // 立即设置退出标志，让任务自然退出
    free_ai_flag = 1;
    free_camera_flag = 1;
    
    // 清理所有任务
    if (camera_start_task_handle != NULL) {
        vTaskDelete(camera_start_task_handle);
        camera_start_task_handle = NULL;
    }
    
    if (face_recognize_task_handle != NULL) {
        vTaskDelete(face_recognize_task_handle);
        face_recognize_task_handle = NULL;
    }
    
    if (cat_detect_task_handle != NULL) {
        vTaskDelete(cat_detect_task_handle);
        cat_detect_task_handle = NULL;
    }
    
    if (code_scanner_task_handle != NULL) {
        vTaskDelete(code_scanner_task_handle);
        code_scanner_task_handle = NULL;
    }
    
    if (move_detect_task_handle != NULL) {
        vTaskDelete(move_detect_task_handle);
        move_detect_task_handle = NULL;
    }
    
    if (ai_callback_task_handle != NULL) {
        vTaskDelete(ai_callback_task_handle);
        ai_callback_task_handle = NULL;
    }
    
    // 立即清理队列，避免camera_capture()死锁
    if (camera_queue != NULL) {
        vQueueDelete(camera_queue);
        camera_queue = NULL;
    }
    
    if (camera_output_queue != NULL) {
        vQueueDelete(camera_output_queue);
        camera_output_queue = NULL;
    }
    
    if (result_queue != NULL) {
        vQueueDelete(result_queue);
        result_queue = NULL;
    }
    
    // 重置状态
    g_ai_callback = mp_const_none;
    g_ai_data_updated = false;
    memset(&g_latest_ai_data, 0, sizeof(g_latest_ai_data));
    
    // 重置标志位
    init_ai_flag = 0;
    free_ai_flag = 0;
    free_camera_flag = 0;
    register_face_flag = 0;
    recognize_face_flag = 0;
    remove_face_flag = 0;
    reset_faces_flag = 0;
    
    return mp_const_none;
}
static MP_DEFINE_CONST_FUN_OBJ_0(mp_deinit_ai_obj, mp_deinit_ai);


static const mp_rom_map_elem_t k10_ai_globals_table[] = {
    { MP_ROM_QSTR(MP_QSTR___name__), MP_ROM_QSTR(MP_QSTR_ai) },
    { MP_ROM_QSTR(MP_QSTR_init_ai), MP_ROM_PTR(&mp_init_ai_obj) },//人脸识别初始化
    { MP_ROM_QSTR(MP_QSTR_deinit_ai), MP_ROM_PTR(&mp_deinit_ai_obj) },//释放AI系统资源
    { MP_ROM_QSTR(MP_QSTR_set_ai_callback), MP_ROM_PTR(&mp_set_ai_callback_obj) },//设置AI回调
    { MP_ROM_QSTR(MP_QSTR_camera_start), MP_ROM_PTR(&mp_camera_start_obj) },//初始化摄像头
    { MP_ROM_QSTR(MP_QSTR_face_recognize_start), MP_ROM_PTR(&mp_face_recognize_start_obj) },//启动人脸识别
    { MP_ROM_QSTR(MP_QSTR_register_face), MP_ROM_PTR(&mp_register_face_obj) },//注册人脸
    { MP_ROM_QSTR(MP_QSTR_recognize_face), MP_ROM_PTR(&mp_recognize_face_obj) },//识别人脸
    { MP_ROM_QSTR(MP_QSTR_remove_face), MP_ROM_PTR(&mp_remove_face_obj) },//删除人脸
    { MP_ROM_QSTR(MP_QSTR_reset_faces), MP_ROM_PTR(&mp_reset_faces_obj) },//删除全部人脸
    { MP_ROM_QSTR(MP_QSTR_cat_detect), MP_ROM_PTR(&mp_cat_detect_obj) },//猫脸检测
    { MP_ROM_QSTR(MP_QSTR_code_scanner), MP_ROM_PTR(&mp_code_scanner_obj) },//二维码扫描
    { MP_ROM_QSTR(MP_QSTR_move_detect), MP_ROM_PTR(&mp_move_detect_obj) },//移动检测
    { MP_ROM_QSTR(MP_QSTR_camera_capture), MP_ROM_PTR(&mp_camera_capture_obj) },//获取摄像头图像
    { MP_ROM_QSTR(MP_QSTR_get_ai_data), MP_ROM_PTR(&mp_get_ai_data_obj) },//获取完整AI数据
    { MP_ROM_QSTR(MP_QSTR_is_ai_data_updated), MP_ROM_PTR(&mp_is_ai_data_updated_obj) },//检查AI数据是否更新
};

static MP_DEFINE_CONST_DICT(k10_ai_globals, k10_ai_globals_table);

const mp_obj_module_t mp_k10_ai_system = {
    .base = { &mp_type_module },
    .globals = (mp_obj_dict_t *)&k10_ai_globals,
};

MP_REGISTER_MODULE(MP_QSTR_ai, mp_k10_ai_system);