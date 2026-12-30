/* 用于验证 ELF 静态地址、结构体、数组与同名变量，禁止烧录。 */
#include <stdint.h>

typedef struct {
    uint8_t mode;
    int32_t speed;
    float voltage;
} Motor_handler_t;

volatile Motor_handler_t MotorHandler;
volatile uint16_t AdcBuffer[5];
static volatile int32_t LocalValue;

int32_t fixture_read(void) {
    return LocalValue;
}
