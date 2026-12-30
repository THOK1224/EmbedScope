/* 与另一编译单元同名的静态变量。 */
static volatile unsigned LocalValue;

unsigned second_read(void) {
    return LocalValue;
}
