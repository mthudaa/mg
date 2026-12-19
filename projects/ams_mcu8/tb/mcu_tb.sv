module mcu_tb;
    reg clk=0,rst_n=0;
    always #500 clk=~clk;
    wire [7:0] rom_addr;
    reg [15:0] rom_data;
    reg [15:0] program_rom[0:255];
    reg [7:0] gpio_in=8'ha5;
    wire [7:0] gpio_out,gpio_oe;
    reg adc_busy=0,adc_done=1,adc_ready=1;
    reg [3:0] adc_data=4'hb;
    wire adc_start,halted,fault;
    wire [3:0] dac_data;
    mcu8 dut(.*);
    always @* rom_data=program_rom[rom_addr];
    integer i;
    initial begin
      for(i=0;i<256;i=i+1)program_rom[i]=16'he000;
      // Arithmetic, all logical operations, RAM, branch flags and MMIO.
      program_rom[0]=16'h10ff; // LDI 255
      program_rom[1]=16'h4001; // ADDI 1 -> Z,C
      program_rom[2]=16'ha004; // JZ 4
      program_rom[3]=16'hf000; // illegal trap if flags wrong
      program_rom[4]=16'hc006; // JC 6
      program_rom[5]=16'hf000;
      program_rom[6]=16'h5001; // SUBI 1 ->255,borrow
      program_rom[7]=16'hd009; // JNC 9
      program_rom[8]=16'hf000;
      program_rom[9]=16'h600f; // ANDI 15
      program_rom[10]=16'h7080;// ORI128
      program_rom[11]=16'h8080;// XORI128 ->15
      program_rom[12]=16'h303f;// STA RAM63
      program_rom[13]=16'h1000;
      program_rom[14]=16'h203f;// LDA RAM63
      program_rom[15]=16'hb011;// JNZ17
      program_rom[16]=16'hf000;
      program_rom[17]=16'h30f2;// GPIO direction15
      program_rom[18]=16'h30f6;// DAC15
      program_rom[19]=16'h20f0;// GPIO input165
      program_rom[20]=16'h30f1;// GPIO out165
      program_rom[21]=16'h9000 | 16'd23;// JMP23
      program_rom[22]=16'hf000;
      program_rom[23]=16'h0000;// NOP
      program_rom[24]=16'he000;// HALT
      #100;rst_n=1;
      repeat(100)@(negedge clk);
      assert(halted && !fault && gpio_out==8'ha5 && gpio_oe==8'h0f && dac_data==15)
          else $fatal(1,"CPU/MMIO incorrect: halt=%b fault=%b out=%h oe=%h dac=%d",halted,fault,gpio_out,gpio_oe,dac_data);
      rst_n=0;repeat(3)@(negedge clk);
      assert(gpio_oe==0 && gpio_out==0 && dac_data==0 && !adc_start) else $fatal(1,"reset outputs");
      // Illegal opcode halts explicitly.
      program_rom[0]=16'hf000;rst_n=1;repeat(12)@(negedge clk);
      assert(halted && fault) else $fatal(1,"illegal instruction not trapped");
      $display("CPU and MMIO PASS");$finish;
    end
endmodule
