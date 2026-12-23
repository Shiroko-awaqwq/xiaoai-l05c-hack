ENTRY(l05c_main)
SECTIONS
{
  . = 0x2C868100;
  .text : { *(.text.l05c_main) *(.rodata*) *(.data*) }
  /DISCARD/ : { *(.ARM.*) *(.comment) *(.note*) *(.eh_frame*) *(.riscv*) }
}
