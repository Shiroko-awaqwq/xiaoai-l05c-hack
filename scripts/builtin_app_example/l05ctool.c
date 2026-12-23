/* Minimal example of an L05C built-in app.
 * Linked at 0x2C868100 (see link.ld); the injector stores the name string at
 * 0x868000 and points the built-in table entry at 0x0C868101 (Thumb bit).
 */
typedef int (*printf_fn)(const char *, ...);
#define PRINTF ((printf_fn)0x2c0ea209)

static const char hello_msg[] = "L05C native app: hello from injected code!\n";
static const char argv_msg[] = "argc/argv test\n";

__attribute__((section(".text.l05c_main"), used, noinline))
int l05c_main(int argc, char **argv)
{
    (void)argv;
    PRINTF(hello_msg);
    if (argc > 1)
        PRINTF(argv_msg);
    return 0;
}
