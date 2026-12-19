// Fast development gate only: analog DAC/S&H/comparator use an ideal code
// model. Transistor-level SAR qualification is performed by ams_cosim.
module system_tb;
    reg clk=0,rst_n=0;
    always #500 clk=~clk;
    wire [7:0] rom_addr,gpio_out,gpio_oe;
    wire [15:0] rom_data;
    reg [7:0] gpio_in=0;
    wire adc_busy,adc_done,adc_ready,adc_start,halted,fault,sample;
    wire [3:0] adc_data,dac_data,trial;
    reg [3:0] held=0;
    wire cmp=held>=trial;
    mcu8_rom rom(.address(rom_addr),.data(rom_data));
    mcu8 digital(.*);
    sar4 converter(.clk(clk),.rst_n(rst_n),.start(adc_start),.cmp(cmp),
        .busy(adc_busy),.done(adc_done),.ready(adc_ready),.sample(sample),.trial(trial),.data(adc_data));
    always @(negedge sample) if(rst_n)held=dac_data;
    integer cycles=0,expected=0;
    reg [7:0] previous=0;
    initial begin #100;rst_n=1;end
    always @(negedge clk) if(rst_n) begin
        cycles=cycles+1;
        assert(!fault && !halted) else $fatal(1,"firmware trapped");
        if(gpio_out!=previous && gpio_out[7]) begin
            assert(gpio_oe==8'hff && gpio_out[3:0]==4'(expected))
                else $fatal(1,"loopback expected%0d got%0d",expected,gpio_out[3:0]);
            previous=gpio_out;expected=expected+1;
            if(expected==16)begin $display("Firmware16code loopback PASS; ideal analog development model");$finish;end
        end
        if(cycles>50000)$fatal(1,"firmware timeout");
    end
endmodule
