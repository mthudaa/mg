; 8-bit MCU demonstration. External testbench connects DAC_OUT to ADC_IN.
LDI 255
STA 0xf2             ; all GPIO channels output
ready: LDA 0xf4
ANDI 4
JZ ready
LDI 0
STA 0
loop: LDA 0
STA 0xf6             ; independent user DAC
LDI 32
STA 1
settle: LDA 1
SUBI 1
STA 1
JNZ settle           ; >128 us DAC settling at 1 MHz
LDI 1
STA 0xf3             ; start ADC conversion
wait: LDA 0xf4
ANDI 2
JZ wait
LDA 0xf5
ORI 128
STA 0xf1             ; GPIO[3:0]=conversion; GPIO[7]=valid
LDA 0
ADDI 1
ANDI 15
STA 0
JMP loop
